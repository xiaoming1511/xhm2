#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一管理服务状态工具 (Nacos/Nginx/Redis)."""

from __future__ import annotations

import argparse
import json
import os as _os
import sys as _sys
from typing import Any, Dict, cast

_sys.path.insert(
    0,
    _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))),
)

import common.utils as utils
from common.audit import log_audit
from common.output import create_formatter

safe_main = utils.safe_main
safe_print = utils.safe_print


def _get_playbook_path() -> str:
    """惰性读取统一服务管理 playbook 路径（兼容脚本模式，评审 P2-14）。"""
    from modules.deploy.config import SERVICE_PLAYBOOK

    return cast(str, SERVICE_PLAYBOOK)


def get_inventory_data() -> dict[str, Any]:
    """Fetch inventory data from ``ansible-inventory --list``."""
    try:
        # 显式 -i + 固定可执行名：多版本 ansible 共存时避免版本漂移与 cwd 差异
        from common.ansible_ops import get_ansible_bin, get_ansible_env, get_inventory_file

        success, stdout, _ = utils.run_command(
            [get_ansible_bin("inventory"), "-i", get_inventory_file(), "--list"],
            timeout=30,
            env=get_ansible_env(),
        )
        if success:
            return cast(Dict[str, Any], json.loads(stdout))
    except (ImportError, OSError, ValueError) as exc:
        safe_print("[!] 获取 Ansible 资产清单失败: {}".format(exc))
    return {}


def parse_target_input(target_input: str, inventory_data: dict[str, Any]) -> str:
    """Normalize target input into aliases that Ansible can resolve."""
    target = target_input.strip()
    if not target:
        return ""

    hostvars = inventory_data.get("_meta", {}).get("hostvars", {})
    ip_to_alias = {
        vars_.get("ansible_host"): alias
        for alias, vars_ in hostvars.items()
        if vars_.get("ansible_host")
    }
    if target.lower() in ("a", "b"):
        return target.lower()
    if target in hostvars:
        return target

    try:
        return ",".join(ip_to_alias.get(ip, ip) for ip in utils.parse_ips(target))
    except (TypeError, ValueError, OSError, ImportError, utils.XhmError):
        return target


def _execute_ansible(
    service: str,
    action: str,
    target: str | None = None,
    cluster: str | None = None,
    batch_mode: bool = False,
) -> tuple[bool, str]:
    """Run the service management playbook."""
    from common.ansible_ops import get_ansible_bin, get_ansible_env, get_inventory_file

    # 整体 JSON 传参：k=v 形式会被 Ansible 的 parse_kv 再分词
    extra_vars = {"service": service, "action": action}
    if cluster:
        extra_vars["cluster"] = cluster
    elif target:
        extra_vars["target"] = target

    cmd = [
        get_ansible_bin("playbook"),
        _get_playbook_path(),
        "-i",
        get_inventory_file(),
        "-e",
        json.dumps(extra_vars, ensure_ascii=False),
    ]

    if not batch_mode:
        safe_print("\n执行命令: {}".format(" ".join(cmd)))
        if input("\n回车执行，输入 n 取消: ").strip().lower() == "n":
            return False, "用户取消"

    # 评审 M7：超时统一读 framework.yaml defaults.playbook_timeout（默认 600）。
    # 原硬编码 300 小于 playbook 内部重试预算（启动 20×3s、redis 端口 3×130s），
    # 大批量场景会在 ansible 未完成时被杀，服务停在半启动/半停止状态。
    from common.framework_config import get as get_config

    playbook_timeout = int(get_config("defaults", "playbook_timeout", 600))
    success, stdout, stderr = utils.run_command(
        cmd, timeout=playbook_timeout, env=get_ansible_env()
    )
    log_audit(
        "service.{}".format(action),
        target or cluster or "all",
        "{} {}".format(service, action),
        success,
        detail=(stdout or stderr or "")[:200],
    )
    return success, stdout if success else (stderr or stdout)


