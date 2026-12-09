# 印花耗材批处理与耗材记账流程（clothbatch）

> 印花耗材只结算**真正覆盖过的面积**。
> 每张布的多道色层由整数扫描线上的**左闭右开**墨段 `[x0, x1)` 表示；
> 同一条扫描线上的重叠/接边/嵌套/重合只计一次覆盖点。
> 本项目提供：可本地构建的 **C 原生批处理内核**、独立的**纯 Python 逐扫描线
> 标量对照实现**、SQLite **耗材台账**（幂等重送 / 修订差额 / 版本单调防护）、
> 覆盖全部边界情形的样例、以及可重放的七次基准与报告。

全部运行仅依赖 Python 3.11 标准库（`ctypes / array / sqlite3 / json /
unittest`）与 `gcc/make`，**无需联网、无需 pip 安装任何包**。

## 一分钟复现

```bash
cd /workspace

make                 # 构建 native/libcov.so（gcc -O3 -std=c11，零警告）
make test            # 构建并运行 15 个对照/台账测试
make sample          # 边界样例双引擎对账 + 写入 out/sample_ledger.db
make report          # 一键：样例 + 热负载七次基准 + 内存探测 + 修订差额 → out/REPORT.md
# 或分步：
python3 -m clothbatch.cli build
python3 -m clothbatch.cli sample --fresh
python3 -m clothbatch.cli revision-demo
python3 -m clothbatch.cli bench --runs 7
python3 -m clothbatch.cli replay --input samples/batch_edge.json \
    --ledger out/ledger.db --receipt-dir out/receipts
```

最近一次正式运行环境：`Linux 6.8.0 aarch64 (Apple Silicon 虚拟化) / gcc 12.2 /
Python 3.11.2`，cgroup 单核配额、单线程测量。结果（`out/bench_report.json`，
2026-12-09T16:48:41Z，预热后各七次）：

| 路径 | 中位耗时 | 七次最小–最大 (ms) | 中位加速比 |
|---|---:|---:|---:|
| 纯 Python 逐扫描线标量 | 627.1 ms | 542.6 – 694.0 | 1.0×（基准） |
| 原生 C · 连续视图（含入参整理+跨语言调用+结果还原） | **36.7 ms** | 36.0 – 37.2 | **17.10×** |
| 原生 C · 间隔/非连续步长视图 | **49.3 ms** | 42.3 – 54.7 | **12.73×** |
| 端到端二进制重放（读文件+解析+原生+还原+哈希） | 53.0 ms | 49.3 – 65.9 | — |

两组中位加速比均 **≥ 6×**（多次重跑在 11.5–17.1× 间，余量充足）；
原生内核大块堆分配固定为 786,432×32 B = **24.0 MiB**，
`/proc` 实测原生调用峰值增量 **36.1 MiB ≤ 64 MiB**；所有引擎输出哈希完全相同。

- 热输入 SHA-256：`fbd7e1242e2907ddba9af0fd4e7828e98070681c1a9083c2c33ac66236a70043`
  （工件 `out/hot_batch.bin`，确定性生成，多次运行字节不变）
- 统一输出 SHA-256：`5bb2f4fd6ddb8a99efbea952028e5e6adb46955855c8c7730b1fffb5d8024cec`
  （标量 / 原生连续 / 原生间隔 / 负步长 / 端到端重放、七次重复全部一致）
- 一次修订实付差额：F-B 25 → 30 点，**Δ=+5**，台账余额推进到 30，全部防护检查通过。

> 说明：本虚拟化环境中 `resource.getrusage(RUSAGE_SELF).ru_maxrss` 在由基准进程
> 派生的探测子进程里会记账成父进程的峰值（约 300 MiB，明显失真）；项目以
> `/proc/self/status` 的 `VmHWM/VmRSS` 与 C 端确定性分配量作为内存判据，
> 报告中同时保留原始 rusage 值以备查。

## 需求覆盖对照

