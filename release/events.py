"""现场帧解码层。

frames.jsonl 中的每一帧按 site.json 的 ``wire_fields`` 给出字段顺序，值一律是
原值（数字在 wire 上也是字符串）。本模块把帧解码成带业务字段名的事件，并：

1. 保留接收序号 ``arrival``、现场时刻 ``captured``、边缘接收时刻 ``received``
   与来源 ``source``，决策只依据现场时刻，接收顺序仅用于重放与去重；
2. 对设备补送（received 晚于 captured）不做特殊处理——事件本身携带原现场时刻；
3. 对完全相同的重复接收做幂等去重（同设备、同类型、同载荷只认第一次接收）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterator

# 各消息类型载荷中的整数字段（其余按字符串处理）。
_INT_FIELDS = {
    "clearance": {"start_sec", "end_sec"},
    "printed": {"physical_no"},
    "scan": {"physical_no"},
    "void": {"physical_no"},
}

# wire_fields 里的中文字段名 -> 代码统一使用的英文键名。
_FIELD_ALIASES = {
    "投料号": "lot_id",
    "配方": "recipe",
    "凭证号": "cert_id",
    "区域": "area",
    "有效范围": "valid_scope",
    "当前状态": "current_state",
    "起秒": "start_sec",
    "止秒": "end_sec",
    "实体包号": "parcel_id",
    "请求号": "request_id",
    "启动号": "boot_id",
    "物理出纸号": "physical_no",
    "销售点": "sales_point",
}


@dataclass(frozen=True)
class Event:
    """一帧现场消息解码后的业务事件。"""

    arrival: int
    received: int
    captured: int
    source: str
    type: str
    fields: dict[str, Any] = field(default_factory=dict)

    def get(self, name: str) -> Any:
        return self.fields[name]


def _decode_payload(frame_type: str, raw_args: list[str],
                     field_order: list[str]) -> dict[str, Any]:
    int_fields = _INT_FIELDS.get(frame_type, set())
    decoded: dict[str, Any] = {}
    for raw_name, value in zip(field_order, raw_args):
        name = _FIELD_ALIASES.get(raw_name, raw_name)
        decoded[name] = int(value) if name in int_fields else value
    return decoded


def decode_frame(frame: dict[str, Any], wire_fields: dict[str, str]) -> Event:
    """按配置中的字段顺序把单帧解码为 :class:`Event`。"""
    frame_type = frame["type"]
    if frame_type not in wire_fields:
        raise ValueError(f"未知消息类型: {frame_type}")
    order = wire_fields[frame_type].split()
    args = frame.get("args", [])
    if len(args) != len(order):
        raise ValueError(
            f"{frame_type} 载荷字段数不符: 期望 {len(order)}，实际 {len(args)}"
        )
    return Event(
        arrival=frame["arrival"],
        received=frame["received"],
        captured=frame["captured"],
        source=frame["source"],
        type=frame_type,
        fields=_decode_payload(frame_type, args, order),
    )


def decode_frames(frames: Iterator[dict[str, Any]],
                  wire_fields: dict[str, str]) -> list[Event]:
    """解码全部帧，并对设备重发做幂等去重。

    去重键为 (来源, 类型, 载荷原值, 现场时刻)。加入现场时刻是因为封口、
    投料等实体事件即使载荷相同，不同时刻也是两次独立事件（例如同一包号
    被重复封口属于协议违规，必须保留下来交由引擎报错）；而真正的设备
    重发携带完全相同的现场时刻，仍会被正确去重。
    注意：同一打印请求因重连补交的两张物理标签物理出纸号不同，不会被去重；
    那属于业务上的“余签”，由打印对账逻辑处理。
    """
    seen: set[tuple[Any, ...]] = set()
    events: list[Event] = []
    for frame in frames:
        key = (frame["source"], frame["type"], tuple(frame["args"]),
               frame["captured"])
        if key in seen:
            continue
        seen.add(key)
        events.append(decode_frame(frame, wire_fields))
    return events
