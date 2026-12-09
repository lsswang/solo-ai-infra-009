"""热负载基准：12,288 布 × 4 色层 × 每层 16 段 = 786,432 条墨段。

方法学（与验收条款逐条对应）：
  * 同一份确定性列存输入（写出 out/hot_batch.bin，SHA-256 对齐）；
  * 纯 Python 逐扫描线标量版 counts_from_table 作为预言机并计时；
  * 原生版经 ctypes 调用 native/cov.c，计时区间 =
    入参整理 + 跨语言调用 + 结果还原（native_run 内部分段计时）；
  * 预热后连续视图、间隔(非连续/带步长)视图各测 7 次；
  * 每次原生结果都与标量预言机做输出哈希比对，必须完全一致；
  * 中位数加速比 = median(标量) / median(原生)，两组均要求 >= 6；
  * 独立子进程做峰值内存探测；另跑一次修订差额演示并嵌入报告；
  * 记录尾部（末次/最大）耗时与端到端重放耗时。
"""
from __future__ import annotations

import json
import os
import platform
import resource
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import native as native_mod
from .model import SegmentTable, sha256_hex
from .revision_demo import run_revision_demo
from .scalar import CoverageCounts, counts_from_table

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "out"

N_FAB = 12288
N_LAY = 4
SEG_PER_LAYER = 16
N_SEG = N_FAB * N_LAY * SEG_PER_LAYER  # 786_432
SEED = 20261209
SPEEDUP_THRESHOLD = 6.0
MEM_LIMIT_MIB = 64.0


# --------------------------------------------------------------------------- #
# 确定性热负载生成（xorshift64，纯 Python 紧凑列存，一次性生成不计时）
# --------------------------------------------------------------------------- #
def generate_hot_table(seed: int = SEED) -> SegmentTable:
    mask = (1 << 64) - 1
    state = seed & mask

    def rng() -> int:
        nonlocal state
        state ^= (state << 13) & mask
        state ^= state >> 7
        state ^= (state << 17) & mask
        state &= mask
        return state

    table = SegmentTable(
        batch_id="HOT-12288x4x16",
        fabric_ids=[f"F{f:05d}" for f in range(N_FAB)],
        revisions=[1] * N_FAB,
        layer_ids=[[f"L{l}" for l in range(N_LAY)] for _ in range(N_FAB)],
        n_lay=N_LAY,
    )
    for f in range(N_FAB):
        f_shift = f % 4
        for l in range(N_LAY):
            l_shift = l * 2
            for s in range(SEG_PER_LAYER):
                # 16 段落在 16 条扫描线内（s%8 使同层两条共线，
                # 跨层平移造成大量同 (布,y) 重叠/接边，真正考验并集）。
                y = (s % 8) + l_shift + f_shift
                r = rng()
                center = (r % 6001) - 3000
                length = 40 + ((r >> 8) % 901)
                x0 = center - length // 2
                x1 = x0 + length
                table.add(f, l, y, x0, x1)
    assert len(table) == N_SEG
    return table


def _stats(values_ms: list[float]) -> dict[str, Any]:
    return {
        "runs_ms": [round(v, 4) for v in values_ms],
        "median_ms": round(statistics.median(values_ms), 4),
        "mean_ms": round(statistics.fmean(values_ms), 4),
        "min_ms": round(min(values_ms), 4),
        "max_ms": round(max(values_ms), 4),
        "last_ms": round(values_ms[-1], 4),
    }


def _counts_hash(fab: list[int], lay: list[list[int]], batch_id: str) -> str:
    return CoverageCounts(len(fab), len(lay[0]) if lay else 0,
                          fab, lay).output_hash(batch_id)


# --------------------------------------------------------------------------- #
# 内存探测（独立子进程入口：python -m clothbatch.cli memcheck）
# --------------------------------------------------------------------------- #
def _proc_status_kb() -> dict[str, int]:
    out: dict[str, int] = {}
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith(("VmRSS:", "VmHWM:", "VmPeak:")):
                key, rest = line.split(":", 1)
                out[key] = int(rest.split()[0])
    except FileNotFoundError:
        pass
    return out


