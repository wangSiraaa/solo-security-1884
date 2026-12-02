from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional

from . import controller
from .archive import (
    Archive,
    ArchiveError,
    ArchiveRejected,
    FORMAT_SCHEMAS,
    format_info,
)
from .errors import CtlError, PowerCut
from .packages import verify_package
from .report import (
    format_all_markdown,
    format_machine_report,
    format_overview,
    format_shift_records,
    shift_rows,
)
from .store import Store


def _load_json_file(path: str | Path) -> Dict[str, Any]:
    p = Path(path)
    try:
        value = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CtlError(f"输入文件不存在: {p}") from exc
    except json.JSONDecodeError as exc:
        raise CtlError(f"输入 JSON 无效 {p}: {exc}") from exc
    if not isinstance(value, dict):
        raise CtlError(f"输入文件顶层必须是 JSON 对象: {p}")
    return value


def _store(args: argparse.Namespace) -> Store:
    return Store(args.state_dir)


def _load_state(store: Store) -> Dict[str, Any]:
    try:
        return store.load()
    except FileNotFoundError as exc:
        raise CtlError(str(exc)) from exc


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def cmd_init(args: argparse.Namespace) -> int:
    store = _store(args)
    controller.initialize_state(
        store,
        force=args.force,
        deadline_shift=args.deadline_shift,
        package_dir=args.package,
    )
    print(format_overview(store.load()))
    print(f"\n持久状态: {store.state_path}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    pkg = verify_package(args.package)
    print(f"✅ 批准包核对通过: {pkg.order_id} 第{pkg.generation}代")
    print(f"   文件数={len(pkg.file_digests)} 组件数={len(pkg.components)}")
    print(f"   整套摘要={pkg.set_digest}")
    if args.json:
        _print_json(
            {
                "order_id": pkg.order_id,
                "generation": pkg.generation,
                "set_digest": pkg.set_digest,
                "file_digests": pkg.file_digests,
                "components": pkg.components,
            }
        )
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    order = _load_json_file(args.order)
    try:
        record = controller.install_order(
            store,
            state,
            order,
            base_dir=Path.cwd(),
            power_loss_after=args.power_loss_after,
        )
    except PowerCut as cut:
        print(f"⚡ 模拟掉电发生在持久化阶段 `{cut.phase}` 之后；进度已落盘。")
        print(f"   重新上电后运行: python -m museum_update --state-dir {store.root} resume")
        return cut.exit_code
    print(f"✅ 安装单 {record['id']} 已完成写槽和切换，当前阶段={record['phase']}")
    print(format_overview(store.load()))
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    orders = controller.resume_pending(store, state, args.machine)
    if not orders:
        print("没有未完成的持久安装单。")
    else:
        for order in orders:
            print(f"🔁 已接续 {order['id']} / {order['machine']}: {order['status']} ({order['phase']})")
    print(format_overview(store.load()))
    return 0


def cmd_boot(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    request = _load_json_file(args.input) if args.input else {}
    machine_id = args.machine or request.get("machine")
    if not machine_id:
        raise CtlError("boot 需要机器号，或在 --input JSON 中提供 machine")
    result = args.result or request.get("result", "pass")
    if result not in ("pass", "fail"):
        raise CtlError("开机输入 result 只能是 pass 或 fail")
    note = args.note or request.get("note", "")
    slot = args.slot or request.get("slot")
    receipt_path = args.receipt or request.get("receipt")
    receipt_data = _load_json_file(receipt_path) if receipt_path else None
    outcome = controller.boot_machine(
        store,
        state,
        machine_id,
        result,
        note=note,
        receipt_data=receipt_data,
        slot=slot,
    )
    fresh = store.load()
    if args.json:
        _print_json(outcome)
    elif outcome.get("blocked"):
        print(f"⛔ 开机被阻止: {outcome['reason']}")
    elif outcome.get("rolled_back"):
        print("↩️ 试启失败后已按持久回退条件恢复到旧槽，恢复自检通过。")
    elif outcome.get("disabled"):
        print(f"🛑 试启失败且不能原地恢复: {outcome.get('reason')}")
    else:
        print("✅ 开机自检回执已记录。")
    if not args.json:
        print(format_machine_report(fresh, machine_id))
    return 0 if not outcome.get("blocked") else 3


def cmd_commit(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    decision = controller.burn_bridge(
        store,
        state,
        args.machine,
        by=args.by,
        reason=args.reason,
        required_good_receipts=args.required_receipts,
        accept_early_risk=args.accept_early_risk,
    )
    if args.json:
        _print_json(decision)
    else:
        print(f"🔥 {args.machine} 已作出不可逆承诺，最低代次={decision['new_min_boot_generation']}。")
        print(format_machine_report(store.load(), args.machine))
    return 0


def cmd_advance(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    shift = controller.advance_shift(store, state, args.by)
    print(f"🕘 已前进到第 {shift} 班。")
    print(format_overview(store.load()))
    return 0


def cmd_reconcile(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    results = controller.reconcile_deadline(store, state, by=args.by)
    if args.json:
        _print_json(results)
    else:
        for r in results:
            print(f"- {r['machine']}: {r['action']}")
        print(format_overview(store.load()))
    return 0


def cmd_operate(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    record = controller.field_operation(
        store, state, args.machine, args.operation, operator=args.by
    )
    if args.json:
        _print_json(record)
    else:
        print(f"🛠️ 已登记 {args.machine} 现场操作（{record['contract']}）: {args.operation}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    state = _load_state(_store(args))
    if args.json:
        _print_json(state["clock"])
    else:
        print(format_overview(state))
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    state = _load_state(_store(args))
    if args.json:
        _print_json(state["machines"][args.machine])
    else:
        print(format_machine_report(state, args.machine))
    return 0


def cmd_shifts(args: argparse.Namespace) -> int:
    state = _load_state(_store(args))
    if args.json:
        _print_json(shift_rows(state, args.machine))
    else:
        print(format_shift_records(state, args.machine))
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    state = _load_state(_store(args))
    print(format_all_markdown(state))
    return 0


# ---------------------------------------------------------------------------
# Archive / corrections / sealed reports
# ---------------------------------------------------------------------------


def _archive(args: argparse.Namespace) -> Archive:
    return Archive(args.archive_dir)


def _print_archive_result(value: Any, as_json: bool, human: str) -> None:
    if as_json:
        _print_json(value)
    else:
        print(human)


def cmd_archive_format(args: argparse.Namespace) -> int:
    info = format_info(args.generation)
    _print_archive_result(info, args.json, _format_info_text(info))
    return 0


def cmd_archive_open(args: argparse.Namespace) -> int:
    arc = _archive(args)
    spec = _load_json_file(args.spec)
    # JSON tuples become lists; coerce the submission window for the API.
    window = spec.get("submission_window")
    if window is not None:
        window = tuple(window)
    case = arc.open_case(
        case_id=spec["case_id"],
        actual_generation=int(spec["actual_generation"]),
        shift=int(spec.get("shift", 0)),
        mode=spec.get("mode", "cutoff"),
        adjudication_expiry_shift=spec.get("adjudication_expiry_shift"),
        client_access=spec.get("client_access", "full"),
        submission_target=spec.get("submission_target"),
        submission_window=window,
        submission_cutoff_shift=spec.get("submission_cutoff_shift"),
        records=spec.get("records", {}),
        red_item_text=spec.get("red_item_text", ""),
        material_digest=spec.get("material_digest"),
    )
    if args.json:
        _print_json(case)
    else:
        print(
            f"🗂️ 开卷 {case['case_id']}：实启代次 {case['opened_generation']} → "
            f"格式 {case['format']}，方法 {case['mode']}，红件 {len(case['red_item_text'])} 字。"
        )
    return 0


def _format_info_text(info: Dict[str, Any]) -> str:
    lines = [
        f"实际在役代次 {info['generation']} → 签单格式 {info['format']}（{info['label']}）",
        "项目允许情况:",
    ]
    for f in info["fields"]:
        if f["usable"]:
            state = "允许更正"
        elif f["action"] == "annotation" and f["recognized"]:
            state = "只准具名旁注"
        elif f["recognized"]:
            state = "允许更正"
        else:
            state = "本代次不认可（只能待核）"
        lines.append(f"  - {f['field']}: {state}")
    return "\n".join(lines)


def cmd_archive_sign(args: argparse.Namespace) -> int:
    arc = _archive(args)
    core = _load_json_file(args.correction)
    core.pop("signature", None)
    signature = arc.sign_for_case(args.case, core, signer_id=core.get("signer") or "")
    core["signature"] = signature
    if args.out:
        Path(args.out).write_text(
            json.dumps(core, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"已签出 {args.out}")
    else:
        _print_json(core)
    return 0


def cmd_archive_ingest(args: argparse.Namespace) -> int:
    arc = _archive(args)
    signed = _load_json_file(args.correction)
    try:
        result = arc.ingest_correction(
            args.case, signed, shift=args.shift, actual_generation=args.generation
        )
    except ArchiveRejected as exc:
        print(f"⛔ 拒件: {exc}")
        return 2
    if result["disposition"] == "duplicate":
        print(f"↺ 重复送达，已作重复凭联处理: {result['correction_id']}")
    else:
        print(
            f"✅ 收妥更正 {result['correction_id']}；收件临界拍 {result['snapshot_digest'][:24]}…"
        )
    if args.json:
        _print_json(result)
    return 0


def cmd_archive_evaluate(args: argparse.Namespace) -> int:
    arc = _archive(args)
    result = arc.evaluate(
        args.case,
        actual_generation=args.generation,
        cutoff_shift=args.cutoff_shift,
        client_access=args.client_access,
    )
    if args.json:
        _print_json(result)
        return 0
    print(_format_evaluation_text(result))
    return 0


def _format_evaluation_text(result: Dict[str, Any]) -> str:
    lines = [
        f"实际在役代次 {result['generation']}（格式 {result['format']}），截止第 {result['cutoff_shift']} 班",
        f"结论: {result['verdict_label']}  可否签已更: {'是' if result['can_sign_amended'] else '否'}",
        f"红件: class={result['red_item']['classification']} "
        f"{'（仅摘要，不发实文）' if result['red_item']['summary_only'] else ''}",
        "正文:",
    ]
    lines.extend(f"  + {i['correction_id']} {i['field']}={i['value']} ({i['signer']})" for i in result["body"])
    if not result["body"]:
        lines.append("  （无）")
    lines.append("附卷/旁注:")
    lines.extend(
        f"  · {i['correction_id']} {i['field']} [{i['kind']}] {i['reason']} ({i.get('note_by')})"
        for i in result["appendix"]
    )
    if not result["appendix"]:
        lines.append("  （无）")
    lines.append("待核:")
    lines.extend(f"  ? {i['correction_id']} {i['field']}: {i['reason']}" for i in result["pending"])
    if not result["pending"]:
        lines.append("  （无）")
    return "\n".join(lines)


def cmd_archive_build(args: argparse.Namespace) -> int:
    arc = _archive(args)
    report = arc.build_report(
        args.case,
        actual_generation=args.generation,
        shift=args.shift,
        cutoff_shift=args.cutoff_shift,
        client_access=args.client_access,
        consent_appendix_send=args.send_appendix,
    )
    if args.json:
        _print_json(report)
    else:
        print(
            f"📄 报告 {report['report_id']} status={report['status']} "
            f"结论={report['verdict']['verdict_label']} "
            f"正文={len(report['body'])} 附卷={len(report['appendix'])} 待核={len(report['pending'])}"
        )
        if report.get("read_only"):
            print(f"   {report.get('note')}")
    return 0


def cmd_archive_dispatch(args: argparse.Namespace) -> int:
    arc = _archive(args)
    try:
        report = arc.dispatch(
            args.case,
            args.report_id,
            shift=args.shift,
            recipient=args.recipient,
            actual_generation=args.generation,
            consent_appendix_send=args.send_appendix,
        )
    except ArchiveRejected as exc:
        print(f"⛔ 拒件: {exc}")
        return 2
    print(
        f"📮 已派送 {report['report_id']} 给 {args.recipient}（第 {args.shift} 班，"
        f"代次 {args.generation}），此后为不可追回历史。"
    )
    if args.json:
        _print_json(report)
    return 0


def cmd_archive_evidence(args: argparse.Namespace) -> int:
    arc = _archive(args)
    result = arc.query_evidence(args.case, args.correction_id)
    _print_json(result)
    return 0


def cmd_archive_oversight(args: argparse.Namespace) -> int:
    arc = _archive(args)
    result = arc.oversight_report(args.case, shift=args.shift)
    if args.json:
        _print_json(result)
    else:
        print(_format_oversight_text(result))
    return 0


def _format_oversight_text(r: Dict[str, Any]) -> str:
    lines = [
        f"[只读] 案卷 {r['case_id']}  当前第 {r['shift']} 班",
        f"裁决过期时点: 第 {r['adjudication_expiry_shift']} 班"
        f"{'（已过期）' if r['expired'] else ''}",
        f"提交对象: {r['submission_target'] or '-'}  时窗: {r['submission_window'] or '-'}",
        f"公报同一物料: {'是' if r['gazette_has_same_material'] else '否'} "
        f"({str(r['material_digest'])[:24]}…)",
        f"留档可核对: {'是' if r['archive_verified'] else '否'}"
        + (f"；问题={r['archive_problems']}" if r["archive_problems"] else ""),
        "报告:",
    ]
    for rep in r["reports"]:
        lines.append(f"  - {rep['report_id']} status={rep['status']} 结论={rep['verdict']}")
    lines.append("派送历史（不可追回）:")
    if not r["dispatch_history"]:
        lines.append("  （无）")
    for h in r["dispatch_history"]:
        lines.append(f"  - {h['report_id']} → {h['recipient']} @第 {h['shift']} 班")
    return "\n".join(lines)


def cmd_archive_history(args: argparse.Namespace) -> int:
    arc = _archive(args)
    events = arc.replay_history(args.case)
    _print_json(events)
    return 0


def cmd_archive_gazette(args: argparse.Namespace) -> int:
    arc = _archive(args)
    arc.register_gazette(args.digest, source=args.source)
    print(f"已登记公报物料摘要 {args.digest[:24]}…")
    return 0


def cmd_archive_reject_retro(args: argparse.Namespace) -> int:
    arc = _archive(args)
    try:
        arc.reject_retroactive_authorization(args.case, args.report_id, new_shift=args.new_shift)
    except ArchiveRejected as exc:
        print(f"⛔ 拒件: {exc}")
        return 2
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="museum_update",
        description="虚构馆内终端双槽更新、试启回执、防回滚代次和掉电恢复控制器",
    )
    parser.add_argument("--state-dir", default=None, help="持久状态目录（默认 MUSEUM_STATE_DIR 或 ./state）")
    parser.add_argument(
        "--archive-dir",
        default=None,
        help="教学档案更正/报告状态目录（默认 ./archive-state 或 MUSEUM_ARCHIVE_DIR）",
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--state-dir",
        default=argparse.SUPPRESS,
        help="持久状态目录；也可放在子命令后",
    )
    common.add_argument(
        "--archive-dir",
        default=argparse.SUPPRESS,
        help="档案更正/报告状态目录；也可放在子命令后",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    original_add_parser = sub.add_parser

    def add_parser(*args: Any, **kwargs: Any) -> argparse.ArgumentParser:
        kwargs.setdefault("parents", []).append(common)
        return original_add_parser(*args, **kwargs)

    sub.add_parser = add_parser  # type: ignore[method-assign]

    p = sub.add_parser("init", help="初始化三台模拟机的同一起点")
    p.add_argument("--force", action="store_true")
    p.add_argument("--deadline-shift", type=int, default=3)
    p.add_argument("--package", default=None)
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("verify", help="只核对发布包")
    p.add_argument("package")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("install", help="按可修改的 JSON 安装单核对、写槽并切换试启")
    p.add_argument("order")
    p.add_argument("--power-loss-after", choices=["verified", "written", "switched"])
    p.set_defaults(func=cmd_install)

    p = sub.add_parser("resume", help="掉电后从持久安装单继续")
    p.add_argument("machine", nargs="?")
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("boot", help="模拟开机自检并提交 pass/fail 回执")
    p.add_argument("machine", nargs="?")
    p.add_argument("--input", help="可修改的开机请求 JSON；命令行参数优先")
    p.add_argument("--result", choices=["pass", "fail"], default=None)
    p.add_argument("--slot", choices=["a", "b"], help="显式指定模拟开机槽；默认优先试启槽，否则现役槽")
    p.add_argument("--note", default="")
    p.add_argument("--receipt", help="可选：提交外部回执 JSON，而不是由模拟设备生成")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_boot)

    p = sub.add_parser("commit", aliases=["burn-bridge"], help="提高最低代次，不可逆地烧掉回旧版的桥")
    p.add_argument("machine")
    p.add_argument("--by", default="maintainer")
    p.add_argument("--reason", required=True)
    p.add_argument("--required-receipts", type=int, default=2)
    p.add_argument(
        "--accept-early-risk",
        action="store_true",
        help="只有一次连续合格回执时，维护员显式承担第二次自检可能失败的风险",
    )
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_commit)

    p = sub.add_parser("advance-shift", help="前进逻辑班次")
    p.add_argument("--by", type=int, default=1)
    p.set_defaults(func=cmd_advance)

    p = sub.add_parser("reconcile", help="班点到达后强制处理旧代次和滞留试装")
    p.add_argument("--by", default="deadline-policy")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_reconcile)

    p = sub.add_parser("operate", help="登记一次现场操作")
    p.add_argument("machine")
    p.add_argument("--operation", required=True)
    p.add_argument("--by", default="field-staff")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_operate)

    p = sub.add_parser("status", help="显示三机总览")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("show", aliases=["explain", "records"], help="按机器号解释最终启动了什么")
    p.add_argument("machine")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("shifts", help="查询班次时间线，可按机器号过滤")
    p.add_argument("machine", nargs="?")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_shifts)

    p = sub.add_parser("report", help="输出全部 Markdown 记录")
    p.set_defaults(func=cmd_report)

    # -- archive / corrections / sealed reports ------------------------
    p = sub.add_parser("archive-format", help="按实际在役代次列出允许更正/只准旁注的项目")
    p.add_argument("generation", type=int)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_archive_format)

    p = sub.add_parser("archive-open", help="按实际在役代次开卷（选 cutoff 或 draft 方法）")
    p.add_argument("spec", help="开卷 JSON：case_id/actual_generation/records/...")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_archive_open)

    p = sub.add_parser("archive-sign", help="用更正人自己的密钥签出一份更正")
    p.add_argument("case")
    p.add_argument("correction", help="更正 JSON（含 signer 与各核心字段）")
    p.add_argument("--out", help="写出已签 JSON；缺省打印到 stdout")
    p.set_defaults(func=cmd_archive_sign)

    p = sub.add_parser("archive-ingest", help="核验收妥一份更正；抄错/超时/重复止于明确拒件")
    p.add_argument("case")
    p.add_argument("correction")
    p.add_argument("--shift", type=int, required=True, help="收件时点（当前班点）")
    p.add_argument("--generation", type=int, default=None, help="收件时实际在役代次")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_archive_ingest)

    p = sub.add_parser("archive-evaluate", help="只读：某实际代次下哪些更正可进正文/附卷/待核")
    p.add_argument("case")
    p.add_argument("--generation", type=int, required=True)
    p.add_argument("--cutoff-shift", type=int, default=None)
    p.add_argument("--client-access", choices=["full", "summary_only_no_red"], default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_archive_evaluate)

    p = sub.add_parser("archive-build", help="生成/刷新报告（按所选用法）")
    p.add_argument("case")
    p.add_argument("--generation", type=int, required=True, help="当前实际在役代次")
    p.add_argument("--shift", type=int, required=True)
    p.add_argument("--cutoff-shift", type=int, default=None)
    p.add_argument("--client-access", choices=["full", "summary_only_no_red"], default=None)
    p.add_argument("--send-appendix", action="store_true", help="经同意把附卷随报告发出")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_archive_build)

    p = sub.add_parser("archive-dispatch", help="派送报告（不可追回；待核/超时/对象不符拒件）")
    p.add_argument("case")
    p.add_argument("report_id")
    p.add_argument("--shift", type=int, required=True)
    p.add_argument("--recipient", required=True)
    p.add_argument("--generation", type=int, required=True, help="交接时实际在役代次")
    p.add_argument("--send-appendix", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_archive_dispatch)

    p = sub.add_parser("archive-evidence", help="按旧卷查询某更正依据哪个时点的凭件获准")
    p.add_argument("case")
    p.add_argument("correction_id", nargs="?")
    p.set_defaults(func=cmd_archive_evidence)

    p = sub.add_parser("archive-oversight", help="监督席只读视图：过期/时窗/公报/留档")
    p.add_argument("case")
    p.add_argument("--shift", type=int, required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_archive_oversight)

    p = sub.add_parser("archive-history", help="案卷事件历史重放")
    p.add_argument("case")
    p.set_defaults(func=cmd_archive_history)

    p = sub.add_parser("archive-gazette", help="登记公报物料摘要")
    p.add_argument("digest")
    p.add_argument("--source", default="")
    p.set_defaults(func=cmd_archive_gazette)

    p = sub.add_parser("archive-reject-retro", help="显式拒绝仅改日期倒补授权")
    p.add_argument("case")
    p.add_argument("report_id")
    p.add_argument("--new-shift", type=int, required=True)
    p.set_defaults(func=cmd_archive_reject_retro)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.state_dir is None:
        args.state_dir = None  # Store resolves env/default
    try:
        return int(args.func(args) or 0)
    except CtlError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
