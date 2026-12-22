#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Ansible JAR 服务管理工具 (全功能恢复版)
1. 恢复：IP 格式和组名详细提示语。
2. 恢复：JAR 包名示例提示语。
3. 恢复：当前目标可用的 JAR 包星号 (*) 列表提示。
4. 保持：过滤 Include 和 Verify 相关冗余任务摘要。
"""

from __future__ import annotations

import os as _os
import sys as _sys

_sys.path.insert(
    0, _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
)
import json
import re
from typing import TYPE_CHECKING, Any

import common.utils as utils

if TYPE_CHECKING:
    import argparse

    from common.output import OutputFormatter

safe_print = utils.safe_print
safe_main = utils.safe_main

# 评审 H3：JAR 名会进入 playbook 的 bash `check_list="..."`，必须做白名单校验。
# jar 文件名语义上只需要字母/数字/下划线/点/连字符。
_JAR_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _validate_jars(jars: list[str]) -> None:
    """校验 JAR 名，非法直接抛 ValidationError（不进入 playbook）。

    Raises:
        utils.ValidationError: 含空格、引号、$()、分号等 shell 元字符
    """
    for jar in jars or []:
        if not _JAR_NAME_RE.match(str(jar)):
            raise utils.ValidationError(
                "非法 JAR 名 {!r}：只允许字母/数字/下划线/点/连字符".format(jar)
            )


def _get_playbook_path() -> str:
    """惰性读取 JAR 管理 playbook 路径（兼容脚本模式，评审 P2-14）。"""
    from modules.deploy.config import JAR_PLAYBOOK

    path: str = JAR_PLAYBOOK
    return path


def get_inventory_data() -> dict[str, Any]:
    """通过 ansible-inventory 获取资产全量 JSON 数据

    OCR 批次二十六：资产获取失败时原先统一 return {} 且 ansible-inventory
    非 0 不报错——上游拿到空 inventory 后继续执行，parse_ip_input 退化成
    原样返回输入（-l 传未解析值）、「未在变量中检测到 JAR 包定义」等把
    真实失败伪装成「资产里没配置」。现在失败直接抛 ValidationError，
    由 safe_main 统一报错中止。
    """
    try:
        # 显式 -i + 固定可执行名：多版本 ansible 共存时避免版本漂移与 cwd 差异
        from common.ansible_ops import get_ansible_bin, get_ansible_env, get_inventory_file

        cmd = [get_ansible_bin("inventory"), "-i", get_inventory_file(), "--list"]
        success, stdout, stderr = utils.run_command(cmd, timeout=30, env=get_ansible_env())
        if success:
            data: dict[str, Any] = json.loads(stdout)
            return data
        raise utils.ValidationError("ansible-inventory 执行失败: {}".format(stderr or "无输出"))
    except utils.ValidationError:
        raise
    except (utils.XhmError, OSError, ValueError, TypeError, KeyError) as e:
        raise utils.ValidationError("获取 Ansible 资产数据失败: {}".format(e)) from e


def _build_ip_alias_map(hostvars: dict[str, Any]) -> dict[str, str]:
    """从 inventory hostvars 构建 IP -> 主机别名映射。"""
    mapping: dict[str, str] = {}
    for alias, variables in hostvars.items():
        ip = variables.get("ansible_host")
        if ip:
            mapping[ip] = alias
    return mapping


def _resolve_ip_targets(ip_input: str, ip_to_alias: dict[str, str]) -> str:
    """补齐短 IP 并映射主机别名（parse_ip_input 辅助）。

    评审：解析失败时静默回退原始输入——任何无法识别的字符串都会原样传给
    ``ansible-playbook -l``，而 Ansible 对匹配不到主机的 ``-l`` 只打
    "Could not match supplied host pattern" 且退出码通常为 0，用户看到
    「执行完成」实际什么都没做。这里只捕获 ``ValueError`` 并返回空串，
    交由 ``parse_ip_input`` 上层的「解析失败已拦截」分支处理；其它异常
    （inventory 读取失败等）向上抛，如实失败。
    """
    try:
        ips = utils.parse_ips(ip_input)
    except ValueError:
        return ""
    return ",".join(ip_to_alias.get(ip, ip) for ip in ips)


def parse_ip_input(ip_input: str, inventory_data: dict[str, Any]) -> str:
    """解析用户输入并转换为主机别名或组名"""
    target = ip_input.strip()
    if not target:
        return ""

    hostvars = inventory_data.get("_meta", {}).get("hostvars", {})
    ip_to_alias = _build_ip_alias_map(hostvars)

    # 支持的目标格式
    _cluster_map = {"a": "a", "b": "b"}
    # 与 group_vars/role_*.yml 一一对应：新增角色时在此补一个简写即可
    _role_map = {
        "common": "common",
        "gateway": "gateway",
        "business": "business",
        "cart": "cart",
        "openapi": "openapi",
        "public": "public",
    }

    # 1. 集群标识（a, b）
    if target.lower() in _cluster_map:
        return "cluster_{}".format(_cluster_map[target.lower()])

    # 2. 角色组（common, gateway, business）
    if target.lower() in _role_map:
        return "role_{}".format(_role_map[target.lower()])

    # 3. 如果输入已经是已知的别名或组名，直接返回
    if target in hostvars:
        return target

    # 4. 检查是否是已知的主机组
    if target in inventory_data:
        return target

    # 5. 尝试补全 IP (如 151 -> 10.108.232.151)
    return _resolve_ip_targets(target, ip_to_alias)


def _should_skip_task(stripped: str, skip_keywords: list[str]) -> bool:
    """判断是否应该跳过该任务"""
    if "TASK [" not in stripped:
        return False
    return any(sk in stripped for sk in skip_keywords)


def _skip_to_next_task(lines: list[str], start: int) -> int:
    """跳过当前任务直到下一个 TASK"""
    i = start + 1
    while i < len(lines) and "TASK [" not in lines[i] and "PLAY RECAP" not in lines[i]:
        i += 1
    return i


def extract_task_block(output: str, action: str) -> str:
    """截取输出并过滤红框内的 Include 辅助任务"""
    if not output:
        return "未获取到输出内容。"

    lines = output.splitlines()
    result_lines = []
    in_target_task = False

    # 评审 M1：任务名以 playbook 实际中文名为准，英文名作为历史兼容兜底；
    # 原实现只认英文名，与 tasks/*.yml 的中文任务名不匹配，过滤恒不命中。
    task_keywords = {
        "status": ("显示运行状态", "Display .jar runtime status"),
        "start": ("显示启动验证结果", "Start specific JARs"),
        "stop": ("显示停止结果", "Show stop result"),
    }

    skip_keywords = [
        "执行启动任务",
        "执行停止任务",
        "执行状态查询任务",
        "Include stop tasks",
        "Include status tasks",
        "verify relevant",
        "Identify and stop running JARs",
    ]

    keyword = task_keywords.get(action, ("TASK [",))

    def _is_target_task(text: str) -> bool:
        """任务行是否命中目标任务名。"""
        return "TASK [" in text and any(k in text for k in keyword)

    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        if _is_target_task(stripped):
            in_target_task = True

        if in_target_task:
            if _should_skip_task(stripped, skip_keywords):
                i = _skip_to_next_task(lines, i)
                continue
            else:
                result_lines.append(line)

            if "PLAY RECAP" in stripped:
                break
        i += 1

    return "\n".join(result_lines) if result_lines else "执行完成。"


def _extract_available_jars(target_alias: str, inventory_data: dict[str, Any]) -> set[str]:
    """提取可用的 JAR 包列表"""
    available_jars: set[str] = set()
    hostvars = inventory_data.get("_meta", {}).get("hostvars", {})
    first_target = target_alias.split(",")[0]

    def _as_app_list(value: Any) -> list[Any]:
        """只接受真正的列表；ansible-inventory --list 可能输出未渲染的模板字符串。"""
        return value if isinstance(value, list) else []

    def _apps_of(d: dict[str, Any]) -> list[Any]:
        """取一个变量字典里的应用清单（已合并视图优先）。"""
        apps = _as_app_list(d.get("all_apps"))
        if apps:
            return apps
        # 兜底：all_apps 缺失或未渲染时，合并所有角色的 apps_role_* + apps_base + apps_extra。
        # 注意不能只读 apps_base：一台主机同属多个 role_* 组时，apps_base 会被
        # “排序最后”那个角色的值覆盖（多个 role_*.yml 定义同名变量），JAR 会少算。
        apps = _as_app_list(d.get("apps_base"))
        for key, value in d.items():
            if key.startswith("apps_role_"):
                apps = apps + _as_app_list(value)
        return apps + _as_app_list(d.get("apps_extra"))

    def extract_from_dict(d: dict[str, Any]) -> None:
        """从 inventory 字典中提取 JAR 包名到 available_jars。"""
        if not d:
            return
        for app in _apps_of(d):
            if isinstance(app, dict) and app.get("jar"):
                available_jars.add(app["jar"])

    if first_target in hostvars:
        extract_from_dict(hostvars[first_target])

    for key, value in inventory_data.items():
        if (
            key not in ["_meta", "all"]
            and isinstance(value, dict)
            and first_target in value.get("hosts", [])
        ):
            extract_from_dict(value.get("vars", {}))

    return available_jars


def _display_jars_list(available_jars: set[str]) -> None:
    """显示可用的 JAR 包列表"""
    safe_print("\n" + "-" * 50)
    if available_jars:
        safe_print("当前目标可用的 JAR 包列表:")
        for jar_name in sorted(available_jars):
            safe_print("  * {}".format(jar_name))
    else:
        safe_print("提示: 未在变量中检测到 JAR 包定义。")
    safe_print("-" * 50)


def get_jars_input(action: str, target_alias: str, inventory_data: dict[str, Any]) -> list[str]:
    """获取 JAR 包输入"""
    if action not in ["start", "stop"]:
        return []

    available_jars = _extract_available_jars(target_alias, inventory_data)
    _display_jars_list(available_jars)

    safe_print("\n请输入要操作的 JAR 包名 (空格分隔，直接回车则操作全部):")
    safe_print("示例: hsh-mini-common-service.jar hsh-mini-business-service.jar")

    jar_input = input("\n> ").strip()
    return jar_input.split() if jar_input else []


def _get_user_choice() -> str | None:
    """获取用户选择"""
    safe_print("\n" + "=" * 45)
    safe_print("         Ansible JAR 服务管理工具")
    safe_print("=" * 45)
    safe_print("1. 启动 (start) | 2. 停止 (stop) | 3. 状态 (status) | 4. 退出")
    choice = input("请选择 (1-4): ").strip()
    if choice == "4":
        # OCR 批次二十六：退出改用明确的 "quit" 哨兵，与「非法输入返回
        # None」区分开——原先 None 既代表退出又代表输错（如输入 "5"），
        # 调用方按 None 判退出会导致输错一个字符就静默退出程序。
        return "quit"
    return {"1": "start", "2": "stop", "3": "status"}.get(choice)


def _get_target_input() -> str | None:
    """获取目标输入"""
    safe_print("\n支持格式:")
    safe_print("  集群: a 或 b")
    safe_print("  角色: common, gateway, business")
    safe_print("  别名: jara1, jarb5 等")
    safe_print("  IP: 10.108.232.134 或 134")
    return input("\n请输入目标: ").strip()


def _execute_ansible(
    action: str, target_alias: str, jars: list[str], batch_mode: bool = False
) -> tuple[bool, str]:
    """执行 Ansible 命令

    Args:
        action: 操作类型 (start/stop/status)
        target_alias: 目标主机别名
        jars: JAR 包列表
        batch_mode: 是否为批处理模式（跳过用户确认）

    Returns:
        (成功与否, 输出内容) 元组
    """
    from common.ansible_ops import get_ansible_bin, get_ansible_env, get_inventory_file
    from common.framework_config import get as get_config

    # 评审 H3：入口侧白名单校验（playbook 内还有一层 assert 兜底）
    _validate_jars(jars)

    # 评审 M1：manage_jar.yml 读的是 svc_action / target，原实现传 `jar` 且只给
    # `-l`，导致 Play 1 的 target 断言必然失败（功能整体不可用）。
    # 整体 JSON 传参：k=v 形式会被 Ansible 的 parse_kv 再分词，
    # target_jars 这类含空格的 JSON 字符串会被截断。
    extra_vars: dict[str, Any] = {"svc_action": action, "target": target_alias}
    if jars:
        extra_vars["target_jars"] = jars

    cmd = [
        get_ansible_bin("playbook"),
        _get_playbook_path(),
        "-i",
        get_inventory_file(),
        "-e",
        json.dumps(extra_vars, ensure_ascii=False),
        "-l",
        target_alias,
    ]

    if not batch_mode:
        safe_print("\n执行命令: {}".format(" ".join(cmd)))
        if input("\n回车执行，输入 n 取消: ").strip().lower() == "n":
            return False, "用户取消"

    # 评审 M7：超时统一读 framework.yaml 的 defaults.playbook_timeout，
    # 不再硬编码 300（小于 playbook 内部重试预算，会中途杀死进程）。
    timeout = int(get_config("defaults", "playbook_timeout", 600))
    success, stdout, stderr = utils.run_command(cmd, timeout=timeout, env=get_ansible_env())
    output = extract_task_block(stdout, action) if success else (stderr or stdout)
    return success, output


def _run_batch_mode(
    args: argparse.Namespace, inv_data: dict[str, Any], fmt: OutputFormatter
) -> None:
    """批处理模式执行

    评审 H6：批处理会跳过交互确认，因此 `stop`（停服务）必须显式 `--yes`，
    与 manage_service.py 的 _validate_batch_request 口径保持一致。
    """
    target_alias = parse_ip_input(args.target, inv_data)
    if not target_alias:
        raise utils.ValidationError("目标解析失败，已拦截: {!r}".format(args.target))

    jars = args.jars or []
    _validate_jars(jars)

    if args.action == "stop" and not getattr(args, "yes", False):
        raise utils.ValidationError(
            "批量停止服务会中断业务，必须显式加 --yes 确认"
            "（例: xhm ansible --batch --action stop --target {} --yes）".format(args.target)
        )

    ok, output = _execute_ansible(args.action, target_alias, jars, batch_mode=True)
    # 失败必须非零退出，且失败原因必须可见：add_error 在非 JSON 模式下只写
    # 内部列表不输出文本，随后无条件 success() 会打「[+] Ansible 执行完成」
    # ——文本模式下剧本失败用户看到的是成功提示。失败改用 fmt.error（文本
    # 模式写 stderr、JSON 模式记入 errors 并映射退出码），不再输出成功消息。
    result_data = {
        "action": args.action,
        "target": target_alias,
        "jars": jars,
        "success": ok,
        "output": output[:500] if output else "",
    }
    if not ok:
        last_lines = (output or "").strip().splitlines()
        fmt.error("ansible 执行失败: {}".format(last_lines[-1] if last_lines else "无输出"))
        fmt.set_data(result_data)
    else:
        fmt.success("Ansible 执行完成", data=result_data)
    exit_code = fmt.output_result()
    if exit_code:
        _sys.exit(exit_code)


def _resolve_interactive_target(ip_input: str, inv_data: dict[str, Any]) -> str | None:
    """解析交互模式输入的目标；解析失败时打印拦截提示并返回 None。"""
    target_alias = parse_ip_input(ip_input, inv_data)
    if not target_alias:
        safe_print("\n[错误] 解析失败，已拦截。")
        return None
    safe_print("目标解析为: {}".format(target_alias))
    return target_alias


def _print_interactive_result(ok: bool, output: str) -> None:
    """打印交互模式单次执行结果（成功显示输出/兜底文案，失败显示原因）。"""
    # 评审：交互模式下 _execute_ansible 返回值被丢弃——run_command
    # capture_output=True，playbook 输出不落终端；选完 start/stop 后
    # 既看不到服务状态也看不到失败原因，失败时循环继续问下一步。
    if ok:
        safe_print(output or "[i] 执行完成（无输出）")
    else:
        safe_print("[!] 执行失败: {}".format((output or "").strip() or "无输出"))


def _run_interactive_mode(inv_data: dict[str, Any]) -> None:
    """交互模式执行"""
    # 评审 P3-11：非 TTY（cron、管道、CI、</dev/null）下 input() 抛 EOFError，
    # 而循环里的 `except Exception` 只 print 不 break —— 结果是同一秒内无限
    # 刷「运行时异常: EOFError」，直到被 timeout 杀掉，日志被打满。
    # 交互模式本来就是给人用的，没有终端就直接拒绝并给出批处理写法。
    if not _sys.stdin.isatty():
        raise utils.ValidationError(
            "交互模式需要终端（当前 stdin 不是 TTY）；"
            "非交互环境请用参数形式，例如："
            "xhm ansible --action status --target <集群|角色|别名> [--jars a.jar b.jar]"
        )

    while True:
        try:
            action = _get_user_choice()
            if action == "quit":
                break
            if action is None:
                # OCR 批次二十六：非法输入重新提示，不再静默退出
                safe_print("\n[!] 无效选择，请输入 1-4")
                continue

            safe_print("\n[当前操作]: {}".format(action.upper()))

            ip_input = _get_target_input()
            if not ip_input:
                continue

            target_alias = _resolve_interactive_target(ip_input, inv_data)
            if not target_alias:
                continue

            jars = get_jars_input(action, target_alias, inv_data)
            ok_i, output_i = _execute_ansible(action, target_alias, jars)
            _print_interactive_result(ok_i, output_i)

            if input("\n回车继续，输入 q 退出: ").strip().lower() == "q":
                break
        except (KeyboardInterrupt, EOFError):
            break
        # 交互循环边界：单次操作失败只提示，不退出菜单。
        except Exception as e:
            safe_print("\n运行时异常: {}".format(e))


@safe_main
def main() -> None:
    """main"""
    import argparse

    from common.output import create_formatter

    parser = argparse.ArgumentParser(description="Ansible JAR 服务管理工具")
    parser.add_argument("--batch", action="store_true", help="批处理模式（非交互）")
    parser.add_argument("--action", choices=["start", "stop", "status"], help="操作类型")
    parser.add_argument("--target", help="目标主机或主机组")
    parser.add_argument("--jars", nargs="*", help="JAR 包列表")
    parser.add_argument("--yes", "-y", action="store_true", help="批处理下执行 stop 必须显式确认")
    parser.add_argument(
        "--json", action="store_true", dest="json_mode", help="以 JSON 格式输出结果"
    )
    args = parser.parse_args()
    fmt = create_formatter(json_mode=args.json_mode, command="ansible")

    inv_data = get_inventory_data()

    if args.batch:
        # OCR 批次二十六：带 --batch 但缺 --action/--target 时原先会落进
        # 交互模式，非 TTY 环境（CI/cron）拿到的是误导性的「需要终端」
        # 错误。显式校验，直接给出参数缺失报错。
        if not (args.action and args.target):
            raise utils.ValidationError("--batch 模式必须同时提供 --action 和 --target")
        _run_batch_mode(args, inv_data, fmt)
    else:
        _run_interactive_mode(inv_data)


if __name__ == "__main__":
    main()


# ============================================================
# cli.py 唯一路由自注册（评审 #2）：import 时注册；
# 脚本模式（python3 xxx.py）运行时由 __main__ guard 跳过
# ============================================================
if __name__ != "__main__":
    from common.entrypoint import register_module_entry

    register_module_entry("deploy-ansible")
