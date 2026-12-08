#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
menu_tools.py - 通用终端菜单引擎
支持：
  - 多级子菜单导航
  - Task 外部命令执行（python/cmd）
  - Handler 本地可调用对象执行（callable + args_provider）
  - 中文对齐渲染、参数交互收集、二次确认
"""

from __future__ import annotations

import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path
from shutil import get_terminal_size
from typing import Any, Callable, Sequence

import common.terminal_ui as tui
import common.utils as utils
from menus.menu_registry import get_param_collector, get_task_runner

safe_print = utils.safe_print

# ============================================================
# 常量与样式
# ============================================================

# OCR 批次二十八：颜色常量统一从 common.terminal_ui 导入，消除两处重复
# 定义带来的颜色漂移风险（与下方函数别名同属「复用 terminal_ui」策略）。
GREEN = tui.GREEN
YELLOW = tui.YELLOW
CYAN = tui.CYAN
RESET = tui.RESET
BOLD = tui.BOLD
COLUMN_GAP = 2

# 复用 terminal_ui 的核心函数（避免重复定义）
strip_ansi = tui.strip_ansi
display_width = tui.display_width
truncate_to_width = tui.truncate_to_width
clear_screen = tui.clear_screen
safe_input = tui.safe_input
ask_str = tui.ask_str
ask_int = tui.ask_int
confirm_yes = tui.confirm_yes


# ============================================================
# 数据模型
# ============================================================


@dataclass
class Prompt:
    ptype: str = "str"  # str / int / choice / line
    label: str = "请输入参数"
    required: bool = False
    default: str | None = None
    example: str | None = None
    choices: list[str] = field(default_factory=list)


@dataclass
class Task:
    ttype: str = "python"  # python / cmd
    script: str | None = None  # when python
    cmd: list[str] | None = None  # when cmd
    fixed_args: list[str] = field(default_factory=list)
    prompts: list[Prompt] = field(default_factory=list)
    confirm: str | None = None
    check: bool = True
    cwd: str | None = None


@dataclass
class MenuItem:
    key: str
    title: str
    hint: str = ""
    task: Task | None = None
    submenu: list["MenuItem"] | None = None
    handler: Callable[..., None] | None = None
    args_provider: Callable[[], tuple[Any, ...] | None] | None = None


# ============================================================
# 配置解析
# ============================================================


def parse_prompt(d: dict[str, Any]) -> Prompt:
    """parse prompt"""
    return Prompt(
        ptype=str(d.get("type", "str")),
        label=str(d.get("label", "请输入参数")),
        required=bool(d.get("required", False)),
        default=d.get("default"),
        example=d.get("example"),
        choices=list(d.get("choices", [])) if d.get("choices") else [],
    )


def parse_task(d: dict[str, Any]) -> Task:
    """parse task"""
    return Task(
        ttype=str(d.get("type", "python")),
        script=d.get("script"),
        cmd=list(d.get("cmd", [])) if d.get("cmd") else None,
        fixed_args=list(d.get("fixed_args", [])) if d.get("fixed_args") else [],
        prompts=[parse_prompt(x) for x in d.get("prompts", [])],
        confirm=d.get("confirm"),
        check=bool(d.get("check", True)),
        cwd=d.get("cwd"),
    )


def build_menu(defs: Sequence[dict[str, Any]]) -> list[MenuItem]:
    """从字典列表构建菜单结构（支持多级嵌套）。"""
    items: list[MenuItem] = []
    for d in defs:
        key = str(d.get("key", ""))
        title = str(d.get("title", ""))
        hint = str(d.get("hint", f"输入 {key}"))

        submenu_def = d.get("submenu")
        submenu = build_menu(submenu_def) if submenu_def else None

        task_def = d.get("task")
        task = parse_task(task_def) if task_def else None

        # OCR 批次二十六：build_menu 原先只透传 key/title/hint/task/submenu，
        # 字典定义里的 handler / args_provider 会被静默丢弃，此类条目一律
        # 变成「未配置 task 或 handler」。文档承诺的 Handler 模式由此才真正
        # 可从配置触达。
        handler = d.get("handler")
        args_provider = d.get("args_provider")

        items.append(
            MenuItem(
                key=key,
                title=title,
                hint=hint,
                task=task,
                submenu=submenu,
                handler=handler,
                args_provider=args_provider,
            )
        )
    return items


# ============================================================
# 命令执行（Task 模式）
# ============================================================


def cmd_to_str(cmd: Sequence[str]) -> str:
    """cmd to str"""
    return " ".join(shlex.quote(str(x)) for x in cmd)


def run_command(cmd: list[str], *, check: bool, cwd: str | None) -> int:
    """run command"""
    safe_print(f"{CYAN}$ {cmd_to_str(cmd)}{RESET}")
    return utils.run_foreground_command(cmd, cwd=cwd, check=check)


def build_cmd(task: Task, dyn_args: list[str]) -> list[str]:
    """按 task.type 构建命令行（执行方式见 menu_registry 注册表）。"""
    builder = get_task_runner(task.ttype)
    return builder(task, dyn_args)


def _build_cmd_python(task: Task, dyn_args: list[str]) -> list[str]:
    """task.type=python：用当前解释器跑脚本。"""
    if not task.script:
        raise ValueError("task.type=python 必须提供 script")
    # OCR：只 expanduser 不 resolve——相对 script 会被子进程的 cwd
    # （task.cwd）解析，解释器报 No such file or directory。启动前
    # 解析成绝对路径。
    script_path = str(Path(task.script).expanduser().resolve())
    return [sys.executable, script_path, *task.fixed_args, *dyn_args]


def _build_cmd_command(task: Task, dyn_args: list[str]) -> list[str]:
    """task.type=cmd：直接执行配置的命令列表。"""
    if not task.cmd:
        raise ValueError("task.type=cmd 必须提供 cmd(list)")
    return list(task.cmd) + task.fixed_args + dyn_args


def _collect_int(p: Prompt, out: list[str]) -> bool:
    """收集 int 类型参数（collect_task_args 辅助）。返回 False 表示取消。"""
    # OCR：int(p.default) 急切求值且未校验——default 为 ""/非数字时
    # ValueError 直接冲出 collect_task_args 中断整个任务。解析失败回退
    # None（交给交互输入兜底）。
    default: int | None
    try:
        default = int(p.default) if p.default else None
    except (TypeError, ValueError):
        default = None
    v = ask_int(
        p.label,
        default,
        example=p.example,
        required=p.required,
    )
    if v is None and p.required:
        return False
    if v is not None:
        out.append(str(v))
    return True


def _collect_choice(p: Prompt, out: list[str]) -> bool:
    """收集 choice 类型参数（collect_task_args 辅助）。返回 False 表示取消。"""
    ex = p.example if p.example else ("/".join(p.choices) if p.choices else None)
    v = ask_str(p.label, p.default, example=ex, required=p.required).strip()
    if p.choices and v not in p.choices:
        safe_print(f"{YELLOW}输入必须是：{','.join(p.choices)}，已取消。{RESET}")
        return False
    out.append(v)
    return True


def _collect_str(p: Prompt, out: list[str]) -> bool:
    """收集 str 类型参数。"""
    v = ask_str(p.label, p.default, example=p.example, required=p.required)
    # OCR 批次八：可选提示留空时 ask_str 返回 ""，原样追加会让下游
    # 收到空参数而不是「未提供」，任务侧 default 兜底随之失效。
    if v or p.required:
        out.append(v)
    return True


def _collect_line(p: Prompt, out: list[str]) -> bool:
    """收集 line 类型参数（整行按 shell 规则切分成多个参数）。"""
    # OCR：line 分支此前写死 required=False，配置里 required: true
    # 仍接受空答案且不产出参数——与其他分支口径一致化
    line = ask_str(p.label, p.default, example=p.example, required=p.required)
    if line.strip():
        out.extend(shlex.split(line))
    return True


def collect_task_args(prompts: list[Prompt]) -> list[str] | None:
    """交互式收集 Task 所需的动态参数（参数类型见 menu_registry 注册表）。"""
    out: list[str] = []
    for p in prompts:
        collector = get_param_collector(p.ptype)
        if not collector(p, out):
            return None

    return out


def execute_task(task: Task) -> None:
    """执行 Task 模式菜单项（外部命令）。"""
    dyn_args = collect_task_args(task.prompts)
    if dyn_args is None:
        return

    if task.confirm:
        safe_print("")
        if not confirm_yes(task.confirm):
            safe_print(f"{YELLOW}已取消。{RESET}")
            return

    cmd = build_cmd(task, dyn_args)
    run_command(cmd, check=task.check, cwd=task.cwd)


# ============================================================
# Handler 执行（Callable 模式）
# ============================================================


def run_handler_item(item: MenuItem) -> None:
    """执行 Handler 模式菜单项（本地 Python 函数）。"""
    if item.handler is None:
        return
    args: tuple[Any, ...] = ()
    if item.args_provider:
        provided = item.args_provider()
        if provided is None:
            return
        args = provided
    item.handler(*args)


# ============================================================
# UI 渲染
# ============================================================


def compute_widths(items: list[MenuItem], back_right: str, total_w: int) -> tuple[int, int]:
    """compute widths"""
    right_w = max([display_width(it.hint) for it in items] + [display_width(back_right)])
    left_w = total_w - COLUMN_GAP - right_w
    if left_w < 12:
        left_w = 12
        right_w = max(0, total_w - COLUMN_GAP - left_w)
    return left_w, right_w


def print_header(title: str, total_w: int) -> None:
    """print header"""
    line_w = total_w + 4
    content = truncate_to_width(f" {title}", total_w)
    pad = total_w - display_width(content)
    safe_print(GREEN + "=" * line_w + RESET)
    safe_print(GREEN + "==" + RESET + content + (" " * max(0, pad)) + GREEN + "==" + RESET)
    safe_print(GREEN + "=" * line_w + RESET)


def print_row(left: str, right: str, left_w: int, right_w: int) -> None:
    """print row"""
    ltxt = truncate_to_width(left, left_w)
    rtxt = truncate_to_width(right, right_w)
    lp = left_w - display_width(ltxt)
    rp = right_w - display_width(rtxt)
    safe_print(
        GREEN
        + "=="
        + RESET
        + ltxt
        + (" " * max(0, lp))
        + (" " * COLUMN_GAP)
        + rtxt
        + (" " * max(0, rp))
        + GREEN
        + "=="
        + RESET
    )


def print_menu(title: str, items: list[MenuItem], is_root: bool) -> None:
    """print menu"""
    cols = get_terminal_size(fallback=(120, 24)).columns
    total_w = max(70, min(110, cols - 6))

    back_left = " Q. 退出 / exit" if is_root else " Q. 返回上级菜单 / back"
    back_right = "输入 Q"
    left_w, right_w = compute_widths(items, back_right, total_w)

    print_header(title, total_w)
    for it in items:
        print_row(f" {it.key}. {it.title}", it.hint, left_w, right_w)

    line_w = total_w + 4
    safe_print(GREEN + "=" * line_w + RESET)
    print_row(back_left, back_right, left_w, right_w)
    safe_print(GREEN + "=" * line_w + RESET)


# ============================================================
# 主循环
# ============================================================


def _pick_item(choice: str, menu: list[MenuItem]) -> MenuItem | None:
    """按按键匹配菜单项（不区分大小写）。"""
    normalized = choice.upper()
    return next((item for item in menu if item.key.upper() == normalized), None)


def _exec_picked(picked: MenuItem, stack: list[tuple[str, list[MenuItem]]]) -> bool:
    """执行选中项（进入子菜单 / 运行任务 / 执行 handler），返回是否退出。"""
    if picked.submenu:
        stack.append((f"子菜单：{picked.title}", picked.submenu))
        return False

    if not picked.task and not picked.handler:
        safe_print(f"{YELLOW}该菜单未配置 task 或 handler。{RESET}")
        safe_input("按回车返回...")
        return False

    clear_screen()
    safe_print(f"{BOLD}{GREEN}>>> 正在执行：{picked.title}{RESET}\n")
    try:
        if picked.task:
            execute_task(picked.task)
        elif picked.handler:
            run_handler_item(picked)
    # 菜单回调边界：单个菜单处理失败必须回到菜单主循环，而不是退出整个程序。
    except Exception as e:
        safe_print(f"\n{YELLOW}执行异常：{e}{RESET}")
    safe_print("")
    safe_input("按回车返回...")
    return False


def _handle_choice(choice: str, stack: list[tuple[str, list[MenuItem]]]) -> bool:
    """处理用户选择"""
    _current_title, menu = stack[-1]

    if choice == "Q":
        if len(stack) == 1:
            safe_print(f"{GREEN}已退出。{RESET}")
            return True
        stack.pop()
        return False

    picked = _pick_item(choice, menu)
    if not picked:
        safe_print(f"{YELLOW}无效选项：{choice}{RESET}")
        safe_input("按回车返回...")
        return False

    return _exec_picked(picked, stack)


def main_loop(menu_items: list[MenuItem], title: str = "主菜单") -> None:
    """通用菜单主循环。

    :param menu_items: 顶层菜单项列表
    :param title:      顶层菜单标题
    """
    stack: list[tuple[str, list[MenuItem]]] = [(title, menu_items)]

    while True:
        clear_screen()
        current_title, menu = stack[-1]
        print_menu(current_title, menu, is_root=(len(stack) == 1))

        choice = safe_input(f"{CYAN}请输入您的选择: {RESET}").strip().upper()
        if not choice:
            continue

        if _handle_choice(choice, stack):
            return


def list_menu_json(items: list[MenuItem]) -> list[dict[str, Any]]:
    """将菜单转换为 JSON 可序列化的字典列表"""
    result: list[dict[str, Any]] = []
    for item in items:
        entry: dict[str, Any] = {
            "key": item.key,
            "title": item.title,
            "hint": item.hint,
        }
        if item.task:
            # OCR 批次二十六：--list/--json 输出原先只导出 type/script/cmd，
            # fixed_args/prompts/confirm/check/cwd 全部丢失，handler 型条目
            # 退化为 key/title/hint 且看不出是可调用项。补齐其余 task 字段
            # 并标记 handler 条目，使导出结构与真实配置一致。
            entry["task"] = {
                "type": item.task.ttype,
                "script": item.task.script,
                "cmd": item.task.cmd,
                "fixed_args": item.task.fixed_args,
                "prompts": [vars(p) for p in item.task.prompts],
                "confirm": item.task.confirm,
                "check": item.task.check,
                "cwd": item.task.cwd,
            }
        if item.handler is not None:
            entry["handler"] = True
            entry["args_provider"] = item.args_provider is not None
        if item.submenu:
            entry["submenu"] = list_menu_json(item.submenu)
        result.append(entry)
    return result


if __name__ == "__main__":
    import argparse

    from common.output import create_formatter

    parser = argparse.ArgumentParser(description="通用终端菜单引擎")
    parser.add_argument("--list", action="store_true", help="列出菜单结构")
    parser.add_argument("--json", action="store_true", dest="json_mode", help="以 JSON 格式输出")
    args = parser.parse_args()

    # 示例菜单
    _demo_menu: list[dict[str, Any]] = [
        {
            "key": "1",
            "title": "打印当前目录",
            "task": {"type": "cmd", "cmd": ["pwd"]},
        },
        {
            "key": "2",
            "title": "更多示例（子菜单）",
            "submenu": [
                {"key": "1", "title": "查看日期", "task": {"type": "cmd", "cmd": ["date"]}},
            ],
        },
    ]

    menu_items = build_menu(_demo_menu)

    if args.list:
        fmt = create_formatter(json_mode=args.json_mode, command="menu")
        menu_data = list_menu_json(menu_items)
        fmt.success("菜单结构", data={"items": menu_data})
        fmt.output_result()
    else:
        main_loop(menu_items, title="示例菜单")
