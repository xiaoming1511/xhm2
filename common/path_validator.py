#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""路径白名单校验模块（通用，无业务耦合）。

防止路径遍历和越界写入，通过 realpath 规范化路径后做前缀匹配
（带路径分隔符边界）。白名单目录由调用方传入，common 不读取业务配置。
"""

from __future__ import annotations

import os

from common.utils import safe_print


def validate_path_whitelist(path: str, allowed_dirs: list[str], label: str = "") -> bool:
    """校验 path 是否位于 allowed_dirs 之一（realpath 规范化后前缀匹配）。

    使用 realpath 规范化路径，解析 ..、符号链接、重复分隔符，
    然后对父目录做前缀匹配（带路径分隔符边界，避免 /a/b 匹配到 /a/bbb）。

    评审 P1-8：未配置白名单（空列表）时**默认拒绝**（fail-closed），防止新环境
    静默放开防遍历防线；请先在 framework.yaml 配置 allowed_output_dirs。

    Args:
        path: 待校验路径
        allowed_dirs: 白名单目录列表（空列表视为未配置，默认拒绝）
        label: 日志标签（可选，用于标识校验来源）

    Returns:
        True 表示通过校验（位于白名单内），False 表示路径越界或白名单未配置。
    """
    if not allowed_dirs:
        safe_print(
            "[!] 安全拒绝 {}: 未配置白名单目录（allowed_dirs 为空），默认禁止。"
            "请在 framework.yaml 对应配置节中添加输出目录白名单".format(label)
        )
        return False

    # realpath 规范化：解析 ..、符号链接、重复分隔符
    real_path = os.path.realpath(path)
    real_parent = os.path.dirname(real_path)
    # OCR 批次二十六：parent_with_sep 与循环变量无关，属循环不变量，
    # 每轮重复 rstrip + 拼接纯属浪费，提到循环外只算一次。
    parent_with_sep = real_parent.rstrip(os.sep) + os.sep

    for allowed in allowed_dirs:
        # OCR：空白/非字符串条目让 realpath("") 退化为 CWD，等于放开整个
        # 工作目录子树；本模块是通用防线，自行剔除而非依赖调用方过滤
        if not isinstance(allowed, str) or not allowed.strip():
            continue
        real_allowed = os.path.realpath(allowed)
        # 确保以路径分隔符结尾，避免 /projects/cnf/resp 匹配到 /projects/cnf/respXXX
        allowed_prefix = real_allowed.rstrip(os.sep) + os.sep
        # 父目录本身等于白名单目录，或位于白名单目录下
        if real_parent == real_allowed or parent_with_sep.startswith(allowed_prefix):
            return True

    safe_print(
        "[!] {} 安全拒绝: 输出路径 {} 不在白名单目录 {}".format(label, real_path, allowed_dirs)
    )
    return False
