"""批次检查编排：校验 -> 列存整理 -> 标量/原生双引擎 -> 精确对账
-> 构造对齐回执 -> 交给耗材账。

任何一层的计数不一致都会抛出 CrossCheckError（说明原生与标量未精确一致，
绝不能带着不一致的回执去记账）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import native as native_mod
from .ledger import Ledger
from .model import (Batch, BatchValidation, canonical_hash,
                    fabric_content_hash, load_batch_file, table_from_batch,
                    validate_batch)
from .scalar import CoverageCounts, counts_from_batch, counts_from_table


class CrossCheckError(RuntimeError):
    pass


@dataclass
class FabricReport:
    index: int
    fabric_id: str
    revision: int
    ok: bool
    reason: str | None
    layers: list[dict[str, Any]]   # [{layer_id, points}]，保持色层来源顺序
    total: int | None


@dataclass
class CheckReport:
    batch_id: str
    input_sha256: str
    output_sha256: str
    fabrics: list[FabricReport]
    grand_total: int
    validation: BatchValidation
    scalar: CoverageCounts
    native: CoverageCounts | None = None
    receipt: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "cloth-batch-receipt/1",
            "batch_id": self.batch_id,
            "input_sha256": self.input_sha256,
            "output_sha256": self.output_sha256,
            "grand_total": self.grand_total,
            "fabrics": [
                {"index": f.index, "fabric_id": f.fabric_id,
                 "revision": f.revision, "ok": f.ok, "reason": f.reason,
                 "layers": f.layers, "total": f.total}
                for f in self.fabrics
            ],
        }


def _assert_counts_equal(a: CoverageCounts, b: CoverageCounts,
                         label_a: str, label_b: str) -> None:
    if a.n_fab != b.n_fab or a.n_lay != b.n_lay:
        raise CrossCheckError(
            f"计数形状不一致: {label_a}={a.n_fab}x{a.n_lay} vs "
            f"{label_b}={b.n_fab}x{b.n_lay}")
    if a.fabric_total != b.fabric_total:
        diffs = [(i, a.fabric_total[i], b.fabric_total[i])
                 for i in range(a.n_fab)
                 if a.fabric_total[i] != b.fabric_total[i]]
        raise CrossCheckError(f"布合计不一致({label_a} vs {label_b}): {diffs[:5]}")
    if a.layer_points != b.layer_points:
        diffs = []
        for f in range(a.n_fab):
            if a.layer_points[f] != b.layer_points[f]:
                diffs.append((f, a.layer_points[f], b.layer_points[f]))
        raise CrossCheckError(f"色层计数不一致({label_a} vs {label_b}): {diffs[:5]}")


def run_check(batch: Batch, input_sha256: str, *,
              use_native: bool = True,
              crosscheck: bool = True,
              view: str = native_mod.VIEW_CONTIGUOUS,
              lib=None) -> CheckReport:
    """对内存中的 Batch 执行一次检查。

    标量始终运行（它是回执数据的基准）；use_native 时运行原生并对账。
    """
    validation = validate_batch(batch)
    n_lay = max((len(fab.layers) for fab in batch.fabrics), default=1)
    n_lay = max(1, n_lay)

    scalar = counts_from_batch(batch, validation)
    native_counts: CoverageCounts | None = None

    if use_native:
        table = table_from_batch(batch, validation)
        fab_tot, lay_mat = native_mod.native_counts(table, view=view, lib=lib)
        native_counts = CoverageCounts(table.n_fab, table.n_lay, fab_tot, lay_mat)
        if crosscheck:
            # 标量对象路径与原生表路径形状相同（n_lay 取批次最大色层数）。
            _assert_counts_equal(scalar, native_counts, "scalar", "native")

    # 以标量（已与原生精确一致）构造逐布回执，色层只列实际存在的层。
    fabric_reports: list[FabricReport] = []
    grand_total = 0
    for fi, fab in enumerate(batch.fabrics):
        st = validation[fi]
        if not st.ok:
            fabric_reports.append(FabricReport(
                index=fi, fabric_id=fab.fabric_id, revision=fab.revision,
                ok=False, reason=st.reason, layers=[], total=None))
            continue
        layers = [
            {"layer_id": lyr.layer_id,
             "points": int(scalar.layer_points[fi][li])}
            for li, lyr in enumerate(fab.layers)
        ]
        total = int(scalar.fabric_total[fi])
        grand_total += total
        fabric_reports.append(FabricReport(
            index=fi, fabric_id=fab.fabric_id, revision=fab.revision,
            ok=True, reason=None, layers=layers, total=total))

    report = CheckReport(
        batch_id=batch.batch_id, input_sha256=input_sha256,
        output_sha256="", fabrics=fabric_reports, grand_total=grand_total,
        validation=validation, scalar=scalar, native=native_counts)
    report.output_sha256 = canonical_hash(report.to_dict())
    return report


def run_file(path: str | Path, *, ledger: Ledger | None = None,
             use_native: bool = True, view: str = native_mod.VIEW_CONTIGUOUS,
             settle: bool = True, lib=None) -> CheckReport:
    """从 JSON 批次文件重放：解析 -> 检查 -> 可选记账 -> 落回执 JSON。"""
    batch, raw = load_batch_file(path)
    from .model import sha256_hex
    input_sha256 = sha256_hex(raw)
    report = run_check(batch, input_sha256, use_native=use_native,
                       crosscheck=use_native, view=view, lib=lib)

    if ledger is not None and settle:
        fabric_payload = [
            {"index": fr.index, "fabric_id": fr.fabric_id,
             "revision": fr.revision, "ok": fr.ok, "total": fr.total,
             "reason": fr.reason}
            for fr in report.fabrics
        ]
        hashes = {fab.fabric_id: fabric_content_hash(fab) for fab in batch.fabrics}
        receipt = ledger.settle_batch(
            batch_id=batch.batch_id, input_sha256=input_sha256,
            output_sha256=report.output_sha256, fabrics=fabric_payload,
            fabric_content_hashes=hashes,
            receipt_payload_extra={
                "grand_total": report.grand_total,
                "crosscheck": "scalar==native" if report.native is not None else "scalar-only",
                "input_file": str(path),
            })
        report.receipt = receipt
    return report


def write_receipt_file(report: CheckReport, out_dir: str | Path) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    name = f"{report.batch_id}.receipt.json"
    p = out / name
    p.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2,
                           sort_keys=False) + "\n", encoding="utf-8")
    return p