def _get_user_choice() -> str | None:
    """Prompt for the desired management action."""
    safe_print("\n" + "=" * 45)
    safe_print("         统一服务管理工具")
    safe_print("=" * 45)
    safe_print("1. 启动 (start) | 2. 停止 (stop) | 3. 状态 (status) | 4. 退出")
    # OCR 批次二十七：无效选项（如误输 5）原先返回 None，调用方把 None
    # 当作「退出」而终止整个交互会话。循环重试，只有显式选 4 才退出。
    actions = {"1": "start", "2": "stop", "3": "status"}
    while True:
        choice = input("请选择 (1-4): ").strip()
        if choice == "4":
            return None
        if choice in actions:
            return actions[choice]
        safe_print("[!] 无效选项，请输入 1-4")


def _get_service_input() -> str:
    """Prompt for the target service name."""
    safe_print("\n支持的服务类型:")
    safe_print("  nacos - Nacos 服务")
    safe_print("  nginx - Nginx 服务")
    safe_print("  redis - Redis 服务")
    return input("\n请输入服务类型: ").strip()


def _get_target_input() -> str:
    """Prompt for the target host, group or cluster."""
    safe_print("\n支持格式:")
    safe_print("  集群: a 或 b (管理对应集群下所有服务)")
    safe_print("  别名: nacosa1, nginxa1, redisa1 等")
    safe_print("  IP: 10.108.232.170 或 170")
    safe_print("  留空: 管理全部服务")
    return input("\n请输入目标 (留空即全部): ").strip()


def _build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(description="统一服务管理工具")
    parser.add_argument("--batch", action="store_true", help="批处理模式")
    parser.add_argument(
        "--service",
        choices=["nacos", "nginx", "redis"],
        help="服务类型",
    )
    parser.add_argument(
        "--action",
        choices=["start", "stop", "status"],
        help="执行动作",
    )
    parser.add_argument("--target", help="目标机器")
    parser.add_argument("--cluster", help="集群标识 (a/b)")
    parser.add_argument("--json", action="store_true", dest="json_mode", help="JSON 格式输出")
    parser.add_argument("--yes", action="store_true", help="批量模式 stop 的显式二次确认")
    return parser


def _validate_batch_request(
    target: str | None, cluster: str | None, action: str | None, yes: bool
) -> str | None:
    """校验批量管理请求，返回错误描述（None 表示通过）。

    评审 P0-3：批量模式禁止「无目标作用于全清单」；stop 为高危动作，
    必须显式 ``--yes`` 确认（无论交互/批量，执行前都有人工确认点）。

    Args:
        target: --target 参数
        cluster: --cluster 参数
        action: --action 参数（start/stop/status）
        yes: 是否显式 --yes

    Returns:
        None 表示通过；否则返回错误描述
    """
    if not (target or cluster):
        return "批量模式必须指定 --target 或 --cluster，禁止无目标对全清单操作"
    if action == "stop" and not yes:
        return "批量 stop 属高危操作，请追加 --yes 显式确认"
    return None


def _abort_unresolved_target(args: argparse.Namespace, formatter: Any) -> None:
    """target 解析为空时中止批量操作：记录错误并按 formatter 退出码退出。

    评审：target 解析为空时（无法解析的别名/IP）原实现把 None 传下去，
    不带 target extra-var——动作会作用于整个清单，而批处理报告仍打印
    解析出的 target，运维以为操作是主机级的。空解析一律中止。
    """
    message = "目标 [{}] 解析结果为空，已中止（不允许把显式指定的目标悄悄放大到整个清单）".format(
        args.target
    )
    formatter.add_error(message)
    if not getattr(formatter, "json_mode", False):
        _sys.stderr.write("[-] {}\n".format(message))
    exit_code = formatter.output_result()
    if exit_code:
        _sys.exit(exit_code)


