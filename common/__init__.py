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

import contextlib
import os
import sys

_XHM_PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _XHM_PKG_DIR not in sys.path:
    sys.path.insert(0, _XHM_PKG_DIR)

from common.utils import (  # noqa: E402  (sys.path 就绪后再导入)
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


def _align_stdio_encoding() -> None:
    """统一控制台输出编码，避免 GBK 终端中文乱码。

    生产终端为 GBK，默认按 gbk 输出；需要 UTF-8 时用
    ``XHM_PYTHONIO_ENCODING=utf-8`` 覆盖（本地 Windows 调试常用）。

    ansible-core 2.x 要求的 UTF-8 locale 由 ``common.ansible_ops.get_ansible_env()``
    在**子进程**注入（``xhm remote``、playbook 调用都走它），与这里互不影响
    ——这里只影响本进程的 stdout/stderr。
    """
    encoding = (os.environ.get("XHM_PYTHONIO_ENCODING") or "gbk").strip()
    if not encoding:
        return
    normalized = encoding.lower().replace("_", "-")
    if normalized in ("utf-8", "utf8"):
        normalized = "utf-8"
    # OCR 批次二十五：显式申请 utf-8 时不能直接 return——重定向/管道下
    # Python 推断的编码是 cp936，UTF-8 覆盖会静默失效；只有流已经是
    # utf-8 时才跳过 reconfigure。
    for stream in (sys.stdout, sys.stderr):
        current = getattr(stream, "encoding", "") or ""
        if current.lower().replace("_", "-") == normalized:
            continue
        # OCR 批次二十五：LookupError 不是 ValueError 子类——非法编码名
        # （如 gb2312x）会在 import 期直接崩掉整个包，必须一并抑制
        with contextlib.suppress(AttributeError, LookupError, ValueError, OSError):
            stream.reconfigure(encoding=normalized, errors="replace")


_align_stdio_encoding()
