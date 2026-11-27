"""端到端规则测试：在合成资料与联调资料上核对批次放行行为。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from device_replay import load_profile, read_frames
from release.engine import build_replay
from release.model import ParcelState
from tests.fixtures import FrameBuilder, PROFILE


def replay(builder: FrameBuilder, profile=None):
    return build_replay(profile or PROFILE, builder.build())


class FixtureScenarioTest(unittest.TestCase):
    """data/frames.jsonl 联调剧情的端到端断言。"""

    @classmethod
    def setUpClass(cls):
        cls.replay = build_replay(load_profile(ROOT), list(read_frames(ROOT)))

    def test_old_batch_parcel_released_and_not_expanded(self):
        # parcel-a 在切换前封口、标签配方与含奶批次一致，始终放行；
        # 新批上料、清线更正都不把它扩进待查，也不产生下架待办。
        view = self.replay.view("parcel-a")
        self.assertEqual(view.state, ParcelState.RELEASED)
        self.assertEqual(view.candidate_lots, ("lot-55",))
        self.assertNotIn("parcel-a", self.replay.pull_tasks)
        # parcel-a 在 arrival 2 才建档；之后的关键节点状态都应保持放行。
        states = {
            snap.arrival: snap.parcels["parcel-a"].state
            for snap in self.replay.snapshots
            if "parcel-a" in snap.parcels
        }
        self.assertEqual(states[5], ParcelState.RELEASED)
        self.assertEqual(states[9], ParcelState.RELEASED)   # 新批投料后
        self.assertEqual(states[16], ParcelState.RELEASED)  # 清线更正后

    def test_parcel_sealed_amid_switch_without_scan_is_unidentified(self):
        # parcel-b 现场时刻 20 封口，落在清线区间内且无扫码：身份未明隔离，
        # 同时保留清线未完成的待查理由；更正后 chute 也变为无效。
        view = self.replay.view("parcel-b")
        self.assertEqual(view.state, ParcelState.UNIDENTIFIED)
        self.assertEqual(view.candidate_lots, ("lot-55",))
        joined = " ".join(view.reasons)
        self.assertIn("wash-14", joined)
        self.assertIn("scale-15", joined)
        self.assertIn("尚未扫码", joined)

    def test_released_parcel_recalled_to_actual_counter_after_correction(self):
        view = self.replay.view("parcel-c")
        self.assertEqual(view.state, ParcelState.RECALLED)
        # 前批过敏原无法排除：候选必须并含旧批与新批。
        self.assertEqual(view.candidate_lots, ("lot-55", "lot-56"))
        # 扫到的是无奶 plain_roll 标签，盖不住含奶的 lot-55：必须同时报
        # 过敏原不匹配，而不是只给清线理由。
        self.assertTrue(
            any("过敏原不覆盖" in x for x in view.reasons),
            view.reasons,
        )
        task = self.replay.pull_tasks["parcel-c"]
        self.assertTrue(task.open)
        self.assertEqual(task.points, ["case-B"])
        # 原交接凭证仍可查。
        handoffs = self.replay.explain("parcel-c")["handoffs"]
        self.assertEqual([h["point"] for h in handoffs], ["case-B"])

    def test_correction_traces_by_cert_interval_not_registration_time(self):
        # 更正发生在 36 秒，但追溯按 wash-14 覆盖的 chute 区间：
        # parcel-c（26 秒封口，依赖该凭证）受影响；parcel-a（10 秒封口）不受影响。
        c_view = self.replay.view("parcel-c")
        self.assertEqual(c_view.relied_certs["chute"], "wash-14")
        timeline = {
            snap.arrival: snap.parcels["parcel-c"].state
            for snap in self.replay.snapshots
            if "parcel-c" in snap.parcels
        }
        self.assertEqual(timeline[15], ParcelState.RELEASED)
        self.assertEqual(timeline[16], ParcelState.RECALLED)

    def test_duplicate_physical_label_reconciled_and_voided(self):
        reports = {r.request_id: r for r in self.replay.label_reconciliation()}
        rq1 = reports["rq1"]
        self.assertTrue(rq1.acknowledged)
        by_identity = {(lab.boot_id, lab.physical_no): lab for lab in rq1.labels}
        seven = by_identity[("boot-a", 7)]
        eight = by_identity[("boot-a", 8)]
        # parcel-a 最终为放行：贴用标签可继续用；补交的余签已作废。
        self.assertEqual(seven.classification, "usable")
        self.assertEqual(seven.parcel_id, "parcel-a")
        self.assertTrue(eight.voided)
        self.assertEqual(eight.classification, "voided")

    def test_request_acknowledged_without_paper_still_tracked(self):
        # rq2 没有 print_ack 但有出纸：不影响其标签参与对账。
        reports = {r.request_id: r for r in self.replay.label_reconciliation()}
        self.assertFalse(reports["rq2"].acknowledged)
        label = reports["rq2"].labels[0]
        self.assertEqual((label.boot_id, label.physical_no), ("boot-b", 1))


class ClearanceSwitchTest(unittest.TestCase):
    def test_both_stations_evidence_required_to_confirm_new_lot(self):
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.sealed("p-old", 5)
        # 只到了清洁工位凭证，称量工位凭证缺失。
        b.clearance("c1", "chute", 6, 9, source="wash-1")
        b.load("lot-plain", "plain_roll", 10)
        b.sealed("p-new", 12)
        b.printed("rq1", "boot1", 1, "plain_roll", 13)
        b.scan("p-new", "boot1", 1, 14)
        r = replay(b)
        view = r.view("p-new")
        self.assertEqual(view.state, ParcelState.QUARANTINED)
        self.assertIn("lot-milk", view.candidate_lots)
        self.assertIn("lot-plain", view.candidate_lots)
        self.assertTrue(any("weighhead" in x for x in view.reasons))
        # 旧批包裹不受影响。
        self.assertEqual(r.view("p-old").state, ParcelState.UNIDENTIFIED)

    def test_seal_inside_clearance_window_cannot_exclude_previous_allergen(self):
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.clearance("c1", "chute", 5, 15, source="wash-1")
        b.clearance("c2", "weighhead", 5, 15, source="scale-1")
        b.load("lot-plain", "plain_roll", 6)
        b.sealed("p-mid", 10)  # 清线尚未结束
        b.printed("rq1", "boot1", 1, "plain_roll", 11)
        b.scan("p-mid", "boot1", 1, 12)
        r = replay(b)
        self.assertEqual(r.view("p-mid").state, ParcelState.QUARANTINED)
        joined = " ".join(r.view("p-mid").reasons)
        self.assertIn("清线在封口时刻仍未完成", joined)

    def test_completed_switch_releases_with_new_recipe_label(self):
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.clearance("c1", "chute", 5, 9, source="wash-1")
        b.clearance("c2", "weighhead", 5, 9, source="scale-1")
        b.load("lot-plain", "plain_roll", 10)
        b.sealed("p-new", 12)
        b.printed("rq1", "boot1", 1, "plain_roll", 13)
        b.scan("p-new", "boot1", 1, 14)
        r = replay(b)
        view = r.view("p-new")
        self.assertEqual(view.state, ParcelState.RELEASED)
        self.assertEqual(view.candidate_lots, ("lot-plain",))

    def test_late_clearance_evidence_does_not_retroactively_release(self):
        # 封口 20 秒时清线仍未完成而暂存；凭证 25 秒才结束，
        # 之后即使证据到齐也不能回溯改变 20 秒那一刻的结论。
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.clearance("c1", "chute", 15, 25, source="wash-1")
        b.clearance("c2", "weighhead", 15, 25, source="scale-1")
        b.load("lot-plain", "plain_roll", 16)
        b.sealed("p-late", 20)
        b.printed("rq1", "boot1", 1, "plain_roll", 21)
        b.scan("p-late", "boot1", 1, 22)
        r = replay(b)
        self.assertEqual(r.view("p-late").state, ParcelState.QUARANTINED)

    def test_correction_only_affects_parcels_relying_on_that_cert(self):
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.clearance("c1", "chute", 5, 9, source="wash-1")
        b.clearance("c2", "weighhead", 5, 9, source="scale-1")
        b.load("lot-plain", "plain_roll", 10)
        b.sealed("p1", 12)
        b.printed("rq1", "boot1", 1, "plain_roll", 13)
        b.scan("p1", "boot1", 1, 14)
        b.handoff("p1", "case-X", 15)
        b.sealed("p2", 16)
        b.printed("rq2", "boot1", 2, "plain_roll", 17)
        b.scan("p2", "boot1", 2, 18)
        b.handoff("p2", "case-Y", 19)
        b.correct("c2", "weighhead", "incomplete", 40)  # 称量凭证失效
        r = replay(b)
        # 两个包都依赖 c2，都被撤销，各自跟到自己的柜位。
        self.assertEqual(r.view("p1").state, ParcelState.RECALLED)
        self.assertEqual(r.view("p2").state, ParcelState.RECALLED)
        self.assertEqual(r.pull_tasks["p1"].points, ["case-X"])
        self.assertEqual(r.pull_tasks["p2"].points, ["case-Y"])

    def test_replacement_cert_restores_flow_and_closes_pull(self):
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.clearance("c1", "chute", 5, 9, source="wash-1")
        b.clearance("c2", "weighhead", 5, 9, source="scale-1")
        b.load("lot-plain", "plain_roll", 10)
        b.sealed("p1", 12)
        b.printed("rq1", "boot1", 1, "plain_roll", 13)
        b.scan("p1", "boot1", 1, 14)
        b.handoff("p1", "case-X", 15)
        b.correct("c1", "chute", "incomplete", 40)
        # 重新清洁并登记新凭证，区间结束早于封口时刻，证据恢复。
        b.clearance("c3", "chute", 6, 8, source="wash-1", captured=45)
        r = replay(b)
        view = r.view("p1")
        self.assertEqual(view.state, ParcelState.RELEASED)
        task = r.pull_tasks["p1"]
        self.assertFalse(task.open)
        self.assertIsNotNone(task.closed_arrival)
        # 历史交接凭证仍保留。
        self.assertEqual(r.explain("p1")["handoffs"][0]["point"], "case-X")
        # 时间线能说清“为何可以恢复流转”。
        timeline = r.explain("p1")["timeline"]
        states = [item["state"] for item in timeline]
        self.assertEqual(states[-1], ParcelState.RELEASED.value)
        self.assertIn(ParcelState.RECALLED.value, states)
        self.assertTrue(
            any("证据补齐后恢复流转" in reason
                for item in timeline for reason in item["reasons"])
        )


if __name__ == "__main__":
    unittest.main()
