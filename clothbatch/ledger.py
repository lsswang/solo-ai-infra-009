"""耗材记账台账（SQLite，本地文件、可重放、事务一致）。

记账规则（对应验收要求）：
  1. 每次批次检查产出的每布合计交给该布台账；
  2. 同一 (fabric_id, revision) 且内容指纹相同的重复送达 -> duplicate，
     不新增任何账分录、不重复记账；
  3. 同一 revision 但内容指纹不同 -> conflict，拒绝写入（版本内容不可偷换）；
  4. 已结算到更高 revision 后，较早 revision 的送达 -> stale，
     不能逆写余额；
  5. 更高 revision 的修订 -> 只记该张差额 delta = 新合计 - 当前余额
     （可为负，表示冲减/退补），余额推进到新合计；
  6. 无法形成有效墨段的布 -> invalid 审计记录，不动余额，同批合法布照常入账。

所有批次回执（含每次运行的完整 JSON）落入 receipt 表，与
input_sha256 / output_sha256 对齐，便于重放核对。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS fabric_state (
    fabric_id        TEXT PRIMARY KEY,
    settled_revision INTEGER NOT NULL,
    balance_points   INTEGER NOT NULL,
    last_receipt_id  TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS delivery (
    fabric_id       TEXT NOT NULL,
    revision        INTEGER NOT NULL,
    batch_id        TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    total_points    INTEGER,
    outcome         TEXT NOT NULL,   -- settled|adjusted|duplicate|conflict|stale|invalid
    delta_points    INTEGER NOT NULL DEFAULT 0,
    balance_after   INTEGER,
    receipt_id      TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    PRIMARY KEY (fabric_id, revision)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ledger_entry (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id     TEXT NOT NULL,
    batch_id       TEXT NOT NULL,
    fabric_id      TEXT NOT NULL,
    revision       INTEGER NOT NULL,
    kind           TEXT NOT NULL,    -- settle|adjust
    delta_points   INTEGER NOT NULL,
    balance_points INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL,
    created_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS receipt (
    receipt_id      TEXT PRIMARY KEY,
    batch_id        TEXT NOT NULL,
    input_sha256    TEXT NOT NULL,
    output_sha256   TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    payload         TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_receipt_id(batch_id: str) -> str:
    return f"R-{batch_id}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"


@dataclass
class Posting:
    fabric_index: int
    fabric_id: str
    revision: int
    ok: bool
    total_points: int | None
    outcome: str          # settled|adjusted|duplicate|conflict|stale|invalid
    delta_points: int
    balance_after: int | None
    reason: str | None
    content_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Ledger:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Ledger":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- 查询 ----------------------------------------------------------------
    def balance(self, fabric_id: str) -> int | None:
        row = self.conn.execute(
            "SELECT balance_points FROM fabric_state WHERE fabric_id=?",
            (fabric_id,)).fetchone()
        return None if row is None else int(row["balance_points"])

    def settled_revision(self, fabric_id: str) -> int | None:
        row = self.conn.execute(
            "SELECT settled_revision FROM fabric_state WHERE fabric_id=?",
            (fabric_id,)).fetchone()
        return None if row is None else int(row["settled_revision"])

    def entries(self, fabric_id: str | None = None) -> list[dict[str, Any]]:
        if fabric_id is None:
            rows = self.conn.execute(
                "SELECT * FROM ledger_entry ORDER BY id").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM ledger_entry WHERE fabric_id=? ORDER BY id",
                (fabric_id,)).fetchall()
        return [dict(r) for r in rows]

    def delivery_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) c FROM delivery").fetchone()["c"])

    def entry_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"])

    def receipt_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) c FROM receipt").fetchone()["c"])

    def balances(self) -> dict[str, int]:
        return {r["fabric_id"]: int(r["balance_points"])
                for r in self.conn.execute(
                    "SELECT fabric_id, balance_points FROM fabric_state ORDER BY fabric_id")}

    # -- 核心记账 -------------------------------------------------------------
    def settle_batch(self, *, batch_id: str, input_sha256: str,
                     output_sha256: str,
                     fabrics: list[dict[str, Any]],
                     fabric_content_hashes: dict[str, str],
                     receipt_payload_extra: dict[str, Any] | None = None
                     ) -> dict[str, Any]:
        """对一次批次检查结果整体记账（单事务）。

        fabrics 每项: {index, fabric_id, revision, ok, total, reason}
        返回回执 dict（含 receipt_id 与 postings）。
        """
        receipt_id = new_receipt_id(batch_id)
        created = now_iso()
        postings: list[Posting] = []

        try:
            with self.conn:  # 事务：全部布要么一起落账，要么一起回滚
                for f in fabrics:
                    fi = int(f["index"])
                    fid = str(f["fabric_id"])
                    rev = int(f["revision"])
                    ok = bool(f["ok"])
                    total = None if f.get("total") is None else int(f["total"])
                    reason = f.get("reason")
                    chash = fabric_content_hashes.get(fid, "")
                    postings.append(self._settle_one(
                        receipt_id=receipt_id, batch_id=batch_id,
                        fi=fi, fid=fid, rev=rev, ok=ok, total=total,
                        reason=reason, chash=chash, created=created))

                payload = {
                    "receipt_id": receipt_id,
                    "batch_id": batch_id,
                    "input_sha256": input_sha256,
                    "output_sha256": output_sha256,
                    "created_at": created,
                    "postings": [p.to_dict() for p in postings],
                }
                if receipt_payload_extra:
                    payload.update(receipt_payload_extra)
                self.conn.execute(
                    "INSERT INTO receipt(receipt_id,batch_id,input_sha256,"
                    "output_sha256,created_at,payload) VALUES (?,?,?,?,?,?)",
                    (receipt_id, batch_id, input_sha256, output_sha256,
                     created, json.dumps(payload, ensure_ascii=False, sort_keys=True)))
        except Exception:
            raise

        return payload

    def _settle_one(self, *, receipt_id: str, batch_id: str, fi: int,
                     fid: str, rev: int, ok: bool, total: int | None,
                     reason: str | None, chash: str,
                     created: str) -> Posting:
        # 坏布：只留送达审计，不动台账余额
        if not ok:
            existing = self.conn.execute(
                "SELECT outcome FROM delivery WHERE fabric_id=? AND revision=?",
                (fid, rev)).fetchone()
            outcome = "duplicate" if existing is not None and existing["outcome"] == "invalid" else "invalid"
            self.conn.execute(
                "INSERT OR IGNORE INTO delivery(fabric_id,revision,batch_id,"
                "content_sha256,total_points,outcome,delta_points,"
                "balance_after,receipt_id,created_at) "
                "VALUES (?,?,?,?,NULL,'invalid',0,NULL,?,?)",
                (fid, rev, batch_id, chash, receipt_id, created))
            return Posting(fi, fid, rev, False, None, outcome, 0, None,
                           reason, chash)

        assert total is not None
        existing = self.conn.execute(
            "SELECT content_sha256, outcome FROM delivery "
            "WHERE fabric_id=? AND revision=?", (fid, rev)).fetchone()

        # 同版本重复送达：内容一致 -> 幂等，不重复记账
        if existing is not None:
            if existing["content_sha256"] == chash:
                bal = self.balance(fid)
                return Posting(fi, fid, rev, True, total, "duplicate", 0,
                               bal, None, chash)
            # 同版本不同内容：拒绝，防止版本号复用偷换数据
            self.conn.execute(
                "INSERT OR IGNORE INTO delivery(fabric_id,revision,batch_id,"
                "content_sha256,total_points,outcome,delta_points,"
                "balance_after,receipt_id,created_at) "
                "VALUES (?,?,?,?,?,'conflict',0,NULL,?,?)",
                (fid, rev, batch_id, chash, total, receipt_id, created))
            return Posting(fi, fid, rev, True, total, "conflict", 0,
                           self.balance(fid),
                           f"revision {rev} 已以不同内容指纹结算/送达，拒绝覆盖", chash)

        state = self.conn.execute(
            "SELECT settled_revision, balance_points FROM fabric_state "
            "WHERE fabric_id=?", (fid,)).fetchone()

        # 较早修订在已结算之后到达：逆写防护
        if state is not None and rev < int(state["settled_revision"]):
            self.conn.execute(
                "INSERT INTO delivery(fabric_id,revision,batch_id,"
                "content_sha256,total_points,outcome,delta_points,"
                "balance_after,receipt_id,created_at) "
                "VALUES (?,?,?,?,?,'stale',0,?,?,?)",
                (fid, rev, batch_id, chash, total,
                 int(state["balance_points"]), receipt_id, created))
            return Posting(fi, fid, rev, True, total, "stale", 0,
                           int(state["balance_points"]),
                           f"当前已结算 revision={state['settled_revision']}，"
                           f"较早 revision={rev} 不能逆写", chash)

        # 新修订（或首次结算）：差额记账
        if state is None:
            delta = total
            kind = "settle"
            outcome = "settled"
            new_balance = total
        else:
            old_balance = int(state["balance_points"])
            delta = total - old_balance
            kind = "adjust"
            outcome = "adjusted"
            new_balance = total  # 最新版合计即当前权威覆盖量

        self.conn.execute(
            "INSERT INTO delivery(fabric_id,revision,batch_id,"
            "content_sha256,total_points,outcome,delta_points,"
            "balance_after,receipt_id,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (fid, rev, batch_id, chash, total, outcome, delta,
             new_balance, receipt_id, created))
        self.conn.execute(
            "INSERT INTO ledger_entry(receipt_id,batch_id,fabric_id,revision,"
            "kind,delta_points,balance_points,content_sha256,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (receipt_id, batch_id, fid, rev, kind, delta, new_balance,
             chash, created))
        self.conn.execute(
            "INSERT INTO fabric_state(fabric_id,settled_revision,"
            "balance_points,last_receipt_id,updated_at) "
            "VALUES (?,?,?,?,?) "
            "ON CONFLICT(fabric_id) DO UPDATE SET "
            "settled_revision=excluded.settled_revision, "
            "balance_points=excluded.balance_points, "
            "last_receipt_id=excluded.last_receipt_id, "
            "updated_at=excluded.updated_at",
            (fid, rev, new_balance, receipt_id, created))
        return Posting(fi, fid, rev, True, total, outcome, delta,
                       new_balance, None, chash)

    def receipt_payload(self, receipt_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT payload FROM receipt WHERE receipt_id=?",
            (receipt_id,)).fetchone()
        return None if row is None else json.loads(row["payload"])
