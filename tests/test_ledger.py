"""耗材账测试：幂等重送、修订差额、旧版逆写防护、同版异内容冲突、坏布隔离。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from clothbatch.ledger import Ledger  # noqa: E402
from clothbatch.revision_demo import run_revision_demo  # noqa: E402


class RevisionLedgerScenario(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.wd = Path(cls.tmp.name) / "rev"
        cls.report = run_revision_demo(cls.wd)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_all_ledger_guarantees_hold(self):
        self.assertTrue(self.report["all_checks_passed"],
                        msg=json.dumps(self.report["checks"], ensure_ascii=False, indent=2))
        checks = self.report["checks"]
        for name, ok in checks.items():
            self.assertTrue(ok, msg=f"检查未通过: {name}")

    def test_revision_delta_is_exactly_five(self):
        o = self.report["observed"]
        self.assertEqual(o["F_B_v1_total"], 25)
        self.assertEqual(o["F_B_v2_total"], 30)
        self.assertEqual(o["revision_delta_points"], 5)
        self.assertEqual(o["F_B_final_balance"], 30)
        self.assertEqual(o["F_B_final_revision"], 2)
        kinds = [(e["kind"], e["delta_points"], e["balance_points"])
                 for e in o["F_B_ledger_entries"]]
        self.assertEqual(kinds, [("settle", 25, 25), ("adjust", 5, 30)])

    def test_replay_and_stale_and_conflict_outcomes(self):
        steps = {s["step"]: s for s in self.report["steps"]}
        v1_replay = steps["2-replay-v1-idempotent"]
        # 重放后分录数与首次结算相同（3 条：F-A/F-B/F-C 各一）
        self.assertEqual(v1_replay["ledger_entry_count"], 3)
        replay_fb = next(p for p in v1_replay["postings"] if p["fabric_id"] == "F-B")
        self.assertEqual(replay_fb["outcome"], "duplicate")
        # v2 中只有 F-B 是 adjusted(+5)，其余两张 duplicate
        v2 = steps["3-revise-fb-layer-to-v2"]
        adjusted = [p for p in v2["postings"] if p["outcome"] == "adjusted"]
        self.assertEqual(len(adjusted), 1)
        self.assertEqual(adjusted[0]["fabric_id"], "F-B")
        self.assertEqual(adjusted[0]["delta"], 5)
        # 从未送达的更早 revision=0 在 v2 之后到达 -> stale，余额不变
        stale = steps["4-deliver-older-rev0-stale"]
        stale_fb = next(p for p in stale["postings"] if p["fabric_id"] == "F-B")
        self.assertEqual(stale_fb["outcome"], "stale")
        self.assertEqual(stale_fb["balance_after"], 30)
        # v1 在 v2 之后原样重送：同版同内容 -> 幂等 duplicate，不逆写
        v1_again = steps["5-redeliver-v1-after-v2-idempotent"]
        again_fb = next(p for p in v1_again["postings"] if p["fabric_id"] == "F-B")
        self.assertEqual(again_fb["outcome"], "duplicate")
        self.assertEqual(again_fb["balance_after"], 30)
        # 同 revision=2 不同内容 -> conflict
        conflict = steps["6-same-revision-different-content-conflict"]
        cf = next(p for p in conflict["postings"] if p["fabric_id"] == "F-B")
        self.assertEqual(cf["outcome"], "conflict")
        # 最终账仍为 v2 的 30；F-B 只有 settle+adjust 两条分录
        with Ledger(self.wd / "ledger.db") as ledger:
            self.assertEqual(ledger.balance("F-B"), 30)
            self.assertEqual(ledger.settled_revision("F-B"), 2)
            self.assertEqual(ledger.entry_count(), 4)  # 3 settle + 1 adjust


class InvalidFabricLedger(unittest.TestCase):
    def test_invalid_fabric_recorded_but_valid_settled(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "l.db"
            with Ledger(db) as led:
                receipt = led.settle_batch(
                    batch_id="B", input_sha256="in", output_sha256="out",
                    fabrics=[
                        {"index": 0, "fabric_id": "OK1", "revision": 1,
                         "ok": True, "total": 12, "reason": None},
                        {"index": 1, "fabric_id": "BAD1", "revision": 1,
                         "ok": False, "total": None,
                         "reason": "reversed_interval: x0=9 >= x1=2"},
                    ],
                    fabric_content_hashes={"OK1": "h1", "BAD1": "h2"})
                outcomes = {p["fabric_id"]: p["outcome"] for p in receipt["postings"]}
                self.assertEqual(outcomes, {"OK1": "settled", "BAD1": "invalid"})
                self.assertEqual(led.balance("OK1"), 12)
                self.assertIsNone(led.balance("BAD1"))
                self.assertEqual(led.entry_count(), 1)
                # 坏布重复送达仍标记 invalid/duplicate 且不产生分录
                receipt2 = led.settle_batch(
                    batch_id="B2", input_sha256="in2", output_sha256="out2",
                    fabrics=[{"index": 1, "fabric_id": "BAD1", "revision": 1,
                              "ok": False, "total": None,
                              "reason": "reversed_interval"}],
                    fabric_content_hashes={"BAD1": "h2"})
                p = receipt2["postings"][0]
                self.assertIn(p["outcome"], ("invalid", "duplicate"))
                self.assertEqual(led.entry_count(), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
