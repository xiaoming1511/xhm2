#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ch_templates.py - SQL 模板的集中加载、就绪判断与占位符渲染。

所有 SQL 都放在 ``menus/ch_query/sql/`` 下，代码里不出现任何业务 SQL：

- 新增/替换 SQL 只需改对应的 ``.sql`` 文件，不动 Python；
- 模板文件带 ``XHM-TEMPLATE-PENDING`` 标记时视为「待接入」，
  执行会给出明确提示而不是把空 SQL 发给 clickhouse-client；
- 占位符写法为 ``{{name}}``（双大括号），由本模块做**精确文本替换**，
  因此 SQL 里的 ClickHouse 花括号语法（如 ``{a:UInt8}``）不受影响。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Dict, List

from common.exceptions import XhmError
from common.text import read_text_auto

#: SQL 模板目录
SQL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sql")

#: 模板待接入标记（出现在文件中即视为未就绪）
PENDING_MARK = "XHM-TEMPLATE-PENDING"

#: 占位符：{{name}}
PLACEHOLDER_PATTERN = re.compile(r"\{\{(\w+)\}\}")

_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT = re.compile(r"--[^\n]*")


class TemplateError(XhmError):
    """SQL 模板缺失/未就绪/占位符不匹配。"""


@dataclass
class TemplateStatus:
    """模板就绪状态（菜单「SQL 模板状态」与执行前检查共用）。"""

    name: str
    path: str
    ready: bool
    reason: str = ""
    placeholders: List[str] = field(default_factory=list)


def template_path(name: str) -> str:
    """返回模板文件的绝对路径（拒绝带目录部分的名称）。"""
    if not name or os.path.basename(name) != name:
        raise TemplateError("非法模板名：{}（只能是 menus/ch_query/sql/ 下的文件名）".format(name))
    return os.path.join(SQL_DIR, name)


def strip_comments(text: str) -> str:
    """去掉 SQL 注释，用于判断「是否真的有可执行语句」。"""
    without_block = _BLOCK_COMMENT.sub(" ", text)
    return _LINE_COMMENT.sub(" ", without_block)


def _placeholders(sql: str) -> List[str]:
    """提取 SQL（去注释后）中出现的占位符，保序去重。"""
    seen: List[str] = []
    for match in PLACEHOLDER_PATTERN.finditer(sql):
        name = match.group(1)
        if name not in seen:
            seen.append(name)
    return seen


def template_status(name: str) -> TemplateStatus:
    """检查模板是否可直接执行。

    就绪条件：文件存在、不含 ``XHM-TEMPLATE-PENDING`` 标记、
    去掉注释后仍有 SQL 语句。
    """
    path = template_path(name)
    if not os.path.isfile(path):
        return TemplateStatus(name=name, path=path, ready=False, reason="模板文件不存在")

    try:
        text = read_text_auto(path)
    except (OSError, UnicodeError) as exc:
        return TemplateStatus(
            name=name, path=path, ready=False, reason="模板读取失败：{}".format(exc)
        )

    sql = strip_comments(text)
    placeholders = _placeholders(sql)
    if PENDING_MARK in text:
        return TemplateStatus(
            name=name,
            path=path,
            ready=False,
            reason="模板待接入（文件含 {} 标记）".format(PENDING_MARK),
            placeholders=placeholders,
        )
    if not sql.strip():
        return TemplateStatus(
            name=name,
            path=path,
            ready=False,
            reason="模板中没有可执行的 SQL",
            placeholders=placeholders,
        )
    return TemplateStatus(name=name, path=path, ready=True, placeholders=placeholders)


def load_template(name: str) -> str:
    """读取模板原文。

    Raises:
        TemplateError: 文件不存在或读取失败
    """
    path = template_path(name)
    try:
        return read_text_auto(path)
    except (OSError, UnicodeError) as exc:
        raise TemplateError("读取 SQL 模板失败：{}（{}）".format(path, exc)) from exc


def render_text(text: str, params: Dict[str, str]) -> str:
    """把模板文本中的 ``{{name}}`` 替换为参数值。

    Args:
        text: 模板原文
        params: 参数表（值会转成 str）

    Returns:
        渲染后的 SQL

    Raises:
        TemplateError: 模板里存在参数表未提供的占位符
    """
    required = _placeholders(strip_comments(text))
    missing = [name for name in required if name not in params]
    if missing:
        raise TemplateError(
            "SQL 模板缺少参数：{}（已有：{}）".format(
                ", ".join(missing), ", ".join(sorted(params)) or "无"
            )
        )

    def _substitute(match: "re.Match[str]") -> str:
        """替换单个占位符。

        只在参数表里存在同名项时替换：注释里的示例占位符不参与必填校验，
        留着原文比抛 KeyError 更合适。
        """
        name = match.group(1)
        return str(params[name]) if name in params else match.group(0)

    return PLACEHOLDER_PATTERN.sub(_substitute, text)


def render_template(name: str, params: Dict[str, str]) -> str:
    """加载并渲染模板，模板未就绪时抛出可读错误。

    Raises:
        TemplateError: 模板不存在 / 未接入 / 占位符不匹配
    """
    status = template_status(name)
    if not status.ready:
        raise TemplateError(
            "SQL 模板尚未就绪：{}\n原因：{}\n"
            "请在该文件中写入 SQL（保留 {{{{start_time}}}} 等占位符）后重试。".format(
                status.path, status.reason
            )
        )
    return render_text(load_template(name), params)


__all__ = [
    "PENDING_MARK",
    "SQL_DIR",
    "TemplateError",
    "TemplateStatus",
    "load_template",
    "render_template",
    "render_text",
    "strip_comments",
    "template_path",
    "template_status",
]
