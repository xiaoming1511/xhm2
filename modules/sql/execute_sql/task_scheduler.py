#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务定时调度模块。

通过状态文件记录每个任务的上次执行时间，支持 cron_minutes 字段
实现任务级定时步长控制（如某些任务每 5 分钟执行一次）。
"""

import json
import os
from datetime import datetime

from common.utils import safe_print


def _get_state_path(config_path):
    """获取状态文件路径：与配置文件同目录，后缀 _runtime.json。"""
    return os.path.splitext(os.path.abspath(config_path))[0] + "_runtime.json"


def _load_state(config_path):
    """加载状态文件，返回 dict。文件不存在或损坏时返回空 dict。"""
    state_path = _get_state_path(config_path)
    if not os.path.exists(state_path):
        return {}
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, ValueError, IOError):
        return {}


def _save_state(config_path, state):
    """保存状态文件。"""
    state_path = _get_state_path(config_path)
    try:
        with open(state_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except IOError as e:
        safe_print("[!] 无法写入调度状态文件 {}: {}".format(state_path, e))


def should_run_task(config_path, task_key, cron_minutes):
    """判断任务是否应在此次执行。

    如果 cron_minutes 为 0 或未设置，始终执行。
    否则检查距上次执行是否已超过 cron_minutes 分钟。

    Args:
        task_key: 任务标识（取自 _comment 字段，支持中文）。

    Returns:
        True 表示应执行，False 表示跳过。
    """
    if not cron_minutes or cron_minutes <= 0:
        return True

    state = _load_state(config_path)
    last_run_str = state.get(task_key, {}).get("last_run", "")

    if not last_run_str:
        return True

    try:
        last_run = datetime.strptime(last_run_str, "%Y-%m-%d %H:%M:%S")
        elapsed = (datetime.now() - last_run).total_seconds() / 60.0
        return elapsed >= cron_minutes
    except ValueError:
        return True


def mark_task_run(config_path, task_key):
    """标记任务已执行，更新状态文件中的 last_run 时间。

    Args:
        task_key: 任务标识（取自 _comment 字段，支持中文）。
    """
    state = _load_state(config_path)
    state[task_key] = {"last_run": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    _save_state(config_path, state)