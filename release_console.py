"""门店操作员命令行：在本地资料上运行批次放行引擎并给出可执行结论。

用法：
    python3 -I release_console.py parcels                 # 全线各包当前处置
    python3 -I release_console.py timeline                # 逐帧快照
    python3 -I release_console.py labels                  # 打印请求与物理标签对账
    python3 -I release_console.py pulls                   # 下架待办
    python3 -I release_console.py explain <实体包号>      # 单包追溯说明
    python3 -I release_console.py lots                    # 料批与清线凭证台账
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from device_replay import load_profile, read_frames  # noqa: E402
from release.engine import build_replay  # noqa: E402
from release.model import ParcelState  # noqa: E402

STATE_CN = {
    ParcelState.UNIDENTIFIED: "身份未明·隔离",
    ParcelState.QUARANTINED: "暂存待查",
    ParcelState.RELEASED: "放行",
    ParcelState.RECALLED: "撤销·下架找回",
}


def _load(root: Path):
    profile = load_profile(root)
    frames = list(read_frames(root))
    return build_replay(profile, frames)


def cmd_parcels(replay, _args) -> None:
    print(f"{'实体包':<10}{'处置':<14}{'候选料批':<24}{'标签(启动号:出纸号)':<20}柜位")
    for parcel_id in sorted(replay.parcels):
        view = replay.view(parcel_id)
        label = f"{view.label[0]}:{view.label[1]}" if view.label else "-"
        print(
            f"{view.parcel_id:<10}{STATE_CN[view.state]:<14}"
            f"{','.join(view.candidate_lots) or '-':<24}{label:<20}"
            f"{','.join(view.handoff_points) or '-'}"
        )
        for reason in view.reasons:
            print(f"    - {reason}")


def cmd_timeline(replay, _args) -> None:
    for snap in replay.snapshots:
        print(f"[接收 {snap.arrival:>2} / 现场秒 {snap.frame_captured:>3}] {snap.frame_type}")
        for parcel_id, view in snap.parcels.items():
            print(f"    {parcel_id:<10}{STATE_CN[view.state]:<14}"
                  f"候选 {','.join(view.candidate_lots) or '-'}")
            for reason in view.reasons:
                print(f"        · {reason}")


def cmd_labels(replay, _args) -> None:
    for report in replay.label_reconciliation():
        ack = "已受理" if report.acknowledged else "未收到受理"
        print(f"打印请求 {report.request_id}（{ack}）")
        for lab in report.labels:
            print(
                f"    {lab.boot_id}:{lab.physical_no:<3} 配方={lab.recipe:<11} "
                f"包裹={lab.parcel_id or '-':<10} {lab.classification:<20} {lab.detail}"
            )


def cmd_pulls(replay, _args) -> None:
    tasks = list(replay.pull_tasks.values())
    if not tasks:
        print("当前没有下架待办。")
        return
    for task in tasks:
        status = "进行中" if task.open else (
            f"已关闭（接收 {task.closed_arrival}）"
        )
        print(f"{task.parcel_id}  {status}  柜位: {','.join(task.points) or '站内'}")
        for reason in task.reason_codes:
            print(f"    - {reason}")
        for entry in task.log:
            print(f"    · {entry}")


def cmd_explain(replay, args) -> None:
    if args.parcel_id not in replay.parcels:
        print(f"未知实体包: {args.parcel_id}", file=sys.stderr)
        sys.exit(2)
    info = replay.explain(args.parcel_id)
    view = info["current"]
    print(f"实体包 {args.parcel_id}（封包现场秒 {info['sealed_captured']}）")
    print(f"当前处置: {STATE_CN[view.state]}")
    print(f"候选料批: {', '.join(view.candidate_lots) or '-'}")
    print(f"候选配方: {', '.join(view.candidate_recipes) or '-'}")
    print(f"依赖清线凭证: {json.dumps(view.relied_certs, ensure_ascii=False)}")
    print("交接凭证（只追加，撤销后仍可查）:")
    for handoff in info["handoffs"]:
        print(f"    -> {handoff['point']}（现场秒 {handoff['captured']}，接收 {handoff['arrival']}）")
    if info["pull_task"] is not None:
        task = info["pull_task"]
        print(f"下架待办: {'进行中' if task.open else '已关闭'}，柜位 {task.points}")
    print("结论变化时间线:")
    for item in info["timeline"]:
        print(f"    接收 {item['arrival']:>2}（现场秒 {item['frame_captured']:>3}）"
              f" -> {STATE_CN[ParcelState(item['state'])]}")
        for reason in item["reasons"]:
            print(f"        · {reason}")


def cmd_lots(replay, _args) -> None:
    print("投料台账:")
    for lot in replay.lots:
        print(f"    {lot.lot_id} 配方={lot.recipe} 现场秒={lot.captured} 接收={lot.arrival}")
    print("清线凭证（含更正后的当前状态）:")
    for cert in sorted(replay.certs.values(), key=lambda c: c.cert_id):
        print(
            f"    {cert.cert_id} {cert.station}/{cert.area} "
            f"区间=[{cert.start_sec},{cert.end_sec}] 状态={cert.state}"
        )
    print("凭证变更历史:")
    for cert in replay.cert_history:
        print(
            f"    接收 {cert.arrival:>2} {cert.cert_id} {cert.area} "
            f"区间=[{cert.start_sec},{cert.end_sec}] -> {cert.state}"
        )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="熟食包装线批次放行")
    parser.add_argument("--root", type=Path, default=ROOT,
                        help="含 data 目录的项目路径")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("parcels", help="全线各包当前处置结论")
    sub.add_parser("timeline", help="按接收顺序的逐帧快照")
    sub.add_parser("labels", help="打印请求与物理标签对账")
    sub.add_parser("pulls", help="下架待办与柜位定位")
    explain = sub.add_parser("explain", help="单个实体包的追溯说明")
    explain.add_argument("parcel_id")
    sub.add_parser("lots", help="料批、清线凭证与更正历史")

    args = parser.parse_args(argv)
    replay = _load(args.root)
    globals()[f"cmd_{args.command}"](replay, args)


if __name__ == "__main__":
    main()
