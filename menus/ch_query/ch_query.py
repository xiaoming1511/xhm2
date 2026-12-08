#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ch_query.py - 常用 ClickHouse 查询菜单入口。

复用 menus/menu_tools.py 通用菜单引擎，支持两种使用方式：

1. 交互菜单（默认）：``xhm menu-ch`` / ``python3 menus/ch_query/ch_query.py``
2. 直接执行（脚本/CI）：``xhm menu-ch nycx 5min`` 等，参数与菜单内一致

命令::

    nycx 5min
    nycx <接口名称> <开始时间> <结束时间>
    nyshowerror <接口名称> <开始时间> <结束时间>

SQL 全部集中放在 ``menus/ch_query/sql/`` 下（当前为待接入模板），
填入真实 SQL 并删除文件内的 XHM-TEMPLATE-PENDING 标记即可生效。
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from datetime import datetime, timedelta
from typing import Any, Sequence

import common.terminal_ui as tui
from common.exceptions import XhmError
from common.utils import safe_main, safe_print
from menus import menu_tools
from menus.ch_query import ch_templates
from menus.ch_query.ch_commands import VARIANTS, QueryRequest, parse_command, usage_text
from menus.ch_query.ch_runner import (
    QueryResult,
    print_result,
    render_sql,
    result_as_dict,
    run_query,
)
from menus.menu_tools import MenuItem

# ============================================================
# 执行
# ============================================================


