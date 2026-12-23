#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
xhm.common - 核心模块

包模式导入引导（评审 P0-5）：
xhm.common 以下全部模块沿用 AGENTS.md 规定的顶层绝对导入
（``from common.X import ...``，禁相对导入），其成立前提是「xhm 包目录在 sys.path」：

- 源树直跑（crontab 脚本模式 / python -m xhm）：由 __main__.py 或 crontab 的
  PYTHONPATH 注入，天然满足；
- 包模式（``import xhm.common`` / pip 安装）：此处自动把 xhm 包目录补入 sys.path，
  与脚本模式补位对称，保证 ``from common.*`` 全部可解析。
"""

from __future__ import annotations

import importlib
import os
import sys

_XHM_PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _XHM_PKG_DIR not in sys.path:
    sys.path.insert(0, _XHM_PKG_DIR)

# 仅类型检查可见：运行期注解已由 future annotations 延迟求值，
# 避免 CLI 冷启动加载 typing（见 common/cli.py 同款处理）。
if False:  # pragma: no cover - TYPE_CHECKING
    from typing import Any

    from common.utils import (
        ConfigParseError,
        MySQLQueryError,
        SCPTransferError,
        SSHCommandError,
        SSHConnectionError,
        XhmError,
        expand_target_hosts,
        parallel_batch_execute,
        parse_ips,
        run_command,
        run_remote_command,
        safe_main,
        safe_print,
    )

__all__ = [
    "ConfigParseError",
    "MySQLQueryError",
    "SCPTransferError",
    "SSHCommandError",
    "SSHConnectionError",
    "XhmError",
    "expand_target_hosts",
    "parallel_batch_execute",
    "parse_ips",
    "run_command",
    "run_remote_command",
    "safe_main",
    "safe_print",
]

# 门面再导出走 PEP 562 模块级 __getattr__（惰性）：
# 顶层 eager ``from common.utils import ...`` 会让任何 ``import common.X``
# 连锁加载 common.utils → inventory_utils → yaml（本机 importtime 约 14ms），
# 而 CLI 冷启动（如 ``python -m xhm version``）只需要 common.cli 的命令目录。
# 首次访问具体名字时才加载 common.utils 并缓存到 globals()，外部用法
# （``from common import XhmError`` / ``common.expand_target_hosts(...)``）不变。
_LAZY_EXPORTS = frozenset(__all__)


def __dir__() -> list[str]:
    """暴露惰性导出名，保证 ``dir(common)`` / ``import *`` 可见。"""
    return sorted(set(globals()) | _LAZY_EXPORTS)


def __getattr__(name: str) -> Any:
    """按需从 common.utils 取门面导出并缓存到模块全局。"""
    if name not in _LAZY_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    utils = importlib.import_module("common.utils")
    try:
        value = getattr(utils, name)
    except AttributeError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    globals()[name] = value
    return value


def _align_stdio_encoding() -> None:
    """统一控制台输出编码（唯一实现见 :func:`common.text.align_stdio_encoding`）。

    生产终端为 GBK，默认按 gbk 输出；需要 UTF-8 时用
    ``XHM_PYTHONIO_ENCODING=utf-8`` 覆盖（本地 Windows 调试常用）。

    ansible-core 2.x 要求的 UTF-8 locale 由 ``common.ansible_ops.get_ansible_env()``
    在**子进程**注入（``xhm remote``、playbook 调用都走它），与这里互不影响
    ——这里只影响本进程的 stdout/stderr。

    保留本函数只为兼容既有调用点（``xhm/__main__.py`` 与包初始化），逻辑已
    收敛到 ``common.text``，避免两处实现再次跑偏。
    """
    from common.text import align_stdio_encoding

    align_stdio_encoding()


_align_stdio_encoding()
