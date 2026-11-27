"""帧解码、字段别名与幂等去重测试。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from release.events import decode_frames, decode_frame
from tests.fixtures import PROFILE, FrameBuilder


class DecodeTest(unittest.TestCase):
    def test_chinese_field_names_aliased_and_ints_coerced(self):
        frame = {
            "arrival": 1, "received": 0, "captured": 19,
            "source": "wash-1", "type": "clearance",
            "args": ["wash-14", "chute", "14", "19"],
        }
        event = decode_frame(frame, PROFILE["wire_fields"])
        self.assertEqual(event.get("cert_id"), "wash-14")
        self.assertEqual(event.get("area"), "chute")
        self.assertEqual(event.get("start_sec"), 14)
        self.assertEqual(event.get("end_sec"), 19)
        self.assertIsInstance(event.get("start_sec"), int)

    def test_correct_uses_valid_scope_alias(self):
        frame = {
            "arrival": 1, "received": 36, "captured": 36,
            "source": "wash-1", "type": "correct",
            "args": ["wash-14", "chute", "incomplete"],
        }
        event = decode_frame(frame, PROFILE["wire_fields"])
        self.assertEqual(event.get("valid_scope"), "chute")
        self.assertEqual(event.get("current_state"), "incomplete")

    def test_payload_width_mismatch_raises(self):
        frame = {
            "arrival": 1, "received": 0, "captured": 0,
            "source": "print-1", "type": "printed",
            "args": ["rq1", "boot-a"],
        }
        with self.assertRaises(ValueError):
            decode_frame(frame, PROFILE["wire_fields"])

    def test_identical_receptions_deduplicated_but_distinct_labels_kept(self):
        b = FrameBuilder()
        b.printed("rq1", "boot1", 1, "milk_tart", 7)
        b.duplicate_last()
        b.printed("rq1", "boot1", 2, "milk_tart", 8)
        events = decode_frames(iter(b.build()), PROFILE["wire_fields"])
        self.assertEqual(len(events), 2)
        self.assertEqual(
            [e.get("physical_no") for e in events], [1, 2]
        )

    def test_unknown_type_raises(self):
        frame = {
            "arrival": 1, "received": 0, "captured": 0,
            "source": "x", "type": "nope", "args": [],
        }
        with self.assertRaises(ValueError):
            decode_frame(frame, PROFILE["wire_fields"])


if __name__ == "__main__":
    unittest.main()
