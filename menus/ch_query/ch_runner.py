#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ch_runner.py - 查询执行与结果展示。

执行链路::

    QueryRequest -> 渲染 SQL 模板 -> 只读校验 -> clickhouse-client
    -> 解析 TabSeparatedWithNames -> 控制台表格 / JSON 输出

输出文件写到仓库 ``temp/`` 下并在读取后删除，不在磁盘留业务数据副本。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Sequence

import common.terminal_ui as tui
from common.clickhouse_client import run_ch_streaming
from common.exceptions import XhmError
from common.framework_config import get as get_config
from common.paths import get_repo_root
from common.utils import ensure_dir, safe_print
from menus.ch_query.ch_commands import QueryRequest
from menus.ch_query.ch_templates import (
    TemplateError,
    render_template,
    strip_comments,
)

#: 只读语句允许的起始关键字
READ_ONLY_KEYWORDS = ("SELECT", "WITH")


class QueryError(XhmError):
    """查询执行失败（clickhouse-client 报错 / 连接失败）。"""


@dataclass
class QueryResult:
    """一次查询的完整结果（供表格展示 / JSON 输出复用）。"""

    request: QueryRequest
    sql: str
    headers: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    total_rows: int = 0
    truncated: bool = False
    elapsed_sec: float = 0.0
    host: str = ""
    database: str = ""


# ============================================================
# 配置
# ============================================================


def _int_config(key: str, default: int, minimum: int = 0) -> int:
    """读取整数配置项，非法值回退默认。"""
    try:
        value = int(get_config("ch_query", key, default))
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


def max_display_rows() -> int:
    """结果最多展示行数。"""
    return _int_config("max_display_rows", 200)


def max_cell_width() -> int:
    """单元格最大显示宽度；0 = 不限制（完整展示，不截断）。"""
    return _int_config("max_cell_width", 0)


def default_limit() -> int:
    """模板 {{limit}} 的取值。"""
    return _int_config("default_limit", 200, minimum=1)


def query_timeout() -> int:
    """查询超时秒数（0 = 不限制）。"""
    return _int_config("timeout", 60)


def target_database() -> str:
    """查询使用的数据库：ch_query.default_database 优先，回退 clickhouse 段。"""
    configured = str(get_config("ch_query", "default_database", "") or "").strip()
    if configured:
        return configured
    return str(get_config("clickhouse", "default_database", "") or "").strip()


def target_host() -> str:
    """查询使用的 ClickHouse 地址（仅用于结果展示）。"""
    return str(get_config("clickhouse", "default_host", "") or "")


# ============================================================
# 只读校验
# ============================================================


def split_statements(sql: str) -> list[str]:
    """按顶层分号拆分语句（忽略单引号字符串内的分号）。"""
    statements: list[str] = []
    buffer: list[str] = []
    in_string = False
    for char in sql:
        if char == "'":
            in_string = not in_string
            buffer.append(char)
        elif char == ";" and not in_string:
            statements.append("".join(buffer))
            buffer = []
        else:
            buffer.append(char)
    statements.append("".join(buffer))
    return [item.strip() for item in statements if item.strip()]


def ensure_read_only(sql: str) -> None:
    """确认 SQL 是单条只读语句。

    Raises:
        TemplateError: 空 SQL、多语句、或不是 SELECT/WITH 开头
    """
    body = strip_comments(sql).strip()
    if not body:
        raise TemplateError("SQL 为空，无法执行（请检查模板文件）")

    statements = split_statements(body)
    if len(statements) != 1:
        raise TemplateError(
            "模板只允许单条只读语句，当前检测到 {} 条（请去掉多余的分号/语句）".format(
                len(statements)
            )
        )

    head = statements[0].split(None, 1)[0].upper().lstrip("(")
    if head not in READ_ONLY_KEYWORDS:
        raise TemplateError(
            "模板只允许 SELECT / WITH 开头的只读语句，当前起始关键字为：{}".format(
                head[:20] or "(空)"
            )
        )


# ============================================================
# 执行
# ============================================================


def render_sql(request: QueryRequest, limit: int | None = None) -> str:
    """渲染该请求对应的 SQL（含只读校验）。"""
    params: dict[str, str] = dict(request.params)
    params["limit"] = str(limit if limit is not None else default_limit())
    sql = render_template(request.template, params)
    ensure_read_only(sql)
    return sql


def _output_path(request: QueryRequest) -> str:
    """生成临时输出文件路径（仓库 temp/ 下，读取后删除）。"""
    directory = os.path.join(get_repo_root(), "temp")
    ensure_dir(directory)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    return os.path.join(directory, "ch_query_{}_{}_{}.tsv".format(request.vid, stamp, os.getpid()))