| 任务要求 | 落地位置与证据 |
|---|---|
| 每次检查返回每布、每色层、全部色层合计覆盖点，合计交耗材账 | `pipeline.py` 构造 `FabricReport(layers[], total)`；`ledger.py` 按布入账；`out/REPORT.md` A 节、`out/sample_summary.json` |
| 独立逐扫描线标量实现对照，数据与回执精确一致 | `scalar.py: counts_from_batch / counts_from_table / union_point_count`；`pipeline._assert_counts_equal`；`tests/test_crosscheck.py`；报告输出哈希 |
| 样例含接边、嵌套、完全重合、跨负坐标、空行、镜像、近 32 位边界合法段 | `samples/batch_edge.json`（F01–F06）；测试断言逐层/逐布精确值 |
| 负步长、非连续视图进入，保持原布序与色层来源 | `native/cov.c` ABI（列+有符号字节步长）；`native.py` 三种视图；`test_strided_and_negative_views_match`；基准间隔组 |
| 只改一张布一道层 → 只重结该张差额 | `revision_demo.py` 六步剧情；`ledger._settle_one` 的 adjust 分支；`out/revision/revision_report.json`（Δ=+5，仅 F-B adjusted） |
| 同一版重复送达不重复记账 | `delivery` 主键 `(fabric_id,revision)` + 内容指纹；相同指纹 → `duplicate`，不写分录；测试 `test_replay_and_stale_and_conflict_outcomes` |
| 已结算后较早修订不能逆写 | `fabric_state.settled_revision` 单调守卫；更低 revision → `stale`，余额不动；演示 step 4/5 |
| 同版本不同内容拒绝 | 内容指纹不一致 → `conflict`；演示 step 6 |
| 无法形成有效墨段的一张报告原因，相邻合法布仍处理 | `model.validate_batch`（含逐布解析容错 `Fabric.parse_error`）；F07 反向段、F08 字符串坐标；F09 坏布后合法；`test_runtime_bad_fabric_isolated` |
| 热负载 12,288×4×16，C/C++/Rust 原生、同机单线程 | `native/cov.c`（C11）；`bench.generate_hot_table`（786,432 段）；全部代码单线程 |
| 比较纯 Python 标量与原生，含入参整理/跨语言调用/结果还原 | `bench.run_benchmark` 计时三段 `prepare/call/restore`；`native.native_run` |
| 预热后连续与间隔各七次，两组中位 ≥ 6× | `out/bench_report.json: speedup`（17.10× / 12.73×），`bench_report.md` |
| 额外峰值常驻内存 ≤ 64 MiB | `bench.memcheck` 独立子进程；`memory` 段；24.0 MiB 内核缓冲 / 36.1 MiB 实测增量 |
| 记录尾部耗时与一次修订实付差额，报告对齐同一批次输入输出 | `tail_latency_ms`；`revision_delta`；每个报告都带 `input_sha256/output_sha256` |
| 可本地构建并重放 | `Makefile`、`scripts/run_tests.sh`、`scripts/run_report.sh`；`cli replay`；二进制表 `SegmentTable` 可写/读 `out/hot_batch.bin` |

## 输入格式

批次为一个 JSON 对象：

```json
{
  "schema": "cloth-batch/1",
  "batch_id": "BATCH-EDGE-001",
  "fabrics": [
    {
      "fabric_id": "F01-ADJ-EDGE",
      "revision": 1,
      "layers": [
        { "layer_id": "L0", "segments": [
          { "y": 0, "x0": 0, "x1": 5 },
          [0, 5, 12]
        ]}
      ]
    }
  ]
}
```

- 墨段两种写法：对象 `{"y","x0","x1"}` 或紧凑数组 `[y, x0, x1]`，均表示
  扫描线 `y` 上的左闭右开整数列区间 `[x0, x1)`，点数 = `x1 - x0`。
- 坐标与 `y` 必须是整数（拒绝布尔/字符串/非整浮点）且落在 int64；
  `x0 < x1` 才是有效墨段（`x0==x1` 空段、`x0>x1` 反向段均判该布无效并给原因）。
- 解析期错误（如坐标是字符串）被**逐布捕获**为 `parse_error`，不会让整批失败；
  批次根级错误（缺 `batch_id/fabrics`）才是致命的 `BatchFormatError`。
- `revision` 为台账版本号（整数，默认 1）；同一布的修订必须单调递增。

样例关键期望值（测试与 `cli sample` 内置同一组断言）：

