"""样例批次：纯 Python 标量 vs 原生 C 的精确对照，以及视图/步长/顺序契约。"""
import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from clothbatch import native as native_mod  # noqa: E402
from clothbatch.model import (load_batch_file, table_from_batch,  # noqa: E402
                              validate_batch)
from clothbatch.pipeline import run_check  # noqa: E402
from clothbatch.scalar import counts_from_batch, counts_from_table, union_point_count  # noqa: E402

SAMPLE = ROOT / "samples" / "batch_edge.json"

EXPECTED = {
    # fabric_id: (layer_points(实际层), total)
    "F01-ADJ-EDGE": ([15, 5], 15),
    "F02-NEST": ([100, 10, 3, 100], 100),
    "F03-NEG-CROSS": ([14, 7, 6], 18),
    "F04-EMPTY-ROWS": ([14, 8], 14),
    "F05-MIRROR": ([150, 890, 10], 1040),
    "F06-BOUND32": ([4294967295, 7, 8, 1], 4294967296),
    "F09-AFTER-BAD": ([3], 3),
}
BAD_REASONS = {
    "F07-REVERSED-BAD": "reversed_interval",
    "F08-TYPE-BAD": "non_integer",  # 解析期/校验期任一阶段给出的关键片段
}


class EdgeSampleCrossCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        native_mod.build_library()
        cls.batch, cls.raw = load_batch_file(SAMPLE)
        import hashlib
        cls.input_sha = hashlib.sha256(cls.raw).hexdigest()
        cls.validation = validate_batch(cls.batch)
        cls.report = run_check(cls.batch, cls.input_sha, use_native=True,
                               crosscheck=True)

    def test_validation_isolates_bad_fabrics(self):
        statuses = {s.fabric_id: s for s in self.validation.statuses}
        self.assertTrue(statuses["F07-REVERSED-BAD"].ok is False)
        self.assertIn("reversed_interval", statuses["F07-REVERSED-BAD"].reason)
        self.assertTrue(statuses["F08-TYPE-BAD"].ok is False)
        # 字符串坐标在逐布解析阶段被捕获为 malformed_fabric 原因，
        # 而不是让整批加载失败。
        self.assertIn("malformed_fabric", statuses["F08-TYPE-BAD"].reason)
        self.assertIn("整数", statuses["F08-TYPE-BAD"].reason)
        ok_ids = [s.fabric_id for s in self.validation.statuses if s.ok]
        self.assertEqual(ok_ids, [
            "F01-ADJ-EDGE", "F02-NEST", "F03-NEG-CROSS", "F04-EMPTY-ROWS",
            "F05-MIRROR", "F06-BOUND32", "F09-AFTER-BAD"])

    def test_expected_counts_per_fabric_and_layer(self):
        for fr in self.report.fabrics:
            if fr.fabric_id in EXPECTED:
                exp_layers, exp_total = EXPECTED[fr.fabric_id]
                got_layers = [l["points"] for l in fr.layers]
                self.assertEqual(
                    got_layers, exp_layers,
                    msg=f"{fr.fabric_id} 层计数 {got_layers} != {exp_layers}")
                self.assertEqual(fr.total, exp_total,
                                 msg=f"{fr.fabric_id} 合计 {fr.total} != {exp_total}")
        self.assertEqual(self.report.grand_total, 4_294_968_486)

    def test_scalar_and_native_matrices_exact_equal(self):
        sc = self.report.scalar
        nc = self.report.native
        self.assertIsNotNone(nc)
        self.assertEqual(sc.fabric_total, nc.fabric_total)
        self.assertEqual(sc.layer_points, nc.layer_points)
        # 输出哈希是同一批输入/输出对齐的凭据
        self.assertEqual(
            sc.output_hash(self.batch.batch_id),
            nc.output_hash(self.batch.batch_id))

    def test_half_open_adjacency_no_extra_point(self):
        # 历史缺陷：相邻墨段多出一个点（闭区间 +1）。半开语义必须为 12。
        self.assertEqual(union_point_count([(0, 5), (5, 12)]), 12)
        self.assertEqual(union_point_count([(0, 5), (5, 12), (12, 13)]), 13)
        # 完全重合只计一次
        self.assertEqual(union_point_count([(0, 100)] * 4), 100)
        # 嵌套
        self.assertEqual(union_point_count([(0, 100), (20, 30), (25, 28)]), 100)
        # 跨负坐标
        self.assertEqual(union_point_count([(-10, -2), (-5, 3), (0, 7)]), 17)
        # 32 位边界段长不溢出
        self.assertEqual(union_point_count([(-2147483648, 2147483647)]),
                         4_294_967_295)

    def test_strided_and_negative_views_match(self):
        table = table_from_batch(self.batch, self.validation)
        oracle = counts_from_table(table)
        for view in (native_mod.VIEW_CONTIGUOUS, native_mod.VIEW_STRIDED,
                     native_mod.VIEW_NEGATIVE):
            fab, lay = native_mod.native_counts(table, view=view)
            self.assertEqual(fab, oracle.fabric_total, msg=f"view={view} fabric")
            self.assertEqual(lay, oracle.layer_points, msg=f"view={view} layers")

    def test_segment_order_independence(self):
        # 反转每张布每层的墨段提交顺序，结果必须不变（排序并集）。
        shuffled = copy.deepcopy(self.batch)
        for fab in shuffled.fabrics:
            for lyr in fab.layers:
                lyr.segments.reverse()
        v2 = validate_batch(shuffled)
        table = table_from_batch(shuffled, v2)
        rep = run_check(shuffled, "order-sha", use_native=True, crosscheck=True)
        base_totals = [fr.total for fr in self.report.fabrics if fr.ok]
        shuf_totals = [fr.total for fr in rep.fabrics if fr.ok]
        self.assertEqual(shuf_totals, base_totals)
        # 间隔视图在乱序输入上同样一致
        fab, lay = native_mod.native_counts(table, native_mod.VIEW_STRIDED)
        self.assertEqual(fab, self.report.native.fabric_total)

    def test_fabric_order_and_layer_source_preserved(self):
        # 输出槽位严格按原布序与层序：重放后按 fabric_id 对齐取值。
        by_id = {fr.fabric_id: fr for fr in self.report.fabrics}
        self.assertEqual(
            [l["layer_id"] for l in by_id["F02-NEST"].layers],
            ["L0", "L1", "L2", "L3"])
        self.assertEqual(by_id["F02-NEST"].layers[3]["points"], 100)

    def test_input_file_hash_is_stable(self):
        import hashlib
        self.assertEqual(hashlib.sha256(SAMPLE.read_bytes()).hexdigest(),
                         self.report.input_sha256)
        self.assertEqual(self.report.input_sha256, self.input_sha)