def _parse_output(path: str, display_cap: int) -> tuple[list[str], list[list[str]], int, bool]:
    """解析 TabSeparatedWithNames 输出。

    Returns:
        (headers, rows, total_rows, truncated)
    """
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        return [], [], 0, False

    headers: list[str] = []
    rows: list[list[str]] = []
    truncated = False
    extra = 0
    with open(path, "r", encoding="utf-8", errors="replace", newline="") as handle:
        header_line = handle.readline().rstrip("\r\n")
        if header_line:
            headers = header_line.split("\t")
        for line in handle:
            if len(rows) < display_cap:
                rows.append(line.rstrip("\r\n").split("\t"))
                continue
            # 超过展示上限：只计数不再保存，保证「返回 N 行」是真实总行数
            # （早期实现在这里 break，被 break 掉的那一行没计入，总数少 1）
            truncated = True
            extra += 1
    return headers, rows, len(rows) + extra, truncated


def run_query(
    request: QueryRequest,
    *,
    limit: int | None = None,
    timeout: int | None = None,
    database: str | None = None,
    verbose: bool = False,
) -> QueryResult:
    """执行查询并返回结构化结果。

    Args:
        verbose: 是否输出「客户端路径 / 口令来源」等诊断信息（默认关闭，
            交互式查询只要结果；排查连不上时用 --verbose 打开）

    Raises:
        TemplateError: 模板未就绪 / SQL 非法
        XhmError: clickhouse-client 执行失败（错误信息来自 stderr）
    """
    sql = render_sql(request, limit=limit)
    db = target_database() if database is None else str(database)
    effective_timeout = query_timeout() if timeout is None else int(timeout)

    task: dict[str, Any] = {"format": "TabSeparatedWithNames"}
    if db:
        task["database"] = db

    out_path = _output_path(request)
    started = time.time()
    try:
        ok, _streamed, stderr = run_ch_streaming(
            task, sql, out_path, "\t", effective_timeout, request.describe(), verbose=verbose
        )
        elapsed = time.time() - started
        if not ok:
            raise QueryError(
                "ClickHouse 查询失败：{}".format((stderr or "clickhouse-client 退出码非 0").strip())
            )

        headers, rows, total, truncated = _parse_output(out_path, max_display_rows())
    finally:
        try:
            if os.path.exists(out_path):
                os.remove(out_path)
        except OSError:
            pass

    return QueryResult(
        request=request,
        sql=sql,
        headers=headers,
        rows=rows,
        total_rows=total,
        truncated=truncated,
        elapsed_sec=elapsed,
        host=target_host(),
        database=db,
    )


# ============================================================
# 展示
# ============================================================


def _cell_width(text: str, width: int) -> str:
    """按显示宽度截断并右侧补空格（对齐逻辑复用 ``terminal_ui.pad_text``）。"""
    return tui.pad_text(tui.truncate_to_width(text, width), width)


def _table_column_count(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> int:
    """表头与实际行中较长的列数（行可能比表头多列）。"""
    column_count = len(headers)
    for row in rows:
        column_count = max(column_count, len(row))
    return column_count


def _table_column_names(headers: Sequence[str], column_count: int) -> list[str]:
    """补齐缺失的表头名，多出来的列命名为 ``colN``。"""
    return list(headers) + ["col{}".format(i + 1) for i in range(column_count - len(headers))]


def _pad_table_rows(rows: Sequence[Sequence[str]], column_count: int) -> list[list[str]]:
    """把每一行补齐到 ``column_count`` 列，短行用空字符串填充。"""
    return [list(row) + [""] * (column_count - len(row)) for row in rows]


def _table_column_widths(
    names: Sequence[str], normalized: Sequence[Sequence[str]], cell_limit: int
) -> list[int]:
    """每列取表头与所有单元格的显示宽度最大值，再按 ``cell_limit`` 截顶。"""
    widths = []
    for index in range(len(names)):
        natural = tui.display_width(names[index])
        for row in normalized:
            natural = max(natural, tui.display_width(row[index]))
        natural = max(1, natural)
        widths.append(natural if cell_limit <= 0 else min(cell_limit, natural))
    return widths


def _shrink_table_widths(widths: list[int], gap: int, total_width: int) -> None:
    """超宽表逐列收缩最宽的列，直到放得下或所有列都到最小宽度 4。"""
    while sum(widths) + gap * (len(widths) - 1) > total_width and max(widths) > 4:
        widest = widths.index(max(widths))
        widths[widest] -= 1


def _render_table_row(values: Sequence[str], widths: Sequence[int], gap: int) -> str:
    """按列宽渲染一行：单元格截断/补空格，列间留 ``gap`` 个空格，去掉尾部空白。"""
    return (" " * gap).join(_cell_width(values[i], widths[i]) for i in range(len(widths))).rstrip()


def format_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    cell_limit: int | None = None,
    total_width: int | None = None,
) -> list[str]:
    """把结果渲染成对齐的文本表格（中文按两列宽计算）。

    Args:
        cell_limit: 单元格宽度上限；``None`` 取配置，``<=0`` 表示不截断
        total_width: 目标总宽度；``None`` 表示**不压缩**（完整输出，超宽交给
            终端折行）。只有显式给出正整数时才按旧逻辑收缩列宽。

    Notes:
        默认不再截断/压缩：运维查日志时被 ``...`` 截掉的关键信息（错误原因、
        时间戳）正是要看的东西。
    """
    cell_limit = max_cell_width() if cell_limit is None else int(cell_limit)

    column_count = _table_column_count(headers, rows)
    if column_count == 0:
        return ["(无数据)"]

    names = _table_column_names(headers, column_count)
    normalized = _pad_table_rows(rows, column_count)
    widths = _table_column_widths(names, normalized, cell_limit)

    gap = 2
    if total_width and total_width > 0:
        _shrink_table_widths(widths, gap, total_width)

    header_line = _render_table_row(names, widths, gap)
    separator = "-" * (sum(widths) + gap * (column_count - 1))
    body = [_render_table_row(row, widths, gap) for row in normalized]
    return [header_line, separator, *body]