| 布 | 各层点数 | 合计 | 覆盖的考点 |
|---|---|---:|---|
| F01-ADJ-EDGE | L0=15, L1=5 | 15 | 接边 `[0,5)+[5,12)`=12 不+1；跨层重叠 |
| F02-NEST | 100, 10, 3, 100 | 100 | 嵌套 + 四层完全重合只计外层 |
| F03-NEG-CROSS | 14, 7, 6 | 18 | 跨负坐标/跨零；负扫描线 y=-4 独立成行 |
| F04-EMPTY-ROWS | 14, 8 | 14 | 仅 y=0/100 有墨，空行不串布 |
| F05-MIRROR | 150, 890, 10 | 1,040 | 镜像 `[a,b)→[W-b,W-a)` 与镜像嵌套 |
| F06-BOUND32 | 4,294,967,295 / 7 / 8 / 1 | 4,294,967,296 | 贴 int32 边界，段长 2³² 用 int64 求差 |
| F07-REVERSED-BAD | — | 错误 | `reversed_interval` 原因 |
| F08-TYPE-BAD | — | 错误 | `malformed_fabric`（字符串坐标） |
| F09-AFTER-BAD | 3 | 3 | 坏布之后的合法布照常处理 |

合法布合计 **4,294,968,486**。

## 算法语义（两个引擎共用同一语义、各自独立实现）

1. 按 `(布, 扫描线 y)` 收集该布**所有色层**的区间求并集 → 布合计（耗材量）；
2. 按 `(布, 色层, y)` 分别求并集 → 每道色层点数（来源可追溯）；
3. 区间排序后标量合并：`left <= cur_right` 即相交或端点相接，扩展右端；
   否则结算 `cur_right - cur_left`（半开长度即整数点数，**绝不 +1**）；
4. 分组键始终含布序号，每条扫描线合并状态在组结束即清零——
   从根上消除“镜像张空行被上张布占用”的跨布状态残留；
5. 坐标/长度全程 int64，避免近 32 位边界的差值溢出。

原生内核 `native/cov.c` 的做法：按有符号字节步长把列 gather 成
`cov_row_t{y,x0,x1,fabric,layer}`（32 B/条）→ 一次 `qsort`
（键 `fabric,y,x0,x1,layer`）→ 一趟扫描同时维护布级并集器与每色层并集器，
结果直接写入按原始布序/层序索引的输出槽。C ABI：

```c
int cov_compute_cols(
    const int64_t *y,  int64_t y_stride,    /* 字节步长，可为负 */
    const int64_t *x0, int64_t x0_stride,
    const int64_t *x1, int64_t x1_stride,
    const int32_t *fi, int64_t fi_stride,
    const int32_t *li, int64_t li_stride,
    size_t n, int32_t n_fab, int32_t n_lay,
    int64_t *fab_out, int64_t *lay_out);     /* lay_out[f*n_lay+l] */
```

Python 侧 `clothbatch/native.py` 提供三种视图：`contiguous`（紧凑 `array`
零拷贝）、`strided`（每列二倍槽位空洞、`array[::2]=src` 批量整理）、
`negative`（基址移到末元素、负步长反向读取）。物理进入顺序任意，输出槽位不变。

## 耗材台账（SQLite）

数据库默认 `out/sample_ledger.db`，`cli replay --ledger` 可指定任意路径。

- `fabric_state(fabric_id PK, settled_revision, balance_points)`：每张布的
  当前已结算版本与权威合计余额；
- `delivery(fabric_id, revision PK)`：每次送达的内容指纹、结果
  `settled/adjusted/duplicate/conflict/stale/invalid`、差额与余额；
- `ledger_entry`：只有真正的资金/耗材 movement（首次 `settle` 全额、
  修订 `adjust` 记 `delta = 新合计 - 当前余额`，可为负）；
- `receipt`：每次运行的完整回执 JSON，含 `input_sha256/output_sha256`。

修订演示（`python -m clothbatch.cli revision-demo`，产物在 `out/revision/`）：

1. v1 结算：F-A=9、F-B=25、F-C=6，3 条分录；
2. 原样重放 v1：三张全 `duplicate`，分录仍 3 条（**不重复记账**）；
3. v2 仅把 F-B 的 L0 一条 `[0,10)` 延长为 `[0,20)`（revision 1→2）：
   F-B 并集 25→30，**adjust Δ=+5**，余额 30；F-A/F-C 同版同指纹 → duplicate
   （**只重结该张差额**），分录增至 4 条；
4. 补送从未送达的 F-B revision=0 → `stale`，拒绝逆写，余额仍 30；
5. v1 在 v2 后原样重送 → `duplicate`（幂等），余额仍 30；
6. 用 revision=2 但篡改内容 → `conflict`，拒绝覆盖。

## 基准方法学（可重放）

- 负载由固定种子 `20261209` 的 xorshift64 确定性生成，规模严格为
  12,288 × 4 × 16 = 786,432 段；写出 `out/hot_batch.bin`（含元数据与五列），
  其 SHA-256 即报告输入对齐哈希；
