#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Common framework configuration constants.

框架级常量（并行度、批量大小、超时等）惰性读取 framework.yaml ``defaults`` 节
（评审 P2-8 配置收敛）：每次属性访问实时读取，支持配置热重载。
"""

from __future__ import annotations

from typing import Any

from common.framework_config import get_encodings, get_ssh_user
from common.settings import lazy_get

_SPEC = {
    "PARALLEL_WORKERS": ("defaults", "parallel_workers", 4),
    "BATCH_SIZE": ("defaults", "batch_size", 6),
    "MAX_WORKERS": ("defaults", "max_workers", 30),
    # OCR 批次二十五：QUERY_TIMEOUT 原映射 defaults.ssh_timeout——「查询
    # 超时」与「SSH 超时」语义不同，隐性耦合会让 SSH 调参波及查询方。
    # 独立键缺省仍为 60，配置里无 query_timeout 时行为不变。
    "QUERY_TIMEOUT": ("defaults", "query_timeout", 60),
    "COMMAND_TIMEOUT": ("defaults", "command_timeout", 30),
}

_DYNAMIC = {
    "DEFAULT_REMOTE_USER": get_ssh_user,
    "DEFAULT_TEXT_ENCODINGS": get_encodings,
}


def __dir__() -> list[str]:
    """OCR 批次二十八：暴露惰性属性名，保证 dir() / import * / IDE 补全可见。"""
    return sorted(set(globals()) | set(_SPEC) | set(_DYNAMIC))


def __getattr__(name: str) -> Any:
    """惰性读取框架级配置常量（PEP 562）。"""
    if name in _SPEC:
        return lazy_get(_SPEC, name)
    getter = _DYNAMIC.get(name)
    if getter is not None:
        return getter()
    raise AttributeError(name)