class MalformedBatchHandling(unittest.TestCase):
    def test_string_coordinate_fabric_reported_not_fatal(self):
        # 样例 F08 本身就是字符串坐标：整批仍可加载，F08 带原因，其余处理。
        batch, raw = load_batch_file(SAMPLE)
        self.assertEqual(len(batch.fabrics), 9)
        v = validate_batch(batch)
        f08 = next(s for s in v.statuses if s.fabric_id == "F08-TYPE-BAD")
        self.assertFalse(f08.ok)
        self.assertIsNotNone(f08.reason)

    def test_root_level_bad_batch_still_raises(self):
        from clothbatch.model import BatchFormatError, batch_from_dict
        with self.assertRaises(BatchFormatError):
            batch_from_dict({"batch_id": "X"})  # 缺 fabrics

    def test_runtime_bad_fabric_isolated(self):
        from clothbatch.model import Batch, Fabric, Layer, Segment
        good = Fabric("G1", 1, [Layer("L0", [Segment(0, 0, 3)])])
        bad_rev = Fabric("B1", 1, [Layer("L0", [Segment(0, 9, 2)])])
        after = Fabric("G2", 1, [Layer("L0", [Segment(5, -4, 4)])])  # [-4,4) 长8
        batch = Batch("UNIT-ISO", [good, bad_rev, after])
        rep = run_check(batch, "unit-sha", use_native=True, crosscheck=True)
        self.assertEqual(rep.fabrics[0].total, 3)
        self.assertFalse(rep.fabrics[1].ok)
        self.assertIn("reversed_interval", rep.fabrics[1].reason)
        self.assertEqual(rep.fabrics[2].total, 8)
        self.assertEqual(rep.grand_total, 11)


if __name__ == "__main__":
    unittest.main(verbosity=2)
