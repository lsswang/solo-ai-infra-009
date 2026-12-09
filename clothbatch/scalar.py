"""独立的纯 Python 逐扫描线标量参考实现（对照预言机）。

与 native/cov.c 完全独立：这里不做任何向量化/跨语言调用，只按
“扫描线 y -> 该线上的左闭右开区间列表 -> 标量排序 + 逐段合并”
的最直白路径结算。它的输出被用作原生版本的正确性基准，
也用于样例/重放时的双引擎精确对账。

关键语义（与历史缺陷对照）：
  * 左闭右开 [a,b) 的整数点数是 b-a，不是 b-a+1；
  * 相接区间 [a,b) 与 [b,c) 合并为 [a,c)，长度 c-a，不额外 +1；
  * 重叠区间只计一次；跨色层的全部区间在同一 (布, 扫描线) 上求并集；
  * 分组键始终带布序号，空行/无段扫描线不会把上一张布的状态带过来。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable

from .model import Batch, BatchValidation, SegmentTable, canonical_hash


@dataclass
class CoverageCounts:
    """与原生输出同形的计数结果：F 布 x L 色层 + 每布合计。"""
    n_fab: int
    n_lay: int
    fabric_total: list[int]
    layer_points: list[list[int]]

    def output_hash(self, batch_id: str | None = None) -> str:
        payload = {
            "batch_id": batch_id,
            "fabric_total": self.fabric_total,
            "layer_points": self.layer_points,
        }
        return canonical_hash(payload)


def union_point_count(intervals: Iterable[tuple[int, int]]) -> int:
    """对一条扫描线上的 (x0,x1) 半开区间求并集点数（标量排序合并）。"""
    iv = sorted(intervals)
    if not iv:
        return 0
    total = 0
    cur_l, cur_r = iv[0]
    for left, right in iv[1:]:
        if left <= cur_r:          # 相交或端点相接：并入当前并集
            if right > cur_r:
                cur_r = right
        else:                       # 出现空隙：结算当前并集
            total += cur_r - cur_l  # 半开长度即整数覆盖点数
            cur_l, cur_r = left, right
    total += cur_r - cur_l
    return total


def counts_from_table(table: SegmentTable) -> CoverageCounts:
    """热负载基准使用：直接遍历紧凑列存表的纯 Python 标量路径。"""
    n_fab, n_lay = table.n_fab, table.n_lay
    layer_groups: dict[tuple[int, int, int], list[tuple[int, int]]] = defaultdict(list)
    fabric_groups: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)

    ycol, x0col, x1col, fcol, lcol = (
        table.y, table.x0, table.x1, table.f, table.l)
    for i in range(len(table)):
        f = fcol[i]
        l = lcol[i]
        y = ycol[i]
        pair = (x0col[i], x1col[i])
        layer_groups[(f, l, y)].append(pair)
        fabric_groups[(f, y)].append(pair)

    layer_points = [[0] * n_lay for _ in range(n_fab)]
    for (f, l, _y), ivs in layer_groups.items():
        layer_points[f][l] += union_point_count(ivs)

    fabric_total = [0] * n_fab
    for (f, _y), ivs in fabric_groups.items():
        fabric_total[f] += union_point_count(ivs)

    return CoverageCounts(n_fab, n_lay, fabric_total, layer_points)


def counts_from_batch(batch: Batch,
                      validation: BatchValidation | None = None) -> CoverageCounts:
    """样例/重放使用：沿领域对象模型逐布、逐色层、逐扫描线结算。"""
    if validation is None:
        from .model import validate_batch
        validation = validate_batch(batch)
    n_fab = len(batch.fabrics)
    n_lay = max((len(fab.layers) for fab in batch.fabrics), default=1)
    n_lay = max(1, n_lay)

    layer_points = [[0] * n_lay for _ in range(n_fab)]
    fabric_total = [0] * n_fab

    for fi, fab in enumerate(batch.fabrics):
        if not validation[fi].ok:
            # 坏布不产生计数；原因由校验/回执层报告，相邻布不受影响。
            continue
        # 布级：每条扫描线收集所有色层的区间
        scanline_all: dict[int, list[tuple[int, int]]] = defaultdict(list)
        for li, lyr in enumerate(fab.layers):
            scanline_layer: dict[int, list[tuple[int, int]]] = defaultdict(list)
            for seg in lyr.segments:
                scanline_layer[seg.y].append((seg.x0, seg.x1))
                scanline_all[seg.y].append((seg.x0, seg.x1))
            for y, ivs in scanline_layer.items():
                layer_points[fi][li] += union_point_count(ivs)
        for y, ivs in scanline_all.items():
            fabric_total[fi] += union_point_count(ivs)

    return CoverageCounts(n_fab, n_lay, fabric_total, layer_points)
