#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""``xhm search`` 参数解析（仅在执行 search 子命令时按需导入）。

解析器用 ``dataclasses`` / ``typing.NamedTuple`` 定义中间状态与结果；这些
导入不属于 CLI 冷启动路径（``version`` / ``help``），因此从 ``xhm/__main__.py``
拆到本模块，由 ``_cmd_search`` 在函数内惰性导入，避免 ``python -m xhm``
启动时连锁加载 ``dataclasses`` / ``typing``。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Callable, NamedTuple, Sequence


class _SearchArgs(NamedTuple):
    """``xhm search`` 的解析结果。"""

    hosts: list[str]
    keyword: str
    log_path: str
    pattern: str
    recent: int
    max_lines: int


def _parse_search_int_option(argv: Sequence[str], index: int, arg: str) -> tuple[int | None, int]:
    """解析 ``--recent`` / ``--lines`` 的整数参数。

    Returns:
        ``(值, 0)`` 表示成功；``(None, 2)`` 表示参数非法（已写 stderr）。
    """
    # 评审：int() 裸抛——`xhm search foo --recent abc` 直接 traceback
    # 而不是用法提示。坏值按 usage 错误处理（exit 2）。
    try:
        return int(argv[index + 1]), 0
    except ValueError:
        sys.stderr.write("[!] {} 需要整数参数: {}\n".format(arg, argv[index + 1]))
        return None, 2


@dataclass
class _SearchArgsBuilder:
    """``parse_search_args`` 的可变中间状态，最终转成 ``_SearchArgs``。"""

    hosts: list[str] = field(default_factory=list)
    keyword: str = ""
    log_path: str = "/"
    pattern: str = "*.log"
    recent: int = 0
    max_lines: int = 500

    def build(self) -> _SearchArgs:
        return _SearchArgs(
            self.hosts, self.keyword, self.log_path, self.pattern, self.recent, self.max_lines
        )


_SearchOptionHandler = Callable[[Sequence[str], int, _SearchArgsBuilder], tuple[int, int] | None]


def _consume_host_option(
    argv: Sequence[str], index: int, state: _SearchArgsBuilder
) -> tuple[int, int] | None:
    """消费 ``--host H1[,H2]``；下一个 token 是旗标时按缺值处理、不消费。"""
    if index + 1 >= len(argv) or argv[index + 1].startswith("-"):
        # OCR 批次二十七：解析器原先无条件吞掉下一个 token 当值——
        # `xhm search foo --host --json` 会把 hosts 设成 ['--json'] 并
        # 丢掉 --json 开关，随后对假主机发起检索。下一个 token 是
        # 旗标时按缺值处理，交由后续的未知旗标/缺值检查报错。
        return None
    state.hosts.extend(part.strip() for part in argv[index + 1].split(",") if part.strip())
    return index + 2, 0


def _consume_value_option(
    argv: Sequence[str], index: int, state: _SearchArgsBuilder
) -> tuple[int, int] | None:
    """消费 ``--path VALUE`` / ``--pattern VALUE``，按参数名写入对应字段。"""
    if index + 1 >= len(argv):
        return None
    if argv[index] == "--path":
        state.log_path = argv[index + 1]
    else:
        state.pattern = argv[index + 1]
    return index + 2, 0


def _consume_int_option(
    argv: Sequence[str], index: int, state: _SearchArgsBuilder
) -> tuple[int, int] | None:
    """消费 ``--recent N`` / ``--lines N``；非法整数把退出码原样带回。"""
    if index + 1 >= len(argv):
        return None
    value, rc = _parse_search_int_option(argv, index, argv[index])
    if value is None:
        return index, rc
    if argv[index] == "--recent":
        state.recent = value
    else:
        state.max_lines = value
    return index + 2, 0


_SEARCH_OPTION_HANDLERS: dict[str, _SearchOptionHandler] = {
    "--host": _consume_host_option,
    "--path": _consume_value_option,
    "--pattern": _consume_value_option,
    "--recent": _consume_int_option,
    "--lines": _consume_int_option,
}


def _consume_search_option(
    argv: Sequence[str], index: int, state: _SearchArgsBuilder
) -> tuple[int, int] | None:
    """按参数名分派到对应的消费函数；不是已知选项时返回 ``None``。"""
    handler = _SEARCH_OPTION_HANDLERS.get(argv[index])
    if handler is None:
        return None
    return handler(argv, index, state)


def parse_search_args(argv: Sequence[str]) -> tuple[_SearchArgs | None, int]:
    """解析 ``xhm search`` 的参数；失败时已写 stderr 并返回退出码 2。"""
    state = _SearchArgsBuilder()
    index = 0
    while index < len(argv):
        consumed = _consume_search_option(argv, index, state)
        if consumed is not None:
            index, rc = consumed
            if rc:
                return None, rc
            continue
        arg = argv[index]
        if not arg.startswith("-") and not state.keyword:
            state.keyword = arg
        index += 1

    if not state.keyword or not state.hosts:
        sys.stderr.write(
            "用法: xhm search <关键字> --host H1[,H2] [--path /logs] "
            "[--pattern '*.log'] [--recent 分钟] [--lines N] [--json]\n"
        )
        return None, 2
    return state.build(), 0