def _report_batch_outcome(
    args: argparse.Namespace,
    formatter: Any,
    target: str | None,
    ok: bool,
    output: str,
) -> None:
    """输出批量管理结果：失败走 error 通道，成功走 success。"""
    # OCR 批次二十七：失败分支不再调用 formatter.success()——原实现无论
    # ok 都先走 success()（文本模式打 "[+] 执行结果" 的成功标记），且
    # data 载荷只在 JSON 模式可见，文本模式没有任何诊断。失败改走
    # error 通道并在文本模式显式输出 ansible 输出。
    payload = {
        "service": args.service,
        "action": args.action,
        "target": target or args.cluster or "all",
        "success": ok,
        "output": output[:500] if output else "",
    }
    if not ok:
        message = "{} {} 执行失败".format(args.service, args.action)
        formatter.add_error(message)
        if not getattr(formatter, "json_mode", False):
            _sys.stderr.write("[-] {}\n".format(message))
            if output:
                _sys.stderr.write("{}\n".format(output[:500]))
        else:
            formatter.set_data(payload)
    else:
        formatter.success("执行结果", data=payload)


def _run_batch_mode(
    args: argparse.Namespace, formatter: Any, inventory_data: dict[str, Any]
) -> None:
    """Run one batch management request and print formatted output."""
    target = None
    if args.target:
        target = parse_target_input(args.target, inventory_data)
        if not target:
            _abort_unresolved_target(args, formatter)
            return
    formatter.info(
        "批量 {} {}: target={} cluster={}".format(
            args.service, args.action, target or "-", args.cluster or "-"
        )
    )
    ok, output = _execute_ansible(
        args.service,
        args.action,
        target,
        args.cluster,
        batch_mode=True,
    )
    _report_batch_outcome(args, formatter, target, ok, output)
    # 启停失败必须非零退出：原实现无论 ok 都走 success()，退出码恒为 0，
    # 批量脚本 `xhm manage-service ... && 下一步` 会在服务没起来的情况下继续。
    exit_code = formatter.output_result()
    if exit_code:
        _sys.exit(exit_code)


def _run_interactive_mode(inventory_data: dict[str, Any]) -> None:
    """Run the interactive service management loop."""
    while True:
        try:
            action = _get_user_choice()
            if action is None:
                break
            if not action:
                continue

            service = _get_service_input()
            if not service:
                continue

            target = _get_target_input()
            normalized_target = parse_target_input(target, inventory_data) if target else None
            # OCR 批次二十七：交互模式下 _execute_ansible 不打 ansible 的
            # stdout/stderr，结果被丢弃后运维什么都看不到、启停失败完全静默。
            # 显式呈现输出并标记失败。
            ok, output = _execute_ansible(service, action, normalized_target)
            if output:
                safe_print(output)
            if not ok:
                safe_print("[!] {} {} 执行失败".format(service, action))

            if input("\n回车继续，输入 q 退出: ").strip().lower() == "q":
                break
        except KeyboardInterrupt:
            break
        # 交互循环边界：单次操作失败只提示，不能让菜单整体退出。
        except Exception as exc:
            safe_print("\n执行时异常: {}".format(exc))


@safe_main
def main() -> None:
    """CLI entry point."""
    args = _build_parser().parse_args()
    formatter = create_formatter(json_mode=args.json_mode, command="service")
    inventory_data = get_inventory_data()

    if args.batch:
        # 评审：--batch 缺 --service/--action 时原实现落入交互模式 input()
        # 死等——自动化/CI 传错参数会永久挂起而非快速失败。
        if not (args.service and args.action):
            raise utils.XhmError("批量模式必须同时指定 --service 与 --action")
        error = _validate_batch_request(args.target, args.cluster, args.action, args.yes)
        if error:
            raise utils.XhmError(error)
        _run_batch_mode(args, formatter, inventory_data)
        return
    _run_interactive_mode(inventory_data)


if __name__ == "__main__":
    main()


# ============================================================
# cli.py 唯一路由自注册（评审 #2）：import 时注册；
# 脚本模式（python3 xxx.py）运行时由 __main__ guard 跳过
# ============================================================
if __name__ != "__main__":
    from common.entrypoint import register_module_entry

    register_module_entry("service")
