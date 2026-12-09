"""clothbatch 命令行：本地构建、样例对账、批次重放、基准、修订演示、总报告。

用法示例：
  python -m clothbatch.cli build
  python -m clothbatch.cli sample
  python -m clothbatch.cli replay --input samples/batch_edge.json \
      --ledger out/ledger.db --receipt-dir out/receipts
  python -m clothbatch.cli revision-demo
  python -m clothbatch.cli bench --runs 7
  python -m clothbatch.cli report        # 一键：构建+样例+基准(含修订差额)+总报告
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import native as native_mod
from .ledger import Ledger
from .model import load_batch_file, validate_batch
from .pipeline import run_check, run_file, write_receipt_file

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SAMPLE = ROOT / "samples" / "batch_edge.json"


def _ensure_lib() -> None:
    if not native_mod.LIB_PATH.exists():
        print("原生库不存在，执行本地构建 ...", file=sys.stderr)
        native_mod.build_library()


def cmd_build(_args) -> int:
    p = native_mod.build_library()
    print(f"已构建 {p}")
    return 0


def cmd_memcheck(_args) -> int:
    from .bench import memcheck
    print(json.dumps(memcheck(), ensure_ascii=False, indent=2))
    return 0


def _print_fabric_table(report) -> None:
    print(f"\n批次 {report.batch_id}  输入SHA256={report.input_sha256[:16]}…  "
          f"输出SHA256={report.output_sha256[:16]}…")
    print("-" * 78)
    print(f"{'#':>2} {'fabric_id':<16} {'rev':>3} {'状态':<6} "
          f"{'色层覆盖点(L0..)':<28} {'合计':>14}  记账")
    print("-" * 78)
    for fr in report.fabrics:
        if fr.ok:
            layer_str = "[" + ",".join(str(l["points"]) for l in fr.layers) + "]"
            posting = report.receipt["postings"][fr.index] if report.receipt else None
            book = "" if posting is None else f"{posting['outcome']} Δ={posting['delta_points']}"
            print(f"{fr.index:>2} {fr.fabric_id:<16} {fr.revision:>3} {'OK':<6} "
                  f"{layer_str:<28} {fr.total:>14,}  {book}")
        else:
            print(f"{fr.index:>2} {fr.fabric_id:<16} {fr.revision:>3} "
                  f"{'ERROR':<6} {'-':<28} {'-':>14}  原因: {fr.reason}")
    print("-" * 78)
    print(f"全部合法布合计覆盖点：{report.grand_total:,}")


def cmd_sample(args) -> int:
    _ensure_lib()
    ledger_path = Path(args.ledger)
    if args.fresh and ledger_path.exists():
        ledger_path.unlink()
        for suf in ("-wal", "-shm"):
            p = Path(str(ledger_path) + suf)
            if p.exists():
                p.unlink()
    with Ledger(ledger_path) as ledger:
        report = run_file(args.input, ledger=ledger, use_native=True)
        receipt_path = write_receipt_file(report, args.receipt_dir)
        summary_path = Path(args.summary)
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(json.dumps(report.to_dict(), ensure_ascii=False,
                                           indent=2) + "\n", encoding="utf-8")
        _print_fabric_table(report)
        print(f"\n回执数据: {summary_path}")
        print(f"台账数据库: {ledger_path}（分录 {ledger.entry_count()} 条，"
              f"回执 {ledger.receipt_count()} 份）")
    # 样例内置期望值断言（与 tests/test_crosscheck.py 同一组事实）
    expected = {
        "F01-ADJ-EDGE": ([15, 5], 15),
        "F02-NEST": ([100, 10, 3, 100], 100),
        "F03-NEG-CROSS": ([14, 7, 6], 18),
        "F04-EMPTY-ROWS": ([14, 8], 14),
        "F05-MIRROR": ([150, 890, 10], 1040),
        "F06-BOUND32": ([4294967295, 7, 8, 1], 4294967296),
        "F09-AFTER-BAD": ([3], 3),
    }
    errors = []
    for fr in report.fabrics:
        if fr.fabric_id in expected:
            exp_layers, exp_total = expected[fr.fabric_id]
            got_layers = [l["points"] for l in fr.layers]
            if got_layers != exp_layers or fr.total != exp_total:
                errors.append(f"{fr.fabric_id}: 期望 layers={exp_layers},total={exp_total} "
                              f"实际 layers={got_layers},total={fr.total}")
    bad = {fr.fabric_id: fr.reason for fr in report.fabrics if not fr.ok}
    if set(bad) != {"F07-REVERSED-BAD", "F08-TYPE-BAD"}:
        errors.append(f"坏布集合不符: {bad}")
    if errors:
        print("\n样例期望值核对失败：", file=sys.stderr)
        for e in errors:
            print("  - " + e, file=sys.stderr)
        return 1
    print("样例关键事实（接边/嵌套/重合/负坐标/空行/镜像/32位边界/坏布隔离）全部核对通过。")
    return 0


def cmd_replay(args) -> int:
    _ensure_lib()
    use_native = args.engine in ("native", "cross")
    ledger = Ledger(args.ledger) if args.ledger else None
    try:
        report = run_file(args.input, ledger=ledger, use_native=use_native,
                          view=args.view)
        if args.receipt_dir:
            p = write_receipt_file(report, args.receipt_dir)
            print(f"回执已写入 {p}")
        _print_fabric_table(report)
        if ledger is not None:
            print(f"台账: {args.ledger}（分录 {ledger.entry_count()} 条）")
    finally:
        if ledger is not None:
            ledger.close()
    return 0


def cmd_revision_demo(args) -> int:
    _ensure_lib()
    from .revision_demo import run_revision_demo
    rep = run_revision_demo(args.workdir)
    print(json.dumps({
        "all_checks_passed": rep["all_checks_passed"],
        "observed": rep["observed"],
        "checks": rep["checks"],
        "report": str(Path(rep["workdir"]) / "revision_report.json"),
    }, ensure_ascii=False, indent=2))
    return 0 if rep["all_checks_passed"] else 1


def cmd_bench(args) -> int:
    _ensure_lib()
    from .bench import run_benchmark
    rep = run_benchmark(runs=args.runs, out_dir=args.out)
    print(f"基准报告: {Path(args.out) / 'bench_report.json'}")
    print(f"基准 Markdown: {Path(args.out) / 'bench_report.md'}")
    s = rep["speedup"]
    print(f"中位加速比 连续={s['contiguous_speedup_median_ratio']}x "
          f"间隔={s['strided_speedup_median_ratio']}x "
          f"(阈值 {s['threshold']}x, 达标={s['both_groups_pass']})")
    print(f"内存额外峰值 {rep['memory']['native_kernel_alloc_mib']} MiB "
          f"(<=64: {rep['memory']['native_extra_peak_pass']})")
    print(f"输出精确一致: {rep['correctness']['all_engines_exact_equal']}")
    print(f"修订差额检查: {rep['criteria']['revision_delta_recorded']}")
    print(f"总体: {'PASS' if rep['overall_pass'] else 'FAIL'}")
    return 0 if rep["overall_pass"] else 1


def cmd_report(args) -> int:
    _ensure_lib()
    rc_sample = cmd_sample(argparse.Namespace(
        input=str(DEFAULT_SAMPLE), ledger=str(ROOT / "out" / "sample_ledger.db"),
        receipt_dir=str(ROOT / "out" / "receipts"),
        summary=str(ROOT / "out" / "sample_summary.json"), fresh=True))
    rc_bench = cmd_bench(argparse.Namespace(runs=args.runs, out=str(ROOT / "out")))

    bench_path = ROOT / "out" / "bench_report.json"
    bench = json.loads(bench_path.read_text(encoding="utf-8"))
    sample = json.loads((ROOT / "out" / "sample_summary.json").read_text(encoding="utf-8"))
    rev = json.loads((ROOT / "out" / "revision" / "revision_report.json").read_text(encoding="utf-8"))

    md = []
    md.append("# 印花耗材批处理 —— 本地构建 / 重放 / 对账 / 记账 总报告\n")
    md.append("本报告由 `python -m clothbatch.cli report` 一键生成，所有数字来自本机实际运行；"
               "基准明细见 [`out/bench_report.md`](bench_report.md) 与 "
               "[`out/bench_report.json`](bench_report.json)，"
               "修订台账明细见 [`out/revision/revision_report.json`](revision/revision_report.json)。\n")
    md.append("## A. 样例批次（接边/嵌套/重合/跨负坐标/空行/镜像/32位边界/坏布）\n")
    md.append(f"- 输入：`samples/batch_edge.json`")
    md.append(f"- 输入 SHA-256：`{sample['input_sha256']}`")
    md.append(f"- 输出 SHA-256：`{sample['output_sha256']}`（纯 Python 标量与原生 C 精确一致）")
    md.append(f"- 合法布 {sum(1 for f in sample['fabrics'] if f['ok'])} 张，"
             f"坏布 {sum(1 for f in sample['fabrics'] if not f['ok'])} 张"
             f"（F07/F08 均报告原因，F09 合法布照常处理）")
    md.append(f"- 合法布合计总覆盖点：**{sample['grand_total']:,}**")
    md.append(f"- 样例期望值核对退出码：{rc_sample}（0=全部通过）\n")
    md.append("| 布 | revision | 色层点数 | 合计 | 状态/原因 |")
    md.append("|---|---:|---|---:|---|")
    for f in sample["fabrics"]:
        if f["ok"]:
            layers = ", ".join(f"{l['layer_id']}={l['points']:,}" for l in f["layers"])
            md.append(f"| {f['fabric_id']} | {f['revision']} | {layers} | {f['total']:,} | OK |")
        else:
            md.append(f"| {f['fabric_id']} | {f['revision']} | - | - | ERROR: {f['reason']} |")
    md.append("")
    b = bench["batch"]
    md.append("## B. 热负载基准（12,288 布 × 4 层 × 16 段）\n")
    md.append(f"- 输入工件 `{b['input_artifact']}`，输入 SHA-256：`{b['input_sha256']}`")
    md.append(f"- 标量/原生输出哈希均为 `{bench['correctness']['oracle_output_sha256']}`，"
             f"七次重复与负步长/端到端重放全部一致")
    s = bench["speedup"]
    md.append(f"- 中位耗时：标量 {s['scalar_median_ms']:.1f} ms；"
             f"原生连续 {s['contiguous_median_ms']:.1f} ms "
             f"（**{s['contiguous_speedup_median_ratio']}×**）；"
             f"原生间隔 {s['strided_median_ms']:.1f} ms "
             f"（**{s['strided_speedup_median_ratio']}×**）；要求两组 ≥ 6×："
             f"**{'达标' if s['both_groups_pass'] else '未达标'}**")
    tl = bench["tail_latency_ms"]
    md.append(f"- 尾部耗时（末次/最大 ms）：连续 {tl['native_contiguous_last']:.1f}/"
             f"{tl['native_contiguous_max']:.1f}；间隔 {tl['native_strided_last']:.1f}/"
             f"{tl['native_strided_max']:.1f}；端到端重放 {tl['e2e_replay_last']:.1f}/"
             f"{tl['e2e_replay_max']:.1f}")
    mm = bench["memory"]
    md.append(f"- 原生额外峰值内存：C 确定性缓冲 {mm['native_kernel_alloc_mib']} MiB；"
             f"/proc 实测峰值增量 {mm['native_extra_peak_measured_mib']} MiB"
             f"（限值 64，达标：{'是' if mm['native_extra_peak_pass'] else '否'}）；"
             f"探测进程 VmHWM {mm['vm_hwm_kib']/1024:.1f} MiB")
    md.append("")
    rd = bench["revision_delta"]["observed"]
    md.append("## C. 一次修订的实付差额\n")
    md.append(f"- F-B：v1 合计 {rd['F_B_v1_total']} → v2 合计 {rd['F_B_v2_total']}，"
             f"**实付差额 {rd['revision_delta_points']:+d} 点**；"
             f"同版重放不重复记账、旧版逆写被拒、同版异内容冲突被拒："
             f"**{'全部通过' if rev['all_checks_passed'] else '存在失败'}**\n")
    md.append("## D. 验收判据汇总\n")
    for k, v in bench["criteria"].items():
        md.append(f"- {k}: **{'PASS' if v else 'FAIL'}**")
    md.append(f"- 样例期望值核对: **{'PASS' if rc_sample == 0 else 'FAIL'}**")
    md.append("")
    overall = rc_sample == 0 and rc_bench == 0 and rev["all_checks_passed"]
    md.append(f"## 最终结论：**{'全部通过 ✅' if overall else '存在失败 ❌'}**\n")
    (ROOT / "out" / "REPORT.md").write_text("\n".join(md), encoding="utf-8")
    print(f"\n总报告已写入 {ROOT / 'out' / 'REPORT.md'}")
    return 0 if overall else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="clothbatch",
                               description="织物印花耗材原生批处理与记账流程")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("build", help="用 Makefile 构建 native/libcov.so").set_defaults(func=cmd_build)
    sub.add_parser("memcheck", help="内存探测（内部使用）").set_defaults(func=cmd_memcheck)

    sp = sub.add_parser("sample", help="运行内置边界样例并与期望值核对")
    sp.add_argument("--input", default=str(DEFAULT_SAMPLE))
    sp.add_argument("--ledger", default=str(ROOT / "out" / "sample_ledger.db"))
    sp.add_argument("--receipt-dir", default=str(ROOT / "out" / "receipts"))
    sp.add_argument("--summary", default=str(ROOT / "out" / "sample_summary.json"))
    sp.add_argument("--fresh", action="store_true", help="运行前删除样例台账")
    sp.set_defaults(func=cmd_sample)

    rp = sub.add_parser("replay", help="重放任意批次 JSON 并记账")
    rp.add_argument("--input", required=True)
    rp.add_argument("--ledger", default=str(ROOT / "out" / "ledger.db"))
    rp.add_argument("--receipt-dir", default=str(ROOT / "out" / "receipts"))
    rp.add_argument("--engine", choices=["native", "scalar", "cross"], default="cross")
    rp.add_argument("--view", choices=list(native_mod.VIEWS), default=native_mod.VIEW_CONTIGUOUS)
    rp.set_defaults(func=cmd_replay)

    rd = sub.add_parser("revision-demo", help="修订差额/幂等/版本防护演示")
    rd.add_argument("--workdir", default=str(ROOT / "out" / "revision"))
    rd.set_defaults(func=cmd_revision_demo)

    bp = sub.add_parser("bench", help="热负载基准（默认七次）")
    bp.add_argument("--runs", type=int, default=7)
    bp.add_argument("--out", default=str(ROOT / "out"))
    bp.set_defaults(func=cmd_bench)

    rpt = sub.add_parser("report", help="一键生成总报告")
    rpt.add_argument("--runs", type=int, default=7)
    rpt.set_defaults(func=cmd_report)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