def memcheck() -> dict[str, Any]:
    """在全新进程中构建热表并跑一次原生连续视图，测量额外常驻内存。"""
    table = generate_hot_table()
    before = _proc_status_kb()
    result, phases = native_mod.native_run(table, native_mod.VIEW_CONTIGUOUS)
    after = _proc_status_kb()
    ru = resource.getrusage(resource.RUSAGE_SELF)
    kernel_bytes = len(table) * 32  # C 端 cov_row_t 连续 gather 缓冲
    hwm_before = before.get("VmHWM", before.get("VmRSS", 0))
    hwm_after = after.get("VmHWM", hwm_before)
    # 保守估计原生调用带来的峰值增量：调用后高水位 - 调用前当前 RSS。
    # （调用前 RSS 已包含解释器与 25 MiB 紧凑输入表。）
    extra_measured_kib = max(0, hwm_after - before.get("VmRSS", 0))
    return {
        "segments_total": len(table),
        "native_kernel_alloc_bytes": kernel_bytes,
        "native_kernel_alloc_mib": round(kernel_bytes / 1048576, 2),
        "rss_before_native_kib": before.get("VmRSS"),
        "rss_after_native_kib": after.get("VmRSS"),
        "vm_hwm_before_kib": hwm_before,
        "vm_hwm_kib": hwm_after,
        "native_extra_peak_measured_mib": round(extra_measured_kib / 1024, 2),
        "ru_maxrss_kib_getrusage": ru.ru_maxrss,
        "native_call_ms": round(phases["call_ms"], 4),
        "fabric_total_0": result.fabric_total[0],
    }


