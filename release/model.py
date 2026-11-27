"""领域状态模型。

所有状态都由 ``release.engine`` 重放事件得到，本模块只保存状态与少量派生
查询，不做跨实体决策。时间一律使用资料中的现场时刻（秒）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

# 清线凭证被更正为非完成状态时，视为该区间从未有效清线。
# 资料里出现的是 "incomplete"；任何非 "complete" 的当前状态都按无效处理。
CLEARED_STATE = "complete"


class ParcelState(str, Enum):
    """实体包裹的处置状态。"""

    # 已封口但尚无扫码关联，身份/标签未明，先隔离
    UNIDENTIFIED = "unidentified"
    # 证据不足（清线未完成、标签存疑等），暂存待查
    QUARANTINED = "quarantined"
    # 配料/过敏原与标签核对一致，可继续流转
    RELEASED = "released"
    # 已放行后被新证据推翻，需要从实际接手柜位找回
    RECALLED = "recalled"


@dataclass(frozen=True)
class Lot:
    """一次明确投料。"""

    lot_id: str
    recipe: str
    captured: int          # 投料记录的现场时刻
    arrival: int           # 边缘接收序号


@dataclass(frozen=True)
class ClearanceCert:
    """清线凭证：称量或清洁工位对某一区域给出的实际完成证据。

    一条凭证覆盖 ``[start_sec, end_sec]`` 的作业区间；更正登记按凭证号引用
    原凭证，按其实际覆盖的区域和区间追溯，而不是按更正消息的到达时刻切分。
    """

    cert_id: str
    station: str
    area: str
    start_sec: int
    end_sec: int
    captured: int
    arrival: int
    state: str = CLEARED_STATE

    @property
    def valid(self) -> bool:
        return self.state == CLEARED_STATE

    def covers(self, area: str, at_sec: int) -> bool:
        """该凭证能否证明 ``area`` 在 ``at_sec`` 时刻已完成清线。

        凭证只对作业区间结束之后的时刻有效；封口时刻落在区间内说明清线
        尚未完成，不能据此排除前批料。
        """
        return self.area == area and self.valid and at_sec >= self.end_sec


@dataclass(frozen=True)
class PhysicalLabel:
    """一张实际出纸的物理标签，身份为 (启动号, 物理出纸号)。"""

    request_id: str
    boot_id: str
    physical_no: int
    recipe: str
    captured: int
    arrival: int
    voided: bool = False
    # 扫码台把该标签关联到的实体包号（未扫到为 None）
    parcel_id: str | None = None
    scan_captured: int | None = None
    scan_arrival: int | None = None

    @property
    def identity(self) -> tuple[str, int]:
        return self.boot_id, self.physical_no


@dataclass
class PrintRequest:
    """一个打印请求的完整生命周期（受理 → 出纸 → 扫码/作废）。"""

    request_id: str
    acked_boots: dict[str, int] = field(default_factory=dict)
    labels: list[PhysicalLabel] = field(default_factory=list)

    @property
    def acknowledged(self) -> bool:
        # 受理只代表请求已被打印机接收，不代表已经出纸。
        return bool(self.acked_boots)

    def label(self, boot_id: str, physical_no: int) -> PhysicalLabel | None:
        for lab in self.labels:
            if lab.boot_id == boot_id and lab.physical_no == physical_no:
                return lab
        return None


@dataclass(frozen=True)
class HandoffRecord:
    """扫描口/封包端向销售区柜位交出实体包的凭证。

    交接可在本地补交（captured 早于边缘接收），按现场时刻入账；凭证只追加、
    不删除，包裹被撤销时仍需可查，用于定位实际接手的柜位。
    """

    parcel_id: str
    point: str
    captured: int
    arrival: int


@dataclass
class Parcel:
    """一个实体包裹的聚合状态。"""

    parcel_id: str
    sealed_captured: int
    sealed_arrival: int
    scan: PhysicalLabel | None = None
    handoffs: list[HandoffRecord] = field(default_factory=list)

    # 最近一次评估结论
    state: ParcelState = ParcelState.UNIDENTIFIED
    reasons: list[str] = field(default_factory=list)
    # 做出当前结论时，仍可能在现场的料批（按投料时刻排序）
    candidate_lots: list[str] = field(default_factory=list)
    # 本包封口所依赖的清线凭证（区域 -> 凭证号），供更正追溯
    relied_certs: dict[str, str] = field(default_factory=dict)
    # 结论变化历史（arrival, captured, state, reasons），只追加
    history: list[tuple[int, int, ParcelState, tuple[str, ...]]] = field(
        default_factory=list
    )

    @property
    def latest_handoff(self) -> HandoffRecord | None:
        return self.handoffs[-1] if self.handoffs else None

    def record(self, arrival: int, captured: int, state: ParcelState,
               reasons: list[str]) -> None:
        # 只在状态或理由集合真正变化时追加历史，避免每帧重估的噪音。
        signature = (state, tuple(reasons))
        if not self.history or self.history[-1][2:] != signature:
            self.history.append((arrival, captured, state, tuple(reasons)))
        self.state = state
        self.reasons = reasons
