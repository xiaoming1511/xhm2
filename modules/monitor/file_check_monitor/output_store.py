#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""检查结果落盘与历史清理（check_files 的输出侧）。

结果文件按天归档为 ``output/file_check_<日期>.txt``，每行一个 JSON，供
``modules/alert/sendsms/alert.py`` 用 glob ``file_check_*.txt`` 扫描。

按天归档意味着文件只增不减：alert 每轮会把全部历史文件都解析一遍，跑上一年
就是 365 个文件。:func:`prune_outputs` 按
``framework.yaml check_files.output_retention_days``（默认 7 天）清理。
"""

from __future__ import annotations

import contextlib
import glob as glob_mod
import json
import os
import re
from datetime import datetime, timedelta
from typing import Any

from common.utils import atomic_write_lines, ensure_dir

_FILE_NAME_RE = re.compile(r"^file_check_(\d{8})\.txt$")


def write_results(rows: list[dict[str, Any]], date_str: str) -> str:
    """把结果写为 JSON 行文件（每行一 JSON），返回文件路径。

    评审 P3-⑨：改为原子写（tmp + os.replace）。alert 会并发 glob 扫描这些
    文件，直接覆盖写会让它读到半行 JSON → 该行解析失败 → 规则漏判。

    Args:
        rows: 结果行
        date_str: 归档日期（%Y%m%d）
    """
    # OCR 批次二十七：date_str 直接拼进文件名且未校验格式——本模块清理逻辑
    # （_FILE_NAME_RE）只识别严格 file_check_YYYYMMDD.txt，调用方传入其他
    # 格式（含路径分隔符/通配符）会产生既不被回收也破坏 alert glob 约定的
    # 文件，还有路径遍历风险。写入前强制校验 8 位数字。
    if not (isinstance(date_str, str) and re.match(r"^\d{8}$", date_str)):
        raise ValueError("date_str 必须是 8 位数字（%Y%m%d），当前: {!r}".format(date_str))
    from modules.monitor.file_check_monitor.config import OUTPUT_DIR

    ensure_dir(str(OUTPUT_DIR))
    out_path = os.path.join(str(OUTPUT_DIR), "file_check_{}.txt".format(date_str))
    lines = [json.dumps(row, ensure_ascii=False) + "\n" for row in rows]
    atomic_write_lines(out_path, lines)
    return out_path


def prune_outputs(keep_days: Any) -> None:
    """删除超过保留天数的历史结果文件。

    只处理严格符合 ``file_check_YYYYMMDD.txt`` 的文件，其他文件（含手工放的
    临时文件）一律不动；删除失败静默跳过（权限问题不应影响监控主流程）。

    Args:
        keep_days: 保留天数；非法值按 7 处理，<=0 表示不清理
    """
    from modules.monitor.file_check_monitor.config import OUTPUT_DIR

    try:
        days = int(keep_days)
    except (TypeError, ValueError):
        days = 7
    if days <= 0:
        return

    # OCR 批次二十七：改用日期比较。原实现 cutoff 带时间分量而 stamp 是当日
    # 00:00，按完整时间戳比较等价于多删一天的文件；且 check_files 按「昨天」
    # 归档，keep_days=1 时刚写入的昨天文件会立刻被删掉，alert 永远读不到。
    cutoff_date = (datetime.now() - timedelta(days=days)).date()
    for path in glob_mod.glob(os.path.join(str(OUTPUT_DIR), "file_check_*.txt")):
        match = _FILE_NAME_RE.match(os.path.basename(path))
        if not match:
            continue
        try:
            stamp = datetime.strptime(match.group(1), "%Y%m%d")
        except ValueError:
            continue
        if stamp.date() >= cutoff_date:
            continue
        with contextlib.suppress(OSError):
            os.remove(path)
