"""异常输入与协议违规的防御性测试。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from release.engine import build_replay
from release.model import ParcelState
from tests.fixtures import FrameBuilder, PROFILE


class ProtocolViolationTest(unittest.TestCase):
    def _build(self, builder):
        return build_replay(PROFILE, builder.build())

    def test_void_unknown_label_raises(self):
        b = FrameBuilder()
        b.void("boot-x", 99)
        with self.assertRaises(ValueError):
            self._build(b)

    def test_correct_unknown_cert_raises(self):
        b = FrameBuilder()
        b.correct("ghost", "chute", "incomplete")
        with self.assertRaises(ValueError):
            self._build(b)

    def test_duplicate_seal_id_raises(self):
        # 同一实体包号的两次不同封口事件属于协议违规；完全重复的接收
        # （同载荷）由解码层幂等去重，不在此列。这里两条封口的 captured 不同，
        # 因此是两条独立事件。
        b = FrameBuilder()
        b.sealed("p1", 1)
        b.sealed("p1", 2)
        self.assertEqual(b.frames[0]["args"], b.frames[1]["args"])
        self.assertNotEqual(b.frames[0]["captured"], b.frames[1]["captured"])
        with self.assertRaises(ValueError):
            self._build(b)

    def test_duplicate_cert_id_raises(self):
        b = FrameBuilder()
        b.clearance("c1", "chute", 1, 2)
        b.clearance("c1", "chute", 3, 4)
        with self.assertRaises(ValueError):
            self._build(b)

    def test_correct_scope_mismatch_raises(self):
        b = FrameBuilder()
        b.clearance("c1", "chute", 1, 2)
        # 更正时给的有效范围与原凭证区域不一致。
        b.frames.append({
            "arrival": 2, "received": 5, "captured": 5,
            "source": "wash-1", "type": "correct",
            "args": ["c1", "weighhead", "incomplete"],
        })
        with self.assertRaises(ValueError):
            self._build(b)

    def test_no_lot_sealed_parcel_cannot_release(self):
        b = FrameBuilder()
        b.sealed("p1", 5)
        b.printed("rq1", "boot1", 1, "milk_tart", 6)
        b.scan("p1", "boot1", 1, 7)
        r = self._build(b)
        view = r.view("p1")
        self.assertEqual(view.state, ParcelState.QUARANTINED)
        self.assertTrue(any("没有任何投料记录" in x for x in view.reasons))

    def test_scan_before_seal_record_is_held_for_missing_interval(self):
        # 封口帧离线未到，先收到扫码：先按缺少封包区间隔离，不静默放行。
        b = FrameBuilder()
        b.load("lot-milk", "milk_tart", 0)
        b.printed("rq1", "boot1", 1, "milk_tart", 6)
        b.scan("p1", "boot1", 1, 7)
        r = self._build(b)
        view = r.view("p1")
        self.assertEqual(view.state, ParcelState.QUARANTINED)
        self.assertTrue(any("封包区间" in x for x in view.reasons))


if __name__ == "__main__":
    unittest.main()
