#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""终端 UI 工具：交互提示、进度与高亮输出。"""

from __future__ import annotations

import re
import sys
import unicodedata

# 仅类型检查可见：运行期注解已由 future annotations 延迟求值，
# 避免 `xhm help` 首次渲染命令表时加载 typing。
if False:  # pragma: no cover - TYPE_CHECKING
    from typing import Any, Sequence

# 终端显示宽度：优先使用 wcwidth（正确处理组合字符/零宽字符/emoji），
# 缺失时回退到下方手写的东亚宽度实现（评审 P2-*：可选依赖带 try/except）。
try:
    from wcwidth import wcswidth as _wcswidth
except ImportError:  # pragma: no cover - wcwidth 为可选依赖
    _wcswidth = None


def _safe_print(message: object) -> None:
    """terminal_ui 内部安全打印，避免循环依赖 utils.safe_print"""
    text = message if isinstance(message, str) else str(message)
    try:
        print(text)
    except UnicodeEncodeError:
        encoding = sys.stdout.encoding or "utf-8"
        print(text.encode(encoding, errors="replace").decode(encoding, errors="replace"))


GREEN = "\033[32m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
RESET = "\033[0m"
BOLD = "\033[1m"

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def strip_ansi(text: str) -> str:
    """strip ansi"""
    return ANSI_RE.sub("", text)


def display_width(text: str) -> int:
    """计算终端显示宽度（东亚宽字符按 2 计）。

    优先走 wcwidth.wcswidth；该库能正确处理组合字符、零宽字符与 emoji。
    不可用或返回 -1（含不可打印控制字符）时，回退到手工 east_asian_width 实现。
    """
    clean = strip_ansi(text)
    if _wcswidth is not None:
        width = _wcswidth(clean)
        if width >= 0:
            return int(width)
    width = 0
    for ch in clean:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def pad_text(text: str, width: int) -> str:
    """按显示宽度右补空格（中文/emoji 按实际占位对齐）。

    Args:
        text: 原始文本
        width: 目标显示宽度（已足够宽时不截断）

    Returns:
        补齐后的文本
    """
    return str(text) + " " * max(0, width - display_width(str(text)))


def print_table(
    rows: Sequence[Sequence[Any]],
    headers: Sequence[Any],
    empty_text: str = "(无数据)",
) -> None:
    """打印 ASCII 表格（按显示宽度对齐，支持中文/ANSI 颜色）。

    统一各业务的表格输出，避免每个模块各写一套对齐逻辑（宽字符算错位）。

    Args:
        rows: 二维行数据，缺列自动补空
        headers: 表头
        empty_text: 无数据时的占位文案
    """
    cols = len(headers)
    widths = [display_width(str(h)) for h in headers]
    for row in rows:
        for i in range(cols):
            cell = str(row[i]) if i < len(row) else ""
            widths[i] = max(widths[i], display_width(cell))

    line = "+-" + "-+-".join("-" * w for w in widths) + "-+"
    _safe_print(line)
    _safe_print("| " + " | ".join(pad_text(str(headers[i]), widths[i]) for i in range(cols)) + " |")
    _safe_print(line)

    if not rows:
        _safe_print("| " + pad_text(empty_text, sum(widths) + (3 * (cols - 1))) + " |")
        _safe_print(line)
        return

    for row in rows:
        row = list(row) + [""] * (cols - len(row))
        _safe_print("| " + " | ".join(pad_text(str(row[i]), widths[i]) for i in range(cols)) + " |")
    _safe_print(line)


def truncate_to_width(text: str, max_w: int, ellipsis: str = "...") -> str:
    """truncate to width"""
    if max_w <= 0:
        return ""
    if display_width(text) <= max_w:
        return text

    ell_w = display_width(ellipsis)
    # OCR 批次二十六：截断循环原先逐字符调用 display_width(ch)，而 ANSI 转义
    # 序列（如 \x1b[32m）是多字符，单字符上 strip_ansi 无法匹配，\x1b 被计宽 1，
    # 导致含颜色码文本被过早截断、截断点可能落在转义序列中间残留半个颜色码。
    # 改为先按「完整 ANSI 序列或单字符」分词：序列整体透传不占宽度，可见字符
    # 与入口判断（display_width 用 strip_ansi）口径一致。
    tokens = re.findall(ANSI_RE.pattern + "|.", text, flags=re.DOTALL)
    if ell_w >= max_w:
        out = []
        cur = 0
        for token in tokens:
            if ANSI_RE.fullmatch(token):
                out.append(token)
                continue
            ch_w = display_width(token)
            if cur + ch_w > max_w:
                break
            out.append(token)
            cur += ch_w
        return "".join(out)

    out = []
    cur = 0
    for token in tokens:
        if ANSI_RE.fullmatch(token):
            out.append(token)
            continue
        ch_w = display_width(token)
        if cur + ch_w + ell_w > max_w:
            break
        out.append(token)
        cur += ch_w
    return "".join(out) + ellipsis


def clear_screen() -> None:
    """clear screen"""
    sys.stdout.write("\033[2J\033[H")
    sys.stdout.flush()


def safe_input(prompt: str) -> str:
    """safe input"""
    try:
        return input(prompt)
    except (KeyboardInterrupt, EOFError):
        _safe_print("\n{}收到中断信号，退出。{}".format(YELLOW, RESET))
        raise SystemExit(0) from None


def ask_str(
    label: str,
    default: str | None = None,
    *,
    example: str | None = None,
    required: bool = False,
) -> str:
    """交互式字符串输入"""
    while True:
        tip = label
        if example:
            tip += "（例如 {}）".format(example)
        if default is not None:
            tip += "（默认 {}）".format(default)
        value = safe_input("{}: ".format(tip)).strip()
        if value:
            return value
        if default is not None:
            return default
        if not required:
            return ""
        _safe_print("{}该项不能为空，请重新输入。{}".format(YELLOW, RESET))


def ask_int(
    label: str,
    default: int | None = None,
    *,
    example: str | None = None,
    required: bool = False,
) -> int | None:
    """交互式整数输入"""
    raw = ask_str(
        label,
        str(default) if default is not None else None,
        example=example,
        required=required,
    )
    if raw == "" and not required:
        return None
    try:
        return int(raw)
    except ValueError:
        _safe_print("{}请输入整数，已取消。{}".format(YELLOW, RESET))
        return None


def confirm_yes(message: str) -> bool:
    """confirm yes"""
    value = safe_input("{}{}: {}".format(YELLOW, message, RESET)).strip().upper()
    return value == "YES"
