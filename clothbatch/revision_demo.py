"""一次修订的实付差额演示（端到端走真实批次文件 + 双引擎 + SQLite 账）。

剧情（全部为确定性小批次，便于人工核对）：
  v1 批次：F-A / F-B / F-C 三张布，各两道色层；F-B 合计 25 点。
  重放 v1：同版同内容 -> 全部 duplicate，账分录不增加（不重复记账）。
  v2 批次：仅 F-B 的 L0 一条接边墨段延长（F-B revision 1->2），
           其余布与色层原样 -> 只有 F-B 产生 adjust 差额 +5（25->30），
           其余布 duplicate；即“只重结该张差额”。
  v0 补送：F-B revision=0（从未送达的更早修订）在 v2 后到达 -> stale，拒绝逆写。
  v1 再次重送：同版同内容 -> duplicate，余额保持 30。
  冲突件：F-B revision=2 但内容被改 -> conflict，拒绝。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .ledger import Ledger
from .pipeline import run_file

W = 1000  # 镜像宽度（本演示不直接用，保持与样例同域）


def _v1_batch() -> dict[str, Any]:
    return {
        "schema": "cloth-batch/1",
        "batch_id": "REV-BATCH-V1",
        "note": "修订演示第一版：三张布",
        "fabrics": [
            {
                "fabric_id": "F-A", "revision": 1,
                "layers": [
                    {"layer_id": "L0", "segments": [{"y": 0, "x0": 0, "x1": 7}]},
                    {"layer_id": "L1", "segments": [{"y": 0, "x0": 3, "x1": 9}]},
                ],
            },
            {
                "fabric_id": "F-B", "revision": 1,
                "layers": [
                    # L0 两条相接/分离段：[0,10) 与 [20,30)
                    {"layer_id": "L0", "segments": [
                        {"y": 0, "x0": 0, "x1": 10},
                        {"y": 0, "x0": 20, "x1": 30}]},
                    # L1 与 L0 在 [5,15) 重叠
                    {"layer_id": "L1", "segments": [
                        {"y": 0, "x0": 5, "x1": 15}]},
                ],
            },
            {
                "fabric_id": "F-C", "revision": 1,
                "layers": [
                    {"layer_id": "L0", "segments": [[0, -4, 2]]},
                ],
            },
        ],
    }


def _v2_batch() -> dict[str, Any]:
    """只改 F-B 一道色层 L0 的第一条段：[0,10) -> [0,20)。

    改后 F-B 所有区间并集为 [0,30)（[0,20) 与 [20,30) 端点相接），
    合计 30；v1 合计 25；实付差额 = +5。
    """
    obj = _v1_batch()
    obj["batch_id"] = "REV-BATCH-V2"
    obj["note"] = "仅 F-B/L0 一条墨段延长，F-B revision 升到 2"
    fb = obj["fabrics"][1]
    fb["revision"] = 2
    fb["layers"][0]["segments"][0]["x1"] = 20
    return obj


def _stale_v0_batch() -> dict[str, Any]:
    """更早的修订版：F-B revision=0（从未送达过），在 v2 结算后到达。"""
    obj = _v1_batch()
    obj["batch_id"] = "REV-BATCH-V0-STALE"
    obj["note"] = "较早 revision=0 的补送，必须被版本单调防护拒绝"
    obj["fabrics"][1]["revision"] = 0
    return obj


def _conflict_batch() -> dict[str, Any]:
    """复用 revision=2 但篡改 F-B 内容（同版本不同指纹）。"""
    obj = _v2_batch()
    obj["batch_id"] = "REV-BATCH-CONFLICT"
    obj["note"] = "同 revision=2 但内容与已结算 v2 不同"
    obj["fabrics"][1]["layers"][0]["segments"][1]["x1"] = 31
    return obj


def _write_batch(path: Path, obj: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return path


def run_revision_demo(workdir: str | Path) -> dict[str, Any]:
    wd = Path(workdir)
    wd.mkdir(parents=True, exist_ok=True)
    b_v1 = _write_batch(wd / "batch_v1.json", _v1_batch())
    b_v2 = _write_batch(wd / "batch_v2.json", _v2_batch())
    b_v0 = _write_batch(wd / "batch_v0_stale.json", _stale_v0_batch())
    b_conflict = _write_batch(wd / "batch_conflict_rev2.json", _conflict_batch())
    db_path = wd / "ledger.db"
    if db_path.exists():
        db_path.unlink()
    for suffix in ("-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()

    steps: list[dict[str, Any]] = []
    with Ledger(db_path) as ledger:
        def step(name: str, path: Path) -> dict[str, Any]:
            rep = run_file(path, ledger=ledger, use_native=True, settle=True)
            posting_summary = [
                {"fabric_id": p["fabric_id"], "revision": p["revision"],
                 "total": p["total_points"], "outcome": p["outcome"],
                 "delta": p["delta_points"], "balance_after": p["balance_after"],
                 "reason": p["reason"]}
                for p in rep.receipt["postings"]
            ]
            row = {
                "step": name,
                "input_file": str(path.name),
                "batch_id": rep.batch_id,
                "input_sha256": rep.input_sha256,
                "output_sha256": rep.output_sha256,
                "grand_total": rep.grand_total,
                "postings": posting_summary,
                "ledger_entry_count": ledger.entry_count(),
                "delivery_count": ledger.delivery_count(),
                "balances": ledger.balances(),
            }
            steps.append(row)
            return row

        s1 = step("1-settle-v1", b_v1)
        s2 = step("2-replay-v1-idempotent", b_v1)
        s3 = step("3-revise-fb-layer-to-v2", b_v2)
        s4 = step("4-deliver-older-rev0-stale", b_v0)
        s5 = step("5-redeliver-v1-after-v2-idempotent", b_v1)
        s6 = step("6-same-revision-different-content-conflict", b_conflict)

        entries = ledger.entries("F-B")
        fb_balance_final = ledger.balance("F-B")
        fb_rev_final = ledger.settled_revision("F-B")

    fb_v1_total = next(p["total"] for p in s1["postings"]
                       if p["fabric_id"] == "F-B")
    fb_v2_total = next(p["total"] for p in s3["postings"]
                       if p["fabric_id"] == "F-B")
    fb_delta = fb_v2_total - fb_v1_total
    adjust_posting = next(p for p in s3["postings"] if p["fabric_id"] == "F-B")
    stale_v0_fb = next(p for p in s4["postings"] if p["fabric_id"] == "F-B")
    replay_v1_after_v2_fb = next(p for p in s5["postings"] if p["fabric_id"] == "F-B")
    conflict_fb = next(p for p in s6["postings"] if p["fabric_id"] == "F-B")

    report = {
        "title": "一次修订的实付差额与台账幂等/版本防护",
        "workdir": str(wd),
        "ledger_db": str(db_path),
        "expected": {
            "F_B_v1_total": 25,
            "F_B_v2_total": 30,
            "revision_delta_points": 5,
            "F_B_final_balance": 30,
            "F_B_final_revision": 2,
        },
        "observed": {
            "F_B_v1_total": fb_v1_total,
            "F_B_v2_total": fb_v2_total,
            "revision_delta_points": fb_delta,
            "F_B_adjust_posting": adjust_posting,
            "F_B_stale_v0_posting": stale_v0_fb,
            "F_B_v1_redelivery_after_v2_posting": replay_v1_after_v2_fb,
            "F_B_conflict_posting": conflict_fb,
            "F_B_final_balance": fb_balance_final,
            "F_B_final_revision": fb_rev_final,
            "F_B_ledger_entries": entries,
        },
        "checks": {
            "delta_matches_25_to_30": fb_v1_total == 25 and fb_v2_total == 30 and fb_delta == 5,
            "replay_v1_no_new_entries": s1["ledger_entry_count"] == 3 and s2["ledger_entry_count"] == 3,
            "only_FB_adjusted_in_v2": (
                sum(1 for p in s3["postings"] if p["outcome"] == "adjusted") == 1
                and next(p for p in s3["postings"] if p["fabric_id"] == "F-B")["delta"] == 5
                and all(p["outcome"] == "duplicate"
                        for p in s3["postings"] if p["fabric_id"] != "F-B")),
            "older_rev0_stale_rejected": stale_v0_fb["outcome"] == "stale"
                and stale_v0_fb["balance_after"] == 30,
            "v1_redelivery_after_v2_is_duplicate_no_rewrite":
                replay_v1_after_v2_fb["outcome"] == "duplicate"
                and replay_v1_after_v2_fb["balance_after"] == 30,
            "conflict_rev2_rejected": conflict_fb["outcome"] == "conflict",
            "balance_not_rewritten": fb_balance_final == 30 and fb_rev_final == 2
                and len(entries) == 2,
        },
        "steps": steps,
    }
    report["all_checks_passed"] = all(report["checks"].values())

    out_json = wd / "revision_report.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    return report