def format_vertical(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    """按「一条记录一块」竖排渲染（列名: 值），单元格一律不截断。

    表格在终端里放不下时用它：字段值完整可读，也不会因折行错位。
    """
    if not rows and not headers:
        return ["(无数据)"]

    column_count = len(headers)
    for row in rows:
        column_count = max(column_count, len(row))
    names = list(headers) + ["col{}".format(i + 1) for i in range(column_count - len(headers))]
    name_width = max((tui.display_width(name) for name in names), default=0)

    lines: list[str] = []
    for index, row in enumerate(rows, 1):
        cells = list(row) + [""] * (column_count - len(row))
        lines.append("---- 第 {} 条 ----".format(index))
        for name, value in zip(names, cells, strict=False):
            lines.append("{} : {}".format(tui.pad_text(name, name_width), value))
        lines.append("")
    return lines or ["(无数据)"]


def print_result(
    result: QueryResult,
    *,
    show_sql: bool = False,
    cell_limit: int | None = None,
    vertical: bool = False,
) -> None:
    """在终端输出查询结果（表头摘要 + 表格/竖排 + 截断提示）。

    Args:
        vertical: True 时按记录竖排输出（适合列多/字段长的场景）
    """
    safe_print("{}{}查询：{}{}".format(tui.BOLD, tui.GREEN, result.request.describe(), tui.RESET))
    safe_print("库：{}    地址：{}".format(result.database or "-", result.host or "-"))
    safe_print(
        "耗时：{:.2f}s    返回：{} 行{}".format(
            result.elapsed_sec,
            result.total_rows,
            "（仅展示前 {} 行）".format(len(result.rows)) if result.truncated else "",
        )
    )

    for warning in result.request.warnings:
        safe_print("{}{}{}".format(tui.YELLOW, warning, tui.RESET))

    if show_sql:
        safe_print("")
        safe_print("{}{}{}{}".format(tui.CYAN, "-" * 20, " SQL ", tui.RESET))
        safe_print(result.sql.rstrip())
        safe_print("{}{}{}".format(tui.CYAN, "-" * 46, tui.RESET))

    safe_print("")
    if vertical:
        for line in format_vertical(result.headers, result.rows):
            safe_print(line)
    else:
        lines = format_table(result.headers, result.rows, cell_limit=cell_limit)
        # 表格比终端宽时不再截断内容，只提示可以换竖排看
        for line in lines:
            safe_print(line)

    if result.truncated:
        safe_print(
            "{}{}{}".format(
                tui.YELLOW,
                "[!] 结果共 {} 行，终端只展示前 {} 行（ch_query.max_display_rows）；"
                "如需查看更多请调大该配置或收窄查询范围".format(
                    result.total_rows, len(result.rows)
                ),
                tui.RESET,
            )
        )


def result_as_dict(result: QueryResult) -> dict[str, Any]:
    """把结果转成 JSON 可序列化的字典。"""
    return {
        "command": result.request.command,
        "variant": result.request.vid,
        "params": dict(result.request.params),
        "sql": result.sql,
        "database": result.database,
        "host": result.host,
        "headers": result.headers,
        "rows": result.rows,
        "total_rows": result.total_rows,
        "displayed_rows": len(result.rows),
        "truncated": result.truncated,
        "elapsed_sec": round(result.elapsed_sec, 3),
        "warnings": list(result.request.warnings),
    }
