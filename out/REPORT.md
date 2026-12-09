# 印花耗材批处理 —— 本地构建 / 重放 / 对账 / 记账 总报告

本报告由 `python -m clothbatch.cli report` 一键生成，所有数字来自本机实际运行；基准明细见 [`out/bench_report.md`](bench_report.md) 与 [`out/bench_report.json`](bench_report.json)，修订台账明细见 [`out/revision/revision_report.json`](revision/revision_report.json)。

## A. 样例批次（接边/嵌套/重合/跨负坐标/空行/镜像/32位边界/坏布）

- 输入：`samples/batch_edge.json`
- 输入 SHA-256：`bdc20b4b1b9d6f508e5be04bf211d800ab4348704f0ffef999f11377df6f742c`
- 输出 SHA-256：`c5467f0e8807f45cf40e7c1c90704c1ce8bcefddfd6db12ef173673ff937ca95`（纯 Python 标量与原生 C 精确一致）
- 合法布 7 张，坏布 2 张（F07/F08 均报告原因，F09 合法布照常处理）
- 合法布合计总覆盖点：**4,294,968,486**
- 样例期望值核对退出码：0（0=全部通过）

| 布 | revision | 色层点数 | 合计 | 状态/原因 |
|---|---:|---|---:|---|
| F01-ADJ-EDGE | 1 | L0=15, L1=5 | 15 | OK |
| F02-NEST | 1 | L0=100, L1=10, L2=3, L3=100 | 100 | OK |
| F03-NEG-CROSS | 1 | L0=14, L1=7, L2=6 | 18 | OK |
| F04-EMPTY-ROWS | 1 | L0=14, L1=8 | 14 | OK |
| F05-MIRROR | 1 | L0=150, L1=890, L2=10 | 1,040 | OK |
| F06-BOUND32 | 1 | L0=4,294,967,295, L1=7, L2=8, L3=1 | 4,294,967,296 | OK |
| F07-REVERSED-BAD | 1 | - | - | ERROR: reversed_interval: 布 F07-REVERSED-BAD 色层 L0(layers[0]) 第 0 条墨段 y=0 的 x0=10 必须严格小于 x1=5 |
| F08-TYPE-BAD | 1 | - | - | ERROR: malformed_fabric: 需要整数，得到 str: '8' |
| F09-AFTER-BAD | 1 | L0=3 | 3 | OK |

## B. 热负载基准（12,288 布 × 4 层 × 16 段）

- 输入工件 `out/hot_batch.bin`，输入 SHA-256：`fbd7e1242e2907ddba9af0fd4e7828e98070681c1a9083c2c33ac66236a70043`
- 标量/原生输出哈希均为 `5bb2f4fd6ddb8a99efbea952028e5e6adb46955855c8c7730b1fffb5d8024cec`，七次重复与负步长/端到端重放全部一致
- 中位耗时：标量 627.1 ms；原生连续 36.7 ms （**17.102×**）；原生间隔 49.3 ms （**12.727×**）；要求两组 ≥ 6×：**达标**
- 尾部耗时（末次/最大 ms）：连续 36.3/37.2；间隔 42.3/54.7；端到端重放 49.3/65.9
- 原生额外峰值内存：C 确定性缓冲 24.0 MiB；/proc 实测峰值增量 36.1 MiB（限值 64，达标：是）；探测进程 VmHWM 86.2 MiB

## C. 一次修订的实付差额

- F-B：v1 合计 25 → v2 合计 30，**实付差额 +5 点**；同版重放不重复记账、旧版逆写被拒、同版异内容冲突被拒：**全部通过**

## D. 验收判据汇总

- speedup_ge_6_both_views: **PASS**
- native_extra_peak_rss_le_64mib: **PASS**
- correctness_exact: **PASS**
- revision_delta_recorded: **PASS**
- 样例期望值核对: **PASS**

## 最终结论：**全部通过 ✅**
