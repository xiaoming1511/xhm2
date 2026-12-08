#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务定时调度模块。

通过状态文件记录每个任务的上次执行时间，支持 cron_minutes 字段
实现任务级定时步长控制（如某些任务每 5 分钟执行一次）。
"""

import contextlib
import json
import os
import tempfile
import threading
from datetime import datetime

from common.utils import safe_print

# 评审 M5：execute_sql 用线程池并发跑任务，每个成功任务都会 mark_task_run，
# 原实现「读-改-写」无锁且原地覆盖，并发时互相丢更新，写一半崩溃还会留下
# 损坏的 JSON（之后 should_run_task 视所有任务为「从未执行」，节奏全乱）。
_STATE_LOCK = threading.RLock()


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
            state = json.load(f)
    except (json.JSONDecodeError, ValueError, IOError):
        return {}
    # OCR 批次八：文件被手改/覆盖成 []、"text"、123 等合法 JSON 时
    # json.load 成功但不是对象，docstring 承诺「损坏时返回空 dict」，统一口径。
    return state if isinstance(state, dict) else {}


def _save_state(config_path, state):
    """保存状态文件（临时文件 + os.replace 原子替换，权限 0600）。

    评审 M5：原地 ``open(..., "w")`` 会在写入过程中清空文件，
    并发/异常退出时可能留下半截 JSON。
    """
    state_path = _get_state_path(config_path)
    directory = os.path.dirname(state_path) or "."
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".runtime_", suffix=".tmp", dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, state_path)
        tmp_path = None
    except IOError as e:
        safe_print("[!] 无法写入调度状态文件 {}: {}".format(state_path, e))
    finally:
        if tmp_path and os.path.exists(tmp_path):
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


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

    with _STATE_LOCK:
        state = _load_state(config_path)
        # OCR 批次二十七：状态文件若含旧格式/手修条目（如
        # {"<task_key>": "2026-01-01 00:00:00"}），get 返回 str 而非 dict，
        # 链式 .get 会 AttributeError 打断整个任务运行。非 dict 条目按
        # 「从未执行」处理，重新跑一次即可。
        entry = state.get(task_key)
        last_run_str = entry.get("last_run", "") if isinstance(entry, dict) else ""
    if not last_run_str:
        return True

    try:
        last_run = datetime.strptime(last_run_str, "%Y-%m-%d %H:%M:%S")
        elapsed = (datetime.now() - last_run).total_seconds() / 60.0
        if elapsed < 0:
            # OCR 批次二十七：last_run 在未来（NTP 校时/跨机器拷贝状态文件）
            # 时 elapsed 为负，原实现会静默跳过任务直到墙钟追上（可达数小时）。
            # 未来时间戳视为「到期应执行」。
            return True
        return elapsed >= cron_minutes
    except ValueError:
        return True


def mark_tasks_run(config_path, task_keys):
    """批量标记任务已执行，只读/写状态文件一次。

    并行任务全部结束后调用一次即可：一次加载、一次原子保存，避免每个
    成功任务都「读-改-写」状态文件（100 个任务 = 100 次 JSON 往返）。

    Args:
        task_keys: 任务标识序列（取自 _comment 字段，支持中文）。
    """
    keys = [str(key) for key in task_keys if str(key or "").strip()]
    if not keys:
        return
    last_run = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # 评审 M5：读-改-写整体持锁，避免与其他写入者互相覆盖 last_run
    with _STATE_LOCK:
        state = _load_state(config_path)
        for task_key in keys:
            state[task_key] = {"last_run": last_run}
        _save_state(config_path, state)


def mark_task_run(config_path, task_key):
    """标记单个任务已执行（兼容旧调用；内部委托给 :func:`mark_tasks_run`）。

    Args:
        task_key: 任务标识（取自 _comment 字段，支持中文）。
    """
    mark_tasks_run(config_path, [task_key])
