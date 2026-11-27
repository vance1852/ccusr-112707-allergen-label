"""批次放行引擎：按现场时刻重放事件，逐包给出处置结论。

设计要点（对应门店规则）：

* 决策只使用事件的现场时刻 ``captured``；``arrival`` 只决定重放顺序，因此
  离线补交的消息与在线消息按同一时间轴解释。
* 一包的配料/过敏原，取其“封口时刻仍可能在现场”的全部料批：最新投料只有
  在该切换涉及的每个区域都有结束时刻不晚于封口时刻的有效清线凭证时才生效，
  否则前序料批全部保留为候选，过敏原取并集。
* 清线凭证可被 ``correct`` 更正；更正按凭证覆盖的区域与区间追溯，重估所有
* 封口跨切换点的包裹，与更正消息本身的登记时刻无关。
* 打印侧区分“受理（可能未出纸）”与物理标签；同一请求补交产生的多张标签按
  (启动号, 物理出纸号) 分别对账，未作废的余签会一直挂账。
* 已放行包裹被新证据推翻时生成按包和交接柜位定位的下架待办；证据恢复后
  待办关闭，历史交接凭证始终保留。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

from .events import Event
from .model import (
    CLEARED_STATE,
    ClearanceCert,
    HandoffRecord,
    Lot,
    Parcel,
    ParcelState,
    PhysicalLabel,
    PrintRequest,
)

# ---- 结论原因码（稳定标识，展示层再转中文） ----
NO_SCAN = "no_scan"
NO_LOT = "no_lot"
NO_SEAL = "no_seal_record"
LABEL_UNKNOWN = "label_unknown"
LABEL_VOIDED = "label_voided"
LABEL_CONFLICT = "label_conflict"
CLEARANCE_PENDING = "clearance_pending"
CLEARANCE_INVALID = "clearance_invalid"
CLEARANCE_MISSING = "clearance_missing"
ALLERGEN_MISMATCH = "allergen_mismatch"
RESTORED = "restored_after_evidence"

REASON_TEXT = {
    NO_SCAN: "尚未扫码关联标签，身份未明，先隔离",
    NO_LOT: "封口时刻没有任何投料记录，无法认定配料",
    NO_SEAL: "缺少封口记录，无法定位封包区间",
    LABEL_UNKNOWN: "扫到的标签没有对应出纸记录",
    LABEL_VOIDED: "标签已被作废",
    LABEL_CONFLICT: "同一包装身份已被另一个实物包使用，禁止两包共用身份过站",
    CLEARANCE_PENDING: "区域 {area} 清线在封口时刻仍未完成（凭证 {cert}）",
    CLEARANCE_INVALID: "区域 {area} 清线凭证 {cert} 被更正为 {state}，前批过敏原无法排除",
    CLEARANCE_MISSING: "区域 {area} 缺少清线完成证据",
    ALLERGEN_MISMATCH: "标签配方 {label_recipe} 的过敏原不覆盖现场候选 {candidates}",
    RESTORED: "证据补齐后恢复流转",
}


def reason_text(code: str, **params: object) -> str:
    template = REASON_TEXT.get(code, code)
    return template.format(**params)


@dataclass(frozen=True)
class ParcelView:
    """某个接收序号下，一个包裹的只读结论快照。"""

    parcel_id: str
    state: ParcelState
    reasons: tuple[str, ...]
    candidate_lots: tuple[str, ...]
    candidate_recipes: tuple[str, ...]
    label: tuple[str, int] | None
    handoff_points: tuple[str, ...]
    relied_certs: dict[str, str]


@dataclass(frozen=True)
class Snapshot:
    """处理完一个接收序号后的全线快照。"""

    arrival: int
    frame_captured: int
    frame_type: str
    parcels: dict[str, ParcelView]


@dataclass
class PullTask:
    """已放行包裹被推翻后的下架待办，按包与交接柜位定位。"""

    parcel_id: str
    reason_codes: list[str]
    points: list[str]
    opened_arrival: int
    opened_captured: int
    closed_arrival: int | None = None
    closed_captured: int | None = None
    log: list[str] = field(default_factory=list)

    @property
    def open(self) -> bool:
        return self.closed_arrival is None


@dataclass(frozen=True)
class LabelReport:
    """单张物理标签的对账结论。"""

    request_id: str
    boot_id: str
    physical_no: int
    recipe: str
    voided: bool
    parcel_id: str | None
    classification: str   # usable / held_with_parcel / voided / surplus_outstanding / outstanding
    detail: str


@dataclass(frozen=True)
class RequestReport:
    request_id: str
    acknowledged: bool
    labels: tuple[LabelReport, ...]


class LineReplay:
    """对一条包装线的单日事件做事件溯源重放。"""

    def __init__(self, profile: dict, events: list[Event],
                 required_areas: set[str] | None = None):
        self.profile = profile
        self.events = events
        self.recipes: dict[str, dict] = profile["recipes"]
        self.stations: dict[str, str] = profile["stations"]

        self.lots: list[Lot] = []
        self.certs: dict[str, ClearanceCert] = {}
        self.cert_history: list[ClearanceCert] = []
        self.requests: dict[str, PrintRequest] = {}
        self.parcels: dict[str, Parcel] = {}
        self._label_index: dict[tuple[str, int], PhysicalLabel] = {}
        # 物理标签身份 -> 扫用过该标签的实体包（按扫码顺序，保留争抢历史）。
        self._scan_claims: dict[tuple[str, int], list[str]] = {}
        self.pull_tasks: dict[str, PullTask] = {}
        self.snapshots: list[Snapshot] = []

        if required_areas is None:
            # 切换所需清线区域：优先取配置中的显式映射（称量/清洁工位各自
            # 的产品接触区域），再并入资料里凭证实际出现过的区域。
            # 不能只从“已出现的凭证”推导——某个区域完全没交凭证时会漏检。
            required_areas = {
                area
                for area in (
                    profile.get("clearance_areas", {}) or {}
                ).values()
            }
            for ev in events:
                if ev.type in ("clearance", "correct"):
                    required_areas.add(
                        ev.fields.get("area", ev.fields.get("valid_scope"))
                    )
        self.required_areas: set[str] = required_areas

    # ------------------------------------------------------------------ #
    # 重放入口
    # ------------------------------------------------------------------ #
    def run(self) -> None:
        for ev in self.events:
            self._apply(ev)
            self._reevaluate_all(ev)
            self.snapshots.append(self._snapshot(ev))

    # ------------------------------------------------------------------ #
    # 事件入账
    # ------------------------------------------------------------------ #
    def _apply(self, ev: Event) -> None:
        handler = getattr(self, f"_apply_{ev.type}", None)
        if handler is None:
            raise ValueError(f"没有 {ev.type} 的处理逻辑")
        handler(ev)

    def _apply_load(self, ev: Event) -> None:
        self.lots.append(Lot(
            lot_id=ev.get("lot_id"),
            recipe=ev.get("recipe"),
            captured=ev.captured,
            arrival=ev.arrival,
        ))

    def _apply_clearance(self, ev: Event) -> None:
        cert = ClearanceCert(
            cert_id=ev.get("cert_id"),
            station=ev.source,
            area=ev.get("area"),
            start_sec=ev.get("start_sec"),
            end_sec=ev.get("end_sec"),
            captured=ev.captured,
            arrival=ev.arrival,
        )
        if cert.cert_id in self.certs:
            raise ValueError(f"清线凭证号重复: {cert.cert_id}")
        self.certs[cert.cert_id] = cert
        self.cert_history.append(cert)

    def _apply_correct(self, ev: Event) -> None:
        cert_id = ev.get("cert_id")
        original = self.certs.get(cert_id)
        if original is None:
            raise ValueError(f"更正引用了不存在的清线凭证: {cert_id}")
        # 更正保留原凭证的区域与作业区间，只替换当前状态；追溯按区间生效。
        corrected = replace(
            original,
            state=ev.get("current_state"),
            captured=ev.captured,
            arrival=ev.arrival,
        )
        if ev.get("valid_scope") != original.area:
            raise ValueError(
                f"更正 {cert_id} 的有效范围 {ev.get('valid_scope')} "
                f"与原凭证区域 {original.area} 不一致"
            )
        self.certs[cert_id] = corrected
        self.cert_history.append(corrected)

    def _apply_sealed(self, ev: Event) -> None:
        parcel_id = ev.get("parcel_id")
        if parcel_id in self.parcels:
            raise ValueError(f"实体包号重复封口: {parcel_id}")
        self.parcels[parcel_id] = Parcel(
            parcel_id=parcel_id,
            sealed_captured=ev.captured,
            sealed_arrival=ev.arrival,
        )

    def _apply_print_ack(self, ev: Event) -> None:
        request = self._request(ev.get("request_id"))
        # 受理只登记启动号，不产生任何物理标签。
        request.acked_boots[ev.get("boot_id")] = ev.arrival

    def _apply_printed(self, ev: Event) -> None:
        request = self._request(ev.get("request_id"))
        label = PhysicalLabel(
            request_id=request.request_id,
            boot_id=ev.get("boot_id"),
            physical_no=ev.get("physical_no"),
            recipe=ev.get("recipe"),
            captured=ev.captured,
            arrival=ev.arrival,
        )
        if label.identity in self._label_index:
            existing = self._label_index[label.identity]
            if existing.request_id != request.request_id:
                raise ValueError(
                    f"物理标签 {label.identity} 被两个打印请求占用"
                )
            return  # 同一出纸记录重复接收，幂等忽略
        self._label_index[label.identity] = label
        request.labels.append(label)

    def _apply_scan(self, ev: Event) -> None:
        parcel_id = ev.get("parcel_id")
        parcel = self.parcels.get(parcel_id)
        if parcel is None:
            # 封口消息离线未到时先建档，评估时按缺少封包区间隔离。
            parcel = Parcel(
                parcel_id=parcel_id,
                sealed_captured=None,
                sealed_arrival=ev.arrival,
            )
            self.parcels[parcel_id] = parcel
        label = self._label_index.get((ev.get("boot_id"), ev.get("physical_no")))
        if label is None:
            # 扫到无出纸记录的标签：登记一个不可用的悬空标签占位，
            # 让对账与隔离结论都能追溯到这次扫码。
            label = PhysicalLabel(
                request_id="<unknown>",
                boot_id=ev.get("boot_id"),
                physical_no=ev.get("physical_no"),
                recipe="<unknown>",
                captured=ev.captured,
                arrival=ev.arrival,
            )
            self._label_index[label.identity] = label

        claims = self._scan_claims.setdefault(label.identity, [])
        if parcel_id not in claims:
            claims.append(parcel_id)
        # 物理标签的归属只认第一次实物扫用；后来的争抢不改写归属，
        # 由 _label_problems 对涉及的两个包同时给出冲突结论。
        owner = claims[0]
        if label.parcel_id is None:
            attached = replace(
                label,
                parcel_id=owner,
                scan_captured=ev.captured,
                scan_arrival=ev.arrival,
            )
            self._label_index[attached.identity] = attached
            request = self.requests.get(attached.request_id)
            if request is not None:
                request.labels = [
                    attached if lab.identity == attached.identity else lab
                    for lab in request.labels
                ]
            label = attached
        parcel.scan = label

    def _apply_handoff(self, ev: Event) -> None:
        parcel_id = ev.get("parcel_id")
        parcel = self.parcels.get(parcel_id)
        if parcel is None:
            parcel = Parcel(
                parcel_id=parcel_id,
                sealed_captured=None,
                sealed_arrival=ev.arrival,
            )
            self.parcels[parcel_id] = parcel
        parcel.handoffs.append(HandoffRecord(
            parcel_id=parcel_id,
            point=ev.get("sales_point"),
            captured=ev.captured,
            arrival=ev.arrival,
        ))

    def _apply_void(self, ev: Event) -> None:
        identity = (ev.get("boot_id"), ev.get("physical_no"))
        label = self._label_index.get(identity)
        if label is None:
            raise ValueError(f"作废引用了不存在的物理标签: {identity}")
        if not label.voided:
            new_label = replace(label, voided=True)
            self._label_index[identity] = new_label
            request = self.requests.get(label.request_id)
            if request is not None:
                request.labels = [
                    new_label if lab.identity == identity else lab
                    for lab in request.labels
                ]
            for parcel in self.parcels.values():
                if parcel.scan is not None and parcel.scan.identity == identity:
                    parcel.scan = new_label

    def _request(self, request_id: str) -> PrintRequest:
        request = self.requests.get(request_id)
        if request is None:
            request = PrintRequest(request_id=request_id)
            self.requests[request_id] = request
        return request

    # ------------------------------------------------------------------ #
    # 评估
    # ------------------------------------------------------------------ #
    def _reevaluate_all(self, ev: Event) -> None:
        for parcel in self.parcels.values():
            self._evaluate(parcel, ev)

    def _candidate_lots(self, parcel: Parcel) -> tuple[list[Lot], list[str], dict[str, str]]:
        """返回（候选料批，原因码，依赖/失效的清线凭证）。"""
        reasons: list[str] = []
        relied: dict[str, str] = {}
        if parcel.sealed_captured is None:
            return list(self.lots), [reason_text(NO_SEAL)], relied

        at_sec = parcel.sealed_captured
        available = [lot for lot in self.lots if lot.captured <= at_sec]
        if not available:
            return [], [reason_text(NO_LOT)], relied

        latest = available[-1]
        # 清线证据只服务于“新批切换”。判据：本包封口时刻是否处于某次投料
        # 之后的切换观察范围内——即存在覆盖该时刻的清线作业区间，或本批
        # 资料的清线区域里已经出现任何凭证（说明现场正在执行/已执行清线）。
        # - 切换之前就封口的旧批包裹（此时还没有任何清线凭证）：按当时在产
        #   最新批直接认定，后续新批上料、清线更正都不把它扩进待查范围；
        # - 跨切换点的包裹：必须有切换涉及各区域、结束时刻不晚于封口时刻的
        #   有效清线凭证，才能确认新批，否则前序各批仍可能留在现场。
        switch_underway = any(
            cert.start_sec <= at_sec
            for cert in self.certs.values()
        )
        if not switch_underway or not self.required_areas:
            return [latest], reasons, relied

        blocked = False
        for area in sorted(self.required_areas):
            area_certs = [
                cert for cert in self.certs.values() if cert.area == area
            ]
            covering = [
                cert for cert in area_certs
                if cert.valid and cert.covers(area, at_sec)
            ]
            if covering:
                # 同一区域多张凭证时取结束时刻最晚的一张作为依赖。
                chosen = max(covering, key=lambda c: c.end_sec)
                relied[area] = chosen.cert_id
                continue
            blocked = True
            in_progress = [
                cert for cert in area_certs
                if cert.start_sec <= at_sec
            ]
            if not in_progress:
                # 切换所需区域尚无凭证：不能确认新批，旧批仍可能在现场，
                # 但这本身不是旧批包裹的隔离理由（交由过敏原核对兜底）。
                reasons.append(reason_text(CLEARANCE_MISSING, area=area, cert="-"))
                continue
            latest_cert = max(in_progress, key=lambda c: c.arrival)
            relied[area] = latest_cert.cert_id
            if latest_cert.valid:
                reasons.append(reason_text(
                    CLEARANCE_PENDING, area=area, cert=latest_cert.cert_id))
            else:
                reasons.append(reason_text(
                    CLEARANCE_INVALID, area=area,
                    cert=latest_cert.cert_id, state=latest_cert.state))

        if blocked:
            # 新投料未获确认，前序各批在封口时刻仍可能留在现场。
            return available, reasons, relied
        return [latest], reasons, relied

    def _label_problems(self, parcel: Parcel) -> tuple[list[str], PhysicalLabel | None]:
        scan = parcel.scan
        if scan is None:
            return [reason_text(NO_SCAN)], None
        problems: list[str] = []
        if scan.request_id == "<unknown>":
            problems.append(reason_text(LABEL_UNKNOWN))
            return problems, scan
        if scan.voided:
            problems.append(reason_text(LABEL_VOIDED))
        # 同一物理标签被多个实物扫用：第一次归属不变，涉及的每个包都阻断。
        claims = self._scan_claims.get(scan.identity, [])
        if len(claims) > 1:
            problems.append(reason_text(LABEL_CONFLICT))
        # 同一打印请求（包装身份）下，另一个实物包已扫用过有效标签：
        # 两个实物不得共用同一包装身份过站。单纯的未作废余签只在打印
        # 对账里挂账，不阻断当前贴用包。
        request = self.requests.get(scan.request_id)
        if request is not None:
            owners = {
                lab.parcel_id
                for lab in request.labels
                if not lab.voided and lab.parcel_id is not None
            }
            owners.discard(None)
            if owners - {parcel.parcel_id}:
                problems.append(reason_text(LABEL_CONFLICT))
        return problems, scan

    def _evaluate(self, parcel: Parcel, ev: Event) -> None:
        candidate_lots, lot_reasons, relied = self._candidate_lots(parcel)
        label_problems, scan = self._label_problems(parcel)
        reasons = lot_reasons + label_problems

        if scan is not None and candidate_lots:
            # 只要存在候选料批就核对过敏原覆盖；清线阻断时候选并含旧批，
            # 扫到不含奶的新版标签必须额外指出过敏原不匹配，不能只靠清线理由。
            candidate_allergens = set()
            for lot in candidate_lots:
                candidate_allergens.update(
                    self.recipes[lot.recipe]["allergens"]
                )
            label_allergens = set(
                self.recipes.get(scan.recipe, {}).get("allergens", [])
            )
            if not candidate_allergens.issubset(label_allergens):
                reasons.append(reason_text(
                    ALLERGEN_MISMATCH,
                    label_recipe=scan.recipe,
                    candidates=", ".join(lot.lot_id for lot in candidate_lots),
                ))

        releasable = bool(scan) and not reasons and bool(candidate_lots)
        ever_released = parcel.state in (ParcelState.RELEASED, ParcelState.RECALLED)

        if releasable:
            new_state = ParcelState.RELEASED
        elif ever_released and reasons:
            # 已放出去的包被新证据推翻（清线更正、标签作废等当前仍成立的
            # 阻断理由）：撤销并跟到实际接手柜位。没有阻断理由时不得撤销，
            # 例如新批上料不能把早已封口的旧批扩进待查范围。
            new_state = ParcelState.RECALLED
        elif scan is None:
            # 未扫码关联：身份未明，隔离等待实体核对，不与暂存待查混淆。
            new_state = ParcelState.UNIDENTIFIED
        else:
            new_state = ParcelState.QUARANTINED

        if new_state == ParcelState.RECALLED:
            self._open_or_update_pull(parcel, reasons, ev)
        if (new_state == ParcelState.RELEASED
                and parcel.state == ParcelState.RECALLED):
            reasons = reasons + [reason_text(RESTORED)]
            self._close_pull(parcel, ev)

        parcel.candidate_lots = [lot.lot_id for lot in candidate_lots]
        parcel.relied_certs = relied
        parcel.record(ev.arrival, ev.captured, new_state, reasons)

    def _open_or_update_pull(self, parcel: Parcel, reasons: list[str],
                             ev: Event) -> None:
        points = [h.point for h in parcel.handoffs]
        task = self.pull_tasks.get(parcel.parcel_id)
        if task is None:
            task = PullTask(
                parcel_id=parcel.parcel_id,
                reason_codes=list(reasons),
                points=points,
                opened_arrival=ev.arrival,
                opened_captured=ev.captured,
            )
            self.pull_tasks[parcel.parcel_id] = task
            task.log.append(
                f"arrival {ev.arrival}: 生成下架待办，柜位 {points or '（未交接，站内隔离）'}"
            )
            return
        task.reason_codes = list(reasons)
        for point in points:
            if point not in task.points:
                task.points.append(point)
                task.log.append(
                    f"arrival {ev.arrival}: 新增交接柜位 {point}"
                )

    def _close_pull(self, parcel: Parcel, ev: Event) -> None:
        task = self.pull_tasks.get(parcel.parcel_id)
        if task is not None and task.open:
            task.closed_arrival = ev.arrival
            task.closed_captured = ev.captured
            task.log.append(
                f"arrival {ev.arrival}: 证据恢复，下架待办关闭，包裹恢复流转"
            )

    # ------------------------------------------------------------------ #
    # 读出模型
    # ------------------------------------------------------------------ #
    def _snapshot(self, ev: Event) -> Snapshot:
        views = {
            pid: self.view(pid) for pid in sorted(self.parcels)
        }
        return Snapshot(
            arrival=ev.arrival,
            frame_captured=ev.captured,
            frame_type=ev.type,
            parcels=views,
        )

    def view(self, parcel_id: str) -> ParcelView:
        parcel = self.parcels[parcel_id]
        candidate_recipes = tuple(dict.fromkeys(
            lot.recipe for lot in self.lots
            if lot.lot_id in parcel.candidate_lots
        ))
        return ParcelView(
            parcel_id=parcel_id,
            state=parcel.state,
            reasons=tuple(parcel.reasons),
            candidate_lots=tuple(parcel.candidate_lots),
            candidate_recipes=candidate_recipes,
            label=parcel.scan.identity if parcel.scan else None,
            handoff_points=tuple(h.point for h in parcel.handoffs),
            relied_certs=dict(parcel.relied_certs),
        )

    def label_reconciliation(self) -> list[RequestReport]:
        """对每个打印请求给出物理标签对账结论。"""
        reports: list[RequestReport] = []
        for request_id in sorted(self.requests):
            request = self.requests[request_id]
            attached = [
                lab for lab in request.labels
                if not lab.voided and lab.parcel_id is not None
            ]
            labels: list[LabelReport] = []
            for lab in request.labels:
                if lab.voided:
                    classification, detail = "voided", "已作废余签"
                elif lab.parcel_id is None:
                    if attached:
                        classification, detail = (
                            "surplus_outstanding",
                            "同一请求已有标签贴用，此张未确认作废也无下落，需作废",
                        )
                    else:
                        classification, detail = (
                            "outstanding",
                            "已出纸但尚无扫码关联，待与实体包裹核对",
                        )
                else:
                    parcel = self.parcels.get(lab.parcel_id)
                    if parcel is not None and parcel.state == ParcelState.RELEASED:
                        classification, detail = "usable", "标签有效，包裹已放行"
                    else:
                        classification, detail = (
                            "held_with_parcel",
                            "标签本身有效，随实体包裹暂存待查",
                        )
                labels.append(LabelReport(
                    request_id=request_id,
                    boot_id=lab.boot_id,
                    physical_no=lab.physical_no,
                    recipe=lab.recipe,
                    voided=lab.voided,
                    parcel_id=lab.parcel_id,
                    classification=classification,
                    detail=detail,
                ))
            reports.append(RequestReport(
                request_id=request_id,
                acknowledged=request.acknowledged,
                labels=tuple(labels),
            ))
        return reports

    def explain(self, parcel_id: str) -> dict:
        """给出一个包裹为何可以流转/为何待查/从哪找回的完整说明。"""
        parcel = self.parcels[parcel_id]
        return {
            "parcel_id": parcel_id,
            "sealed_captured": parcel.sealed_captured,
            "current": self.view(parcel_id),
            "handoffs": [
                {"point": h.point, "captured": h.captured, "arrival": h.arrival}
                for h in parcel.handoffs
            ],
            "pull_task": self.pull_tasks.get(parcel_id),
            "timeline": [
                {
                    "arrival": arrival,
                    "frame_captured": captured,
                    "state": state.value,
                    "reasons": list(reason_tuple),
                }
                for arrival, captured, state, reason_tuple in parcel.history
            ],
        }


def build_replay(profile: dict, frames: list[dict],
                 required_areas: set[str] | None = None) -> LineReplay:
    """从原始资料帧构造并重放引擎的便捷入口。"""
    from .events import decode_frames

    events = decode_frames(iter(frames), profile["wire_fields"])
    replay = LineReplay(profile, events, required_areas=required_areas)
    replay.run()
    return replay
