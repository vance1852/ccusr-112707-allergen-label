"""构造合成现场帧的测试辅助。

帧结构与 data/frames.jsonl 保持一致：args 按 site.json 的 wire_fields 顺序
给出，全部用字符串；时间单位为秒。
"""
from __future__ import annotations

import copy

PROFILE = {
    "line": "L-test",
    "recipes": {
        "milk_tart": {
            "ingredients": ["egg", "wheat", "milk"],
            "allergens": ["egg", "wheat", "milk"],
        },
        "plain_roll": {
            "ingredients": ["egg", "wheat"],
            "allergens": ["egg", "wheat"],
        },
    },
    "stations": {
        "lot_scale": "scale-1",
        "sanitation": "wash-1",
        "seal": "pack-1",
        "printer": "print-1",
        "scan": "scan-1",
    },
    "clearance_areas": {
        "lot_scale": "weighhead",
        "sanitation": "chute",
    },
    "print_profile": {
        "keeps_queue_on_reconnect": True,
        "sequence_scope": "printer_boot",
    },
    "wire_fields": {
        "load": "投料号 配方",
        "clearance": "凭证号 区域 起秒 止秒",
        "sealed": "实体包号",
        "print_ack": "请求号 启动号",
        "printed": "请求号 启动号 物理出纸号 配方",
        "scan": "实体包号 启动号 物理出纸号",
        "handoff": "实体包号 销售点",
        "correct": "凭证号 有效范围 当前状态",
        "void": "启动号 物理出纸号",
    },
}


class FrameBuilder:
    """按接收顺序逐帧构造，arrival/received 自动递增（可显式指定离线时刻）。"""

    def __init__(self):
        self.frames: list[dict] = []
        self._next_received = 0

    def _add(self, source: str, frame_type: str, args: list[str],
             captured: int | None = None) -> dict:
        arrival = len(self.frames) + 1
        received = self._next_received
        self._next_received += 1
        frame = {
            "arrival": arrival,
            "received": received,
            "captured": captured if captured is not None else received,
            "source": source,
            "type": frame_type,
            "args": [str(a) for a in args],
        }
        self.frames.append(frame)
        return frame

    def load(self, lot_id: str, recipe: str, captured: int | None = None):
        return self._add("scale-1", "load", [lot_id, recipe], captured)

    def clearance(self, cert_id: str, area: str, start: int, end: int,
                  source: str = "wash-1", captured: int | None = None):
        return self._add(source, "clearance",
                         [cert_id, area, start, end], captured)

    def sealed(self, parcel_id: str, captured: int | None = None):
        return self._add("pack-1", "sealed", [parcel_id], captured)

    def print_ack(self, request_id: str, boot_id: str,
                  captured: int | None = None):
        return self._add("print-1", "print_ack", [request_id, boot_id], captured)

    def printed(self, request_id: str, boot_id: str, physical_no: int,
                recipe: str, captured: int | None = None):
        return self._add("print-1", "printed",
                         [request_id, boot_id, physical_no, recipe], captured)

    def scan(self, parcel_id: str, boot_id: str, physical_no: int,
             captured: int | None = None):
        return self._add("scan-1", "scan",
                         [parcel_id, boot_id, physical_no], captured)

    def handoff(self, parcel_id: str, point: str,
                captured: int | None = None):
        return self._add("dispatch", "handoff", [parcel_id, point], captured)

    def correct(self, cert_id: str, area: str, state: str,
                captured: int | None = None):
        return self._add("wash-1", "correct", [cert_id, area, state], captured)

    def void(self, boot_id: str, physical_no: int,
             captured: int | None = None):
        return self._add("print-1", "void", [boot_id, physical_no], captured)

    def duplicate_last(self) -> dict:
        """设备重发：追加一条与最后一帧完全相同的接收。"""
        clone = copy.deepcopy(self.frames[-1])
        clone["arrival"] = len(self.frames) + 1
        clone["received"] = self._next_received
        self._next_received += 1
        self.frames.append(clone)
        return clone

    def build(self) -> list[dict]:
        return copy.deepcopy(self.frames)
