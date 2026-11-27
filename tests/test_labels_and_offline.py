"""打印请求、物理标签与过敏原核对规则测试。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from release.engine import build_replay
from release.model import ParcelState
from tests.fixtures import FrameBuilder, PROFILE


def replay(builder):
    return build_replay(PROFILE, builder.build())


class PrintLifecycleTest(unittest.TestCase):
    def test_ack_without_paper_is_not_a_label(self):
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.print_ack("rq1", "boot1", 1)
        b.sealed("p1", 2)
        r = replay(b)
        report = r.label_reconciliation()[0]
        self.assertTrue(report.acknowledged)
        self.assertEqual(report.labels, ())
        self.assertEqual(r.view("p1").state, ParcelState.UNIDENTIFIED)

    def test_reconnect_duplicate_label_leaves_outstanding_surplus(self):
        # 同一请求重连补交，形成两张物理标签；一张贴用，另一张未作废、无下落。
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.sealed("p1", 5)
        b.print_ack("rq1", "boot1", 6)
        b.printed("rq1", "boot1", 1, "milk_tart", 7)
        b.printed("rq1", "boot1", 2, "milk_tart", 8)
        b.scan("p1", "boot1", 1, 9)
        r = replay(b)
        labels = {
            (lab.boot_id, lab.physical_no): lab
            for lab in r.label_reconciliation()[0].labels
        }
        self.assertEqual(labels[("boot1", 1)].classification, "usable")
        self.assertEqual(labels[("boot1", 2)].classification,
                         "surplus_outstanding")
        # 余签作废后不再挂账。
        b.void("boot1", 2, 20)
        r2 = replay(b)
        labels2 = {
            (lab.boot_id, lab.physical_no): lab
            for lab in r2.label_reconciliation()[0].labels
        }
        self.assertEqual(labels2[("boot1", 2)].classification, "voided")
        self.assertEqual(r2.view("p1").state, ParcelState.RELEASED)

    def test_two_parcels_cannot_share_one_live_label_identity(self):
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.sealed("p1", 5)
        b.sealed("p2", 6)
        b.printed("rq1", "boot1", 1, "milk_tart", 7)
        b.printed("rq1", "boot1", 2, "milk_tart", 8)
        b.scan("p1", "boot1", 1, 9)
        b.scan("p2", "boot1", 1, 10)  # 同一张物理标签被第二个包扫用
        r = replay(b)
        # p1 曾放行后被冲突推翻 -> 撤销；p2 从未放行 -> 暂存待查。两者都被阻断。
        self.assertEqual(r.view("p1").state, ParcelState.RECALLED)
        self.assertEqual(r.view("p2").state, ParcelState.QUARANTINED)
        for pid in ("p1", "p2"):
            self.assertTrue(
                any("同一包装身份" in x for x in r.view(pid).reasons),
                pid,
            )
        self.assertTrue(r.pull_tasks["p1"].open)

    def test_voiding_label_of_released_parcel_recalls_it(self):
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.sealed("p1", 5)
        b.printed("rq1", "boot1", 1, "milk_tart", 7)
        b.scan("p1", "boot1", 1, 9)
        b.handoff("p1", "case-A", 10)
        b.void("boot1", 1, 30)
        r = replay(b)
        self.assertEqual(r.view("p1").state, ParcelState.RECALLED)
        self.assertEqual(r.pull_tasks["p1"].points, ["case-A"])

    def test_unknown_scan_label_quarantines(self):
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.sealed("p1", 5)
        b.scan("p1", "ghost-boot", 99, 9)
        r = replay(b)
        self.assertEqual(r.view("p1").state, ParcelState.QUARANTINED)
        self.assertTrue(any("没有对应出纸记录" in x
                            for x in r.view("p1").reasons))

    def test_new_recipe_label_cannot_release_with_old_allergen_present(self):
        # 清线未完成，前批奶仍可能在现场；即使扫到无奶新版标签也不能放行。
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.clearance("c1", "chute", 5, 15, source="wash-1")
        b.clearance("c2", "weighhead", 5, 15, source="scale-1")
        b.load("lot-plain", "plain_roll", 10)
        b.sealed("p1", 12)
        b.printed("rq1", "boot1", 1, "plain_roll", 13)
        b.scan("p1", "boot1", 1, 14)
        r = replay(b)
        view = r.view("p1")
        self.assertEqual(view.state, ParcelState.QUARANTINED)
        # 清线未完成 + 无奶新标签盖不住含奶旧批，两类理由都要给出。
        self.assertTrue(any("清线在封口时刻仍未完成" in x
                            for x in view.reasons))
        self.assertTrue(any("过敏原不覆盖" in x for x in view.reasons))

    def test_label_with_extra_allergen_is_still_covering(self):
        # 标签过敏原是现场候选的超集时视为覆盖（保守标注不影响放行）。
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.sealed("p1", 5)
        b.printed("rq1", "boot1", 1, "milk_tart", 7)
        b.scan("p1", "boot1", 1, 9)
        r = replay(b)
        self.assertEqual(r.view("p1").state, ParcelState.RELEASED)


class OfflineAndDuplicationTest(unittest.TestCase):
    def test_duplicate_frame_reception_is_idempotent(self):
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.sealed("p1", 5)
        b.printed("rq1", "boot1", 1, "milk_tart", 7)
        b.duplicate_last()  # 重发同一出纸帧
        b.scan("p1", "boot1", 1, 9)
        r = replay(b)
        labels = r.label_reconciliation()[0].labels
        self.assertEqual(len(labels), 1)
        self.assertEqual(r.view("p1").state, ParcelState.RELEASED)

    def test_late_handoff_backfilled_by_captured_time(self):
        # 封包端先交接、扫码后台补交，交接按现场时刻入账且凭证保留。
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.sealed("p1", 5)
        b.printed("rq1", "boot1", 1, "milk_tart", 7)
        b.scan("p1", "boot1", 1, 9)
        b.handoff("p1", "case-Z", captured=8)  # captured 早于上一帧接收
        r = replay(b)
        handoffs = r.explain("p1")["handoffs"]
        self.assertEqual(handoffs[0]["point"], "case-Z")
        self.assertEqual(handoffs[0]["captured"], 8)
        self.assertEqual(r.view("p1").handoff_points, ("case-Z",))

    def test_handoff_before_scan_keeps_identity_quarantine(self):
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.sealed("p1", 5)
        b.handoff("p1", "case-Z", 6)
        r = replay(b)
        view = r.view("p1")
        self.assertEqual(view.state, ParcelState.UNIDENTIFIED)
        self.assertEqual(view.handoff_points, ("case-Z",))

    def test_second_handoff_after_recall_extends_pull_points(self):
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.clearance("c1", "chute", 5, 9, source="wash-1")
        b.clearance("c2", "weighhead", 5, 9, source="scale-1")
        b.load("lot-plain", "plain_roll", 10)
        b.sealed("p1", 12)
        b.printed("rq1", "boot1", 1, "plain_roll", 13)
        b.scan("p1", "boot1", 1, 14)
        b.handoff("p1", "case-1", 15)
        b.correct("c1", "chute", "incomplete", 40)
        # 撤销后本地又补交到第二个柜位：待办要跟到新柜位。
        b.handoff("p1", "case-2", captured=30)
        r = replay(b)
        self.assertEqual(r.view("p1").state, ParcelState.RECALLED)
        self.assertEqual(r.pull_tasks["p1"].points, ["case-1", "case-2"])
        self.assertEqual(len(r.explain("p1")["handoffs"]), 2)


if __name__ == "__main__":
    unittest.main()