def run_memcheck_subprocess() -> dict[str, Any]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"]
                                     if env.get("PYTHONPATH") else "")
    proc = subprocess.run(
        [sys.executable, "-m", "clothbatch.cli", "memcheck"],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(f"memcheck 子进程失败:\n{proc.stderr}")
    # memcheck 命令只输出一份（可能缩进的）JSON。
    data = json.loads(proc.stdout)
    child_ru = resource.getrusage(resource.RUSAGE_CHILDREN)
    data["child_rusage_maxrss_kib"] = child_ru.ru_maxrss
    data["memory_limit_mib"] = MEM_LIMIT_MIB
    # 判据：原生内核确定性大块缓冲 24 MiB，且 proc 实测峰值增量 <= 64 MiB。
    data["native_extra_peak_pass"] = (
        data["native_kernel_alloc_mib"] <= MEM_LIMIT_MIB
        and data["native_extra_peak_measured_mib"] <= MEM_LIMIT_MIB)
    return data


# --------------------------------------------------------------------------- #
# 主基准
# --------------------------------------------------------------------------- #
def run_benchmark(runs: int = 7, out_dir: str | Path = OUT,
                  include_revision: bool = True) -> dict[str, Any]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    native_mod.load_library()

    table = generate_hot_table()
    bin_path = table.write_binary(out / "hot_batch.bin")
    input_sha = sha256_hex(bin_path.read_bytes())

    # ---- 预热 + 标量预言机（第一次标量也充当预热） ----------------------- #
    t0 = time.perf_counter()
    oracle = counts_from_table(table)
    oracle_scalar_warm_ms = (time.perf_counter() - t0) * 1000.0
    oracle_hash = oracle.output_hash(table.batch_id)

    warm_native: dict[str, float] = {}
    for view in (native_mod.VIEW_CONTIGUOUS, native_mod.VIEW_STRIDED):
        _res, ph = native_mod.native_run(table, view)
        warm_native[view] = ph["total_ms"]
    # 负步长视图正确性预热/校验
    neg_res, neg_ph = native_mod.native_run(table, native_mod.VIEW_NEGATIVE)
    neg_hash = _counts_hash(neg_res.fabric_total, neg_res.layer_points,
                            table.batch_id)
    neg_ok = neg_hash == oracle_hash

    # ---- 纯 Python 标量：七次 ------------------------------------------ #
    scalar_ms: list[float] = []
    scalar_hashes: set[str] = set()
    for _ in range(runs):
        t = time.perf_counter()
        res = counts_from_table(table)
        scalar_ms.append((time.perf_counter() - t) * 1000.0)
        scalar_hashes.add(res.output_hash(table.batch_id))
    scalar_stats = _stats(scalar_ms)
    scalar_all_match = scalar_hashes == {oracle_hash}

    # ---- 原生连续视图：七次（含整理/调用/还原） ------------------------- #
    contig_ms: list[float] = []
    contig_phases: list[dict[str, float]] = []
    contig_hashes: set[str] = set()
    for _ in range(runs):
        res, ph = native_mod.native_run(table, native_mod.VIEW_CONTIGUOUS)
        contig_ms.append(ph["total_ms"])
        contig_phases.append(ph)
        contig_hashes.add(_counts_hash(res.fabric_total, res.layer_points,
                                       table.batch_id))
    contig_stats = _stats(contig_ms)
    contig_match = contig_hashes == {oracle_hash}
    contig_phase_avg = {
        k: round(statistics.fmean(p[k] for p in contig_phases), 4)
        for k in ("prepare_ms", "call_ms", "restore_ms")
    }

    # ---- 原生间隔（非连续/带步长）视图：七次 ---------------------------- #
    strided_ms: list[float] = []
    strided_phases: list[dict[str, float]] = []
    strided_hashes: set[str] = set()
    for _ in range(runs):
        res, ph = native_mod.native_run(table, native_mod.VIEW_STRIDED)
        strided_ms.append(ph["total_ms"])
        strided_phases.append(ph)
        strided_hashes.add(_counts_hash(res.fabric_total, res.layer_points,
                                        table.batch_id))
    strided_stats = _stats(strided_ms)
    strided_match = strided_hashes == {oracle_hash}
    strided_phase_avg = {
        k: round(statistics.fmean(p[k] for p in strided_phases), 4)
        for k in ("prepare_ms", "call_ms", "restore_ms")
    }

    # ---- 端到端重放：读二进制 -> 反序列化 -> 原生 -> 还原 -> 哈希 -------- #
    e2e_ms: list[float] = []
    e2e_hashes: set[str] = set()
    for _ in range(runs):
        t = time.perf_counter()
        data = bin_path.read_bytes()
        tbl = SegmentTable.from_bytes(data)
        res, _ph = native_mod.native_run(tbl, native_mod.VIEW_CONTIGUOUS)
        e2e_ms.append((time.perf_counter() - t) * 1000.0)
        e2e_hashes.add(_counts_hash(res.fabric_total, res.layer_points,
                                    tbl.batch_id))
    e2e_stats = _stats(e2e_ms)
    e2e_match = e2e_hashes == {oracle_hash}

    # ---- 内存探测（独立进程） ------------------------------------------- #
    mem = run_memcheck_subprocess()

    # ---- 一次修订的实付差额（真实台账流程） ------------------------------ #
    revision = None
    if include_revision:
        revision = run_revision_demo(out / "revision")

    speed_contig = scalar_stats["median_ms"] / contig_stats["median_ms"]
    speed_strided = scalar_stats["median_ms"] / strided_stats["median_ms"]
    correctness_ok = (scalar_all_match and contig_match and strided_match
                      and neg_ok and e2e_match)
    speed_pass = speed_contig >= SPEEDUP_THRESHOLD and speed_strided >= SPEEDUP_THRESHOLD
    mem_pass = bool(mem["native_extra_peak_pass"])
    revision_pass = bool(revision and revision["all_checks_passed"])

    report: dict[str, Any] = {
        "title": "织物印花耗材批处理基准报告（同一批次输入/输出对齐）",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "environment": {
            "python": sys.version.split()[0],
            "executable": sys.executable,
            "platform": platform.platform(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "cpu_count_logical": os.cpu_count(),
            "cpu_affinity": sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None,
            "single_threaded": True,
            "native_lib": str(native_mod.LIB_PATH),
            "compiler": _compiler_version(),
            "numpy_available": _numpy_available(),
        },
        "batch": {
            "batch_id": table.batch_id,
            "fabrics": N_FAB,
            "layers_per_fabric": N_LAY,
            "segments_per_layer": SEG_PER_LAYER,
            "segments_total": N_SEG,
            "input_artifact": str(bin_path.relative_to(ROOT)),
            "input_bytes": bin_path.stat().st_size,
            "input_sha256": input_sha,
            "seed": SEED,
        },
        "correctness": {
            "oracle_engine": "pure-python per-scanline scalar",
            "oracle_output_sha256": oracle_hash,
            "scalar_runs_all_match": scalar_all_match,
            "native_contiguous_output_sha256": next(iter(contig_hashes)),
            "native_contiguous_all_runs_match": contig_match,
            "native_strided_output_sha256": next(iter(strided_hashes)),
            "native_strided_all_runs_match": strided_match,
            "native_negative_stride_ok": neg_ok,
            "native_negative_output_sha256": neg_hash,
            "e2e_replay_all_match": e2e_match,
            "all_engines_exact_equal": correctness_ok,
        },
        "timing_ms": {
            "warmup_scalar_first_run_ms": round(oracle_scalar_warm_ms, 4),
            "warmup_native": {k: round(v, 4) for k, v in warm_native.items()},
            "scalar_python": scalar_stats,
            "native_contiguous": {**contig_stats, "phase_avg": contig_phase_avg},
            "native_strided": {**strided_stats, "phase_avg": strided_phase_avg},
            "e2e_binary_replay": e2e_stats,
            "runs_per_group": runs,
        },
        "speedup": {
            "scalar_median_ms": scalar_stats["median_ms"],
            "contiguous_median_ms": contig_stats["median_ms"],
            "strided_median_ms": strided_stats["median_ms"],
            "contiguous_speedup_median_ratio": round(speed_contig, 3),
            "strided_speedup_median_ratio": round(speed_strided, 3),
            "threshold": SPEEDUP_THRESHOLD,
            "both_groups_pass": speed_pass,
        },
        "tail_latency_ms": {
            "scalar_last": scalar_stats["last_ms"],
            "native_contiguous_last": contig_stats["last_ms"],
            "native_strided_last": strided_stats["last_ms"],
            "native_contiguous_max": contig_stats["max_ms"],
            "native_strided_max": strided_stats["max_ms"],
            "e2e_replay_last": e2e_stats["last_ms"],
            "e2e_replay_max": e2e_stats["max_ms"],
        },
        "memory": mem,
        "revision_delta": (None if revision is None else {
            "report": str((out / "revision" / "revision_report.json").relative_to(ROOT)),
            "expected": revision["expected"],
            "observed": revision["observed"],
            "checks": revision["checks"],
            "all_checks_passed": revision["all_checks_passed"],
        }),
        "criteria": {
            "speedup_ge_6_both_views": speed_pass,
            "native_extra_peak_rss_le_64mib": mem_pass,
            "correctness_exact": correctness_ok,
            "revision_delta_recorded": revision_pass,
        },
        "overall_pass": bool(speed_pass and mem_pass and correctness_ok and revision_pass),
    }

    (out / "bench_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "bench_report.md").write_text(render_markdown(report), encoding="utf-8")
    return report


def _compiler_version() -> str:
    import subprocess
    try:
        p = subprocess.run(["gcc", "--version"], capture_output=True, text=True, timeout=10)
        return p.stdout.splitlines()[0] if p.stdout else "gcc?"
    except Exception:
        return "unknown"


def _numpy_available() -> bool:
    try:
        import numpy  # noqa: F401
        return True
    except ImportError:
        return False


def _fmt_ms(x: float) -> str:
    return f"{x:,.1f}"


def render_markdown(r: dict[str, Any]) -> str:
    t = r["timing_ms"]
    s = r["speedup"]
    m = r["memory"]
    c = r["correctness"]
    tail = r["tail_latency_ms"]
    lines: list[str] = []
    lines.append("# 织物印花耗材原生批处理基准报告\n")
    lines.append(f"生成时间：{r['generated_at']}　环境：{r['environment']['platform']} "
                 f"({r['environment']['machine']})，{r['environment']['python']}，"
                 f"逻辑 CPU {r['environment']['cpu_count_logical']}（单线程测量）\n")
    b = r["batch"]
    lines.append("## 1. 同一批次输入\n")
    lines.append(f"- 批次：`{b['batch_id']}`；{b['fabrics']:,} 张布 × "
                 f"{b['layers_per_fabric']} 色层 × 每层 {b['segments_per_layer']} 段 "
                 f"= **{b['segments_total']:,} 条墨段**")
    lines.append(f"- 输入工件：`{b['input_artifact']}`（{b['input_bytes']:,} 字节）")
    lines.append(f"- 输入 SHA-256：`{b['input_sha256']}`")
    lines.append("")
    lines.append("## 2. 输出精确一致（数据与回执对齐）\n")
    lines.append(f"- 纯 Python 标量预言机输出哈希：`{c['oracle_output_sha256']}`")
    lines.append(f"- 原生连续视图输出哈希：`{c['native_contiguous_output_sha256']}`"
                 f"（七次全部一致：{'是' if c['native_contiguous_all_runs_match'] else '否'}）")
    lines.append(f"- 原生间隔视图输出哈希：`{c['native_strided_output_sha256']}`"
                 f"（七次全部一致：{'是' if c['native_strided_all_runs_match'] else '否'}）")
    lines.append(f"- 负步长视图一致：{'是' if c['native_negative_stride_ok'] else '否'}；"
                 f"端到端重放一致：{'是' if c['e2e_replay_all_match'] else '否'}；"
                 f"**全部精确相等：{'是' if c['all_engines_exact_equal'] else '否'}**")
    lines.append("")
    lines.append("## 3. 耗时与六倍加速（预热后各七次，单位毫秒）\n")
    lines.append("| 路径 | 中位 | 均值 | 最小 | 最大 | 末次(尾部) |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    sc = t["scalar_python"]
    cc = t["native_contiguous"]
    st = t["native_strided"]
    ee = t["e2e_binary_replay"]
    lines.append(f"| 纯 Python 逐扫描线标量 | {_fmt_ms(sc['median_ms'])} | "
                 f"{_fmt_ms(sc['mean_ms'])} | {_fmt_ms(sc['min_ms'])} | "
                 f"{_fmt_ms(sc['max_ms'])} | {_fmt_ms(sc['last_ms'])} |")
    lines.append(f"| 原生 C · 连续视图(含整理/调用/还原) | {_fmt_ms(cc['median_ms'])} | "
                 f"{_fmt_ms(cc['mean_ms'])} | {_fmt_ms(cc['min_ms'])} | "
                 f"{_fmt_ms(cc['max_ms'])} | {_fmt_ms(cc['last_ms'])} |")
    lines.append(f"| 原生 C · 间隔视图(非连续步长) | {_fmt_ms(st['median_ms'])} | "
                 f"{_fmt_ms(st['mean_ms'])} | {_fmt_ms(st['min_ms'])} | "
                 f"{_fmt_ms(st['max_ms'])} | {_fmt_ms(st['last_ms'])} |")
    lines.append(f"| 端到端二进制重放(读文件+解析+原生+还原) | {_fmt_ms(ee['median_ms'])} | "
                 f"{_fmt_ms(ee['mean_ms'])} | {_fmt_ms(ee['min_ms'])} | "
                 f"{_fmt_ms(ee['max_ms'])} | {_fmt_ms(ee['last_ms'])} |")
    lines.append("")
    lines.append(f"**中位加速比：连续视图 {s['contiguous_speedup_median_ratio']}×，"
                 f"间隔视图 {s['strided_speedup_median_ratio']}×；阈值 ≥ "
                 f"{s['threshold']}×；两组达标："
                 f"{'是' if s['both_groups_pass'] else '否'}。**\n")
    lines.append("原生分段平均耗时(ms)：")
    lines.append(f"- 连续：整理 {cc['phase_avg']['prepare_ms']} / "
                 f"调用 {cc['phase_avg']['call_ms']} / 还原 {cc['phase_avg']['restore_ms']}")
    lines.append(f"- 间隔：整理 {st['phase_avg']['prepare_ms']} / "
                 f"调用 {st['phase_avg']['call_ms']} / 还原 {st['phase_avg']['restore_ms']}")
    lines.append("")
    lines.append("## 4. 尾部耗时\n")
    lines.append(f"- 原生连续末次 {_fmt_ms(tail['native_contiguous_last'])} ms，"
                 f"七次最大 {_fmt_ms(tail['native_contiguous_max'])} ms")
    lines.append(f"- 原生间隔末次 {_fmt_ms(tail['native_strided_last'])} ms，"
                 f"七次最大 {_fmt_ms(tail['native_strided_max'])} ms")
    lines.append(f"- 端到端重放末次 {_fmt_ms(tail['e2e_replay_last'])} ms，"
                 f"最大 {_fmt_ms(tail['e2e_replay_max'])} ms")
    lines.append("")
    lines.append("## 5. 额外峰值常驻内存（独立 memcheck 子进程）\n")
    lines.append(f"- C 内核 gather 缓冲：{m['native_kernel_alloc_mib']} MiB "
                 f"（{m['segments_total']:,} 条 × 32 B，确定性分配），"
                 f"限值 {m['memory_limit_mib']} MiB")
    lines.append(f"- /proc 实测原生调用峰值增量（VmHWM − 调用前 VmRSS）："
                 f"**{m['native_extra_peak_measured_mib']} MiB**，达标："
                 f"{'是' if m['native_extra_peak_pass'] else '否'}")
    lines.append(f"- 子进程整体 VmHWM：{m['vm_hwm_kib']/1024:.1f} MiB"
                 f"（调用前 VmRSS {m['rss_before_native_kib']/1024:.1f} MiB，"
                 f"已含解释器与 25 MiB 紧凑输入表）")
    lines.append(f"- getrusage 交叉值 ru_maxrss："
                 f"{m.get('ru_maxrss_kib_getrusage', 0)/1024:.1f} MiB"
                 f"（部分虚拟化环境该记账偶发偏大，以 /proc VmHWM 为准）")
    lines.append(f"- 原生调用本身耗时 {m['native_call_ms']} ms，F0 合计="
                 f"{m['fabric_total_0']}（与标量一致）")
    lines.append("")
    if r.get("revision_delta"):
        rd = r["revision_delta"]
        o = rd["observed"]
        lines.append("## 6. 一次修订的实付差额（同一台账）\n")
        lines.append(f"- F-B v1 合计 {o['F_B_v1_total']} 点 → v2（仅 F-B/L0 一条段延长）"
                     f"合计 {o['F_B_v2_total']} 点；**实付差额 "
                     f"{o['revision_delta_points']:+d} 点**")
        ap = o["F_B_adjust_posting"]
        lines.append(f"- 修订入账：outcome={ap['outcome']}，delta={ap['delta']}，"
                     f"余额推进到 {ap['balance_after']}")
        lines.append(f"- 防护检查全部通过：{'是' if rd['all_checks_passed'] else '否'}")
        lines.append(f"- 明细见 `{rd['report']}`")
        lines.append("")
    lines.append("## 7. 验收结论\n")
    cr = r["criteria"]
    for k, v in cr.items():
        lines.append(f"- {k}: **{'PASS' if v else 'FAIL'}**")
    lines.append("")
    lines.append(f"**总体：{'PASS —— 速度、一致性、内存、修订记账全部满足' if r['overall_pass'] else 'FAIL —— 见上述指标'}**")
    lines.append("")
    return "\n".join(lines)
