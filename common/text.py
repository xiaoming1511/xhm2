#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
text.py - 统一文本处理工具

提供编码检测、文件读取等文本处理功能，消除代码重复。
"""

from __future__ import annotations

import os
import sys

# 仅类型检查可见：运行期注解已由 future annotations 延迟求值，
# 避免 CLI 冷启动（common.__init__ 会导入本模块对齐 stdout 编码）加载 typing。
if False:  # pragma: no cover - TYPE_CHECKING
    from typing import IO, Sequence

# 默认编码回退列表
DEFAULT_ENCODINGS: Sequence[str] = ("utf-8", "gbk", "gb18030", "latin-1")

# 控制台输出编码：生产终端为 GBK，需要 UTF-8 时用该环境变量覆盖
STDIO_ENCODING_ENV = "XHM_PYTHONIO_ENCODING"
STDIO_DEFAULT_ENCODING = "gbk"


def _normalize_encoding_name(name: str) -> str:
    """统一编码名写法：``UTF8`` / ``utf_8`` / ``utf-8`` 视为同一个。"""
    normalized = str(name).strip().lower().replace("_", "-")
    if normalized in ("utf-8", "utf8"):
        return "utf-8"
    return normalized


def align_stdio_encoding(encoding: str | None = None) -> None:
    """把本进程 stdout/stderr 对齐到生产终端编码（幂等、best-effort）。

    默认按 ``XHM_PYTHONIO_ENCODING``（缺省 gbk）重设两个输出流。重复调用
    无副作用：流已经是目标编码时直接跳过。

    显式申请 utf-8 时**不能直接 return**——重定向/管道下 Python 推断的编码
    是 cp936，UTF-8 覆盖会静默失效；只有流已经是 utf-8 才跳过 reconfigure。

    Args:
        encoding: 目标编码；None 时读环境变量，再缺省取 ``STDIO_DEFAULT_ENCODING``
    """
    raw = encoding if encoding is not None else os.environ.get(STDIO_ENCODING_ENV)
    target = _normalize_encoding_name(raw or STDIO_DEFAULT_ENCODING)
    if not target:
        return
    for stream in (sys.stdout, sys.stderr):
        current = _normalize_encoding_name(getattr(stream, "encoding", "") or "")
        if current == target:
            continue
        # LookupError 不是 ValueError 子类——非法编码名（如 gb2312x）必须一并
        # 抑制，否则会在 import 期直接崩掉整个包。
        # typeshed 把 sys.stdout 标注为 TextIO（无 reconfigure）；实际是
        # TextIOWrapper。getattr 取不到时跳过，与原先 suppress(AttributeError) 等价。
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding=target, errors="replace")
        except (AttributeError, LookupError, ValueError, OSError):
            # 不改用 contextlib.suppress：本模块位于 CLI 冷启动路径，
            # 顶层 import contextlib 会连锁加载 collections/functools 约 1.3ms。
            continue


def decode_bytes(data: bytes, encodings: Sequence[str] | None = None) -> str:
    """
    尝试使用多种编码解析字节流，若均失败则使用 utf-8 强制替换解析

    Args:
        data: 待解码的字节数据
        encodings: 尝试使用的编码列表，默认使用 DEFAULT_ENCODINGS

    Returns:
        解码后的字符串
    """
    if not data:
        return ""

    encs = encodings or DEFAULT_ENCODINGS
    for enc in encs:
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def read_text_auto(
    path: str,
    encodings: Sequence[str] | None = None,
    strip: bool = False,
) -> str:
    """
    自动检测编码并读取文本文件内容

    Args:
        path: 文件路径
        encodings: 编码候选列表，默认使用 DEFAULT_ENCODINGS
        strip: 是否去除首尾空格

    Returns:
        文件内容字符串

    Raises:
        IOError: 文件读取失败
    """
    encs = encodings or DEFAULT_ENCODINGS
    last_error: Exception | None = None

    for enc in encs:
        try:
            with open(path, "r", encoding=enc) as f:
                content = f.read()
            return content.strip() if strip else content
        except UnicodeDecodeError as exc:
            # OCR：只对编码错误换候选重试；OSError（文件不存在/权限/
            # 中途 I/O 失败）不是编码问题，重试每个候选只会徒劳打开多次，
            # 且 read 中途 I/O 失败落到 latin-1 会静默返回残缺内容。
            last_error = exc
        except OSError:
            raise

    if last_error is not None:
        raise IOError(
            "无法识别文件编码（已尝试 {}）: {}".format(", ".join(encs), path)
        ) from last_error
    raise IOError("failed to read file: {}".format(path))


def open_file_with_encoding(
    path: str,
    mode: str = "r",
    encodings: Sequence[str] | None = None,
) -> tuple[IO[str], str]:
    """
    尝试多种编码打开文件，返回 (file_object, encoding)

    Args:
        path: 文件路径
        mode: 打开模式，默认 "r"
        encodings: 编码候选列表，默认使用 DEFAULT_ENCODINGS

    Returns:
        (file_object, encoding) 元组

    Raises:
        IOError: 无法以任何编码打开文件
    """
    # OCR：编码校验此前只对字面 "r" 生效——"rt"/"r+" 等合法读模式会静默
    # 跳过验证（GBK 文件当 utf-8 句柄返回，读到中文才炸）；二进制模式
    # （rb）会让 open(encoding=...) 抛 ValueError 裸出。
    read_mode = mode.startswith("r") and "b" not in mode
    if "b" in mode:
        raise ValueError("二进制模式 {} 不需要编码探测，请直接 open()".format(mode))
    encs = encodings or DEFAULT_ENCODINGS
    last_error: Exception | None = None

    for enc in encs:
        fp = None
        try:
            fp = open(path, mode, encoding=enc)  # noqa: SIM115  (句柄由调用方关闭)
            # 验证编码是否正确：整文件流式解码一遍再回到开头。
            # 只 readline() 不够——TextIOWrapper 按块解码，块内若无中文就会被判为
            # 合规（如首行是纯 ASCII 的 JSON、后面才是 GBK 中文），读到后面才炸。
            if read_mode:
                while fp.read(65536):
                    pass
                fp.seek(0)
            return fp, enc
        except UnicodeDecodeError as exc:
            if fp is not None:
                fp.close()
            last_error = exc
            continue
        except OSError:
            # 打开失败（不存在/权限）不是编码问题，不逐候选重试
            if fp is not None:
                fp.close()
            raise

    raise IOError("无法识别文件编码: {}".format(path)) from last_error