def _print_dry_run(request: QueryRequest, sql: str, json_mode: bool) -> None:
    """输出 dry-run 结果（只渲染 SQL，不连接数据库）。"""
    if json_mode:
        safe_print(
            json.dumps(
                {
                    "command": request.command,
                    "variant": request.vid,
                    "params": dict(request.params),
                    "template": ch_templates.template_path(request.template),
                    "sql": sql,
                    "warnings": list(request.warnings),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    safe_print("{}{}[dry-run] {}{}".format(tui.BOLD, tui.GREEN, request.describe(), tui.RESET))
    safe_print("模板：{}".format(ch_templates.template_path(request.template)))
    safe_print("参数：{}".format(json.dumps(request.params, ensure_ascii=False)))
    for warning in request.warnings:
        safe_print("{}{}{}".format(tui.YELLOW, warning, tui.RESET))
    safe_print("")
    safe_print(sql.rstrip())


def _emit_json(result: QueryResult) -> None:
    """以 JSON 输出查询结果（便于管道消费）。"""
    safe_print(json.dumps(result_as_dict(result), ensure_ascii=False, indent=2))


def execute_argv(
    argv: Sequence[str],
    *,
    limit: int | None = None,
    timeout: int | None = None,
    json_mode: bool = False,
    dry_run: bool = False,
    verbose: bool = False,
    vertical: bool = False,
) -> int:
    """解析并执行一条查询命令，返回退出码（0 成功 / 1 执行失败 / 2 参数错误）。

    Args:
        verbose: 额外输出客户端路径、口令来源与 SQL（排查用，默认关闭）
        vertical: 结果按记录竖排显示（列多/字段长时更易读）
    """
    try:
        request = parse_command(argv)
    except XhmError as exc:
        safe_print("{}{}{}".format(tui.YELLOW, "[!] {}".format(exc), tui.RESET))
        return 2

    if dry_run:
        try:
            sql = render_sql(request, limit=limit)
        except XhmError as exc:
            safe_print("{}{}{}".format(tui.YELLOW, "[!] {}".format(exc), tui.RESET))
            return 2
        _print_dry_run(request, sql, json_mode)
        return 0

    try:
        result = run_query(request, limit=limit, timeout=timeout, verbose=verbose)
    except XhmError as exc:
        safe_print("{}{}{}".format(tui.YELLOW, "[!] {}".format(exc), tui.RESET))
        return 1

    if json_mode:
        _emit_json(result)
    else:
        print_result(result, show_sql=verbose, vertical=vertical)
    return 0


# ============================================================
# 交互菜单 handler
# ============================================================


def _menu_nycx_5min() -> None:
    """菜单项：nycx 5min。"""
    execute_argv(["nycx", "5min"])


def _ask_range() -> list[str] | None:
    """交互收集「接口 + 时间范围」，取消时返回 None。"""
    interface = tui.ask_str("请输入接口名称", example="/carry/reApply", required=True)
    if not interface:
        return None

    # 提示默认值用紧凑写法（与命令行输入格式一致，不随 sql_time_format 变化）
    now = datetime.now().replace(microsecond=0)
    start_default = (now - timedelta(hours=1)).strftime("%Y%m%d%H%M")
    end_default = now.strftime("%Y%m%d%H%M")
    start = tui.ask_str("请输入开始时间（如 202611231400）", default=start_default, required=True)
    end = tui.ask_str("请输入结束时间（如 202611231500）", default=end_default, required=True)
    return [interface, start, end]


def _menu_nycx_range() -> None:
    """菜单项：nycx 接口 + 时间范围。"""
    collected = _ask_range()
    if collected is None:
        return
    execute_argv(["nycx", *collected])


def _menu_error_range() -> None:
    """菜单项：nyshowerror 接口 + 时间范围。"""
    collected = _ask_range()
    if collected is None:
        return
    execute_argv(["nyshowerror", *collected])


def _menu_command_line() -> None:
    """菜单项：手动输入完整命令。"""
    line = tui.ask_str(
        "请输入命令",
        example="nycx 5min / nycx /carry/reApply 202611231000 202611231100",
        required=True,
    )
    if not line:
        return
    try:
        argv = shlex.split(line)
    except ValueError as exc:
        safe_print("{}{}{}".format(tui.YELLOW, "[!] 命令无法解析：{}".format(exc), tui.RESET))
        return
    execute_argv(argv)


def _menu_help() -> None:
    """菜单项：命令帮助。"""
    safe_print(usage_text())
    safe_print("")
    safe_print("提示：命令名大小写不敏感；时间用紧凑写法 202611231400，")
    safe_print("      接口名称与时间直接粘贴即可，多个参数之间用空格分隔。")


def _menu_templates() -> None:
    """菜单项：SQL 模板接入状态。"""
    safe_print("SQL 模板目录：{}".format(ch_templates.SQL_DIR))
    safe_print("")
    for variant in VARIANTS:
        status = ch_templates.template_status(variant.template)
        mark = "已接入" if status.ready else "待接入"
        color = tui.GREEN if status.ready else tui.YELLOW
        safe_print("  {}{}{} {}".format(color, mark, tui.RESET, variant.usage))
        safe_print("      说明: {}".format(variant.summary))
        safe_print("      模板: {}".format(status.path))
        if not status.ready:
            safe_print("      原因: {}".format(status.reason))
        if status.placeholders:
            safe_print(
                "      占位符: {}".format(
                    ", ".join("{{{{{}}}}}".format(p) for p in status.placeholders)
                )
            )


def build_menus() -> list[MenuItem]:
    """构建交互菜单结构。"""
    return [
        MenuItem("1", "nycx 近 5 分钟库表数据", "nycx 5min", handler=_menu_nycx_5min),
        MenuItem(
            "2", "nycx 接口调用情况（指定时间段）", "nycx 接口 起止时间", handler=_menu_nycx_range
        ),
        MenuItem(
            "3", "nyshowerror 接口失败原因", "nyshowerror 接口 起止时间", handler=_menu_error_range
        ),
        MenuItem("4", "手动输入命令 / 参数", "支持粘贴完整命令", handler=_menu_command_line),
        MenuItem("5", "命令帮助", "输入 5", handler=_menu_help),
        MenuItem("6", "SQL 模板状态", "输入 6", handler=_menu_templates),
    ]


# ============================================================
# 入口
# ============================================================


def _list_templates(json_mode: bool) -> None:
    """输出模板接入状态（--list-templates）。"""
    items: list[dict[str, Any]] = []
    for variant in VARIANTS:
        status = ch_templates.template_status(variant.template)
        items.append(
            {
                "usage": variant.usage,
                "summary": variant.summary,
                "template": status.path,
                "ready": status.ready,
                "reason": status.reason,
                "placeholders": status.placeholders,
            }
        )
    if json_mode:
        safe_print(json.dumps({"templates": items}, ensure_ascii=False, indent=2))
        return
    for item in items:
        safe_print(
            "[{}] {}\n    {}（{}）".format(
                "已接入" if item["ready"] else "待接入",
                item["usage"],
                item["template"],
                item["reason"] or "占位符: " + ", ".join(item["placeholders"]),
            )
        )


@safe_main
def main() -> None:
    """main"""
    from common.output import create_formatter

    parser = argparse.ArgumentParser(description="常用 ClickHouse 查询菜单（nycx / nyshowerror）")
    parser.add_argument("command", nargs="*", metavar="CMD", help="直接执行命令，如: nycx 5min")
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="覆盖模板 {{limit}}（默认取 ch_query.default_limit）",
    )
    parser.add_argument("--timeout", type=int, default=None, help="查询超时秒数")
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="显示客户端路径、口令来源与 SQL（排查用）"
    )
    parser.add_argument(
        "-V", "--vertical", action="store_true", help="结果按记录竖排显示（列多/字段长时更易读）"
    )
    parser.add_argument("--json", action="store_true", dest="json_mode", help="以 JSON 输出结果")
    parser.add_argument(
        "--dry-run", action="store_true", dest="dry_run", help="只渲染 SQL，不连接数据库"
    )
    parser.add_argument("--list", action="store_true", help="列出菜单结构")
    parser.add_argument(
        "--list-templates", action="store_true", dest="list_templates", help="列出 SQL 模板接入状态"
    )
    args = parser.parse_args()

    if args.list:
        fmt = create_formatter(json_mode=args.json_mode, command="menu-ch")
        fmt.success(
            "常用 ClickHouse 查询菜单结构", data={"items": menu_tools.list_menu_json(build_menus())}
        )
        sys.exit(fmt.output_result())

    if args.list_templates:
        _list_templates(args.json_mode)
        sys.exit(0)

    if args.command:
        sys.exit(
            execute_argv(
                args.command,
                limit=args.limit,
                timeout=args.timeout,
                json_mode=args.json_mode,
                dry_run=args.dry_run,
                verbose=args.verbose,
                vertical=args.vertical,
            )
        )

    menu_tools.main_loop(build_menus(), title="常用 ClickHouse 查询")


if __name__ == "__main__":
    main()


# ============================================================
# cli.py 唯一路由自注册（评审 #2）：import 时注册；
# 脚本模式（python3 xxx.py）运行时由 __main__ guard 跳过
# ============================================================
if __name__ != "__main__":
    from common.entrypoint import register_module_entry

    register_module_entry("menu-ch")