- 标量路径 `counts_from_table` 与原生路径消费**同一份列存表**；
  标量运行 7 次计时；原生连续/间隔视图在预热后各 7 次，每次计时包含
  `prepare_call`（入参整理/视图构造/输出分配）→ `cov_compute_cols`
  （ctypes 跨语言调用）→ `restore_result`（计数还原为 Python 嵌套列表）；
- 每次原生结果都构造同形 `CoverageCounts` 并比对输出哈希，七次必须与标量
  预言机哈希 `5bb2f4fd…` 完全相同；另测负步长视图与
  “读二进制文件→反序列化→原生→还原”的端到端 7 次；
- 统计用中位数；加速比 = 标量中位 / 原生中位；判据两组均 ≥ 6；
- 内存由独立子进程 `python -m clothbatch.cli memcheck` 测量，
  以 `/proc/self/status` 的 VmRSS/VmHWM 为准；
- 修订差额在同一基准进程内调用真实台账流程并写入报告 `revision_delta` 段；
- 复现：`make report RUNS=7`（约 7 秒，机器繁忙时绝对耗时会波动，
  但 12× 以上的中位余量使判据稳定）。

## 目录结构

```
/workspace
├── Makefile                  # make all/test/sample/report/clean
├── README.md
├── .gitignore
├── native/
│   └── cov.c                 # C11 原生内核（列+有符号步长 ABI、排序并集）
├── clothbatch/
│   ├── model.py              # 模型/容错解析/校验/规范化哈希/紧凑列存与二进制
│   ├── scalar.py             # 独立纯 Python 逐扫描线标量参考
│   ├── native.py             # ctypes 绑定 + 连续/间隔/负步长视图 + 三段计时
│   ├── ledger.py             # SQLite 台账（幂等/单调/差额/审计/回执）
│   ├── pipeline.py           # 检查编排 + 双引擎精确对账 + 回执
│   ├── revision_demo.py      # 六步修订/幂等/防护剧情
│   ├── bench.py              # 热负载生成、七次基准、内存探测、报告渲染
│   └── cli.py                # build/memcheck/sample/replay/revision-demo/bench/report
├── tests/
│   ├── test_crosscheck.py    # 样例精确值、三视图、顺序无关、坏布隔离、哈希
│   └── test_ledger.py        # 台账全部语义
├── samples/
│   └── batch_edge.json       # 全部边界情形样例（9 布，7 合法 + 2 坏）
├── scripts/
│   ├── run_tests.sh
│   └── run_report.sh
└── out/                      # 运行产物（报告/数据库/二进制/修订件）
    ├── REPORT.md             # 一键总报告（先读这个）
    ├── bench_report.md / .json
    ├── sample_summary.json / receipts/
    ├── sample_ledger.db
    ├── hot_batch.bin
    └── revision/             # v0/v1/v2/conflict 批次、ledger.db、revision_report.json
```

## 测试

```bash
make test
# 或
python3 -m unittest discover -s tests -v
```

15 个用例覆盖：样例逐层/逐布期望值、标量↔原生矩阵与输出哈希全等、
连续/间隔/负步长三视图、段顺序反转无关、布序与色层来源保持、
半开接边不加点/重合只计一次/32 位边界不溢出、逐布坏数据隔离、
SQLite 幂等/差额/stale/conflict/坏布记账。

## 设计备注

- **为什么是并集而不是求和**：耗材按“真正覆盖过的整数点”结算，跨色层重叠
  （含完全重合、嵌套）必须去重；每层仍单独报数用于来源核对，但布合计是
  所有层区间在每条扫描线上的并集长度之和。
- **接边 bug 的根因**：闭区间习惯会把 `[a,b]` 长度算成 `b-a+1`，或在合并
  相接段时重复 +1。本流程统一半开 `[x0,x1)`，长度 `x1-x0`，合并条件
  `left <= cur_right`，`[0,5)+[5,12)` 恒为 12。
- **镜像空行串布的根因**：若用跨布共享的“当前扫描行/游标”状态，上一张布
  的尾部行会污染下一张空行布。本流程所有分组键带布序号、合并器按组重置，
  且输出按 `(f,l)` 固定槽位归位。
- 原生库为位置无关共享库，仅依赖 libc；可在任意 Linux aarch64/x86_64 上
  用 `make` 重新构建（本仓库产物为 aarch64）。
