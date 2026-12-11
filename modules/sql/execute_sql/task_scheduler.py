#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务定时调度模块。

通过状态文件记录每个任务的上次执行时间，支持 cron_minutes 字段
实现任务级定时步长控制（如某些任务每 5 分钟执行一次）。

持久化设计（评审 M5 + 崩溃持久性）：
    每批任务成功后追加一行 journal 并立即 flush/fsync，任务「一旦成功」就
    落盘；读取状态时把 journal 合并进 ``*_runtime.json`` 并清空 journal。
    这样既不会回到「每个任务全量读改写 JSON」，也不会像纯批量写那样在
    进程中途被 SIGKILL 时丢掉整批已成功任务的 ``last_run``。
"""

import contextlib
import json
import os
import tempfile
import threading
from datetime import datetime
from typing import Any, Dict, Iterable, Optional

from common.utils import safe_print

# 评审 M5：execute_sql 用线程池并发跑任务，每个成功任务都会 mark_task_run，
# 原实现「读-改-写」无锁且原地覆盖，并发时互相丢更新，写一半崩溃还会留下
# 损坏的 JSON（之后 should_run_task 视所有任务为「从未执行」，节奏全乱）。
_STATE_LOCK = threading.RLock()


def _get_state_path(config_path: str) -> str:
    """获取状态文件路径：与配置文件同目录，后缀 _runtime.json。"""
    return os.path.splitext(os.path.abspath(config_path))[0] + "_runtime.json"


def _get_journal_path(config_path: str) -> str:
    """获取追加式 journal 路径：与状态文件同目录，后缀 _runtime.journal。"""
    return os.path.splitext(os.path.abspath(config_path))[0] + "_runtime.journal"


def _read_state_file(config_path: str) -> Dict[str, Any]:
    """读取 JSON 状态文件，返回 dict。文件不存在或损坏时返回空 dict。"""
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


def _read_journal(config_path: str) -> Dict[str, str]:
    """读取 journal，返回 ``{任务: last_run}``；同任务以最后一条为准。

    进程在写最后一行时被杀可能留下半截 JSON，这类行直接跳过：此处宁可
    少一条（下次重跑一次任务），也不让整份状态读取失败。
    """
    journal_path = _get_journal_path(config_path)
    records: dict[str, str] = {}
    if not os.path.exists(journal_path):
        return records
    try:
        with open(journal_path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except (json.JSONDecodeError, ValueError, TypeError):
                    continue
                if not isinstance(item, dict):
                    continue
                task_key = item.get("task")
                last_run = item.get("last_run")
                if (
                    isinstance(task_key, str)
                    and task_key
                    and isinstance(last_run, str)
                    and last_run
                ):
                    records[task_key] = last_run
    except IOError:
        return {}
    return records


def _save_state(config_path: str, state: Dict[str, Any]) -> bool:
    """保存状态文件（临时文件 + os.replace 原子替换，权限 0600）。

    评审 M5：原地 ``open(..., "w")`` 会在写入过程中清空文件，
    并发/异常退出时可能留下半截 JSON。

    Returns:
        True 表示已成功落盘；False 表示写入失败（调用方应保留 journal 以便
        下次重试合并，而不是丢弃已成功任务的记录）。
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
        return True
    except IOError as e:
        safe_print("[!] 无法写入调度状态文件 {}: {}".format(state_path, e))
        return False
    finally:
        if tmp_path and os.path.exists(tmp_path):
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def _clear_journal(config_path: str) -> None:
    """状态已合并进 JSON 后删除 journal（删除失败不影响状态读取）。"""
    with contextlib.suppress(OSError):
        os.unlink(_get_journal_path(config_path))


def _load_state(config_path: str) -> Dict[str, Any]:
    """加载状态：JSON 状态文件 + journal 合并，返回 dict。

    journal 非空时顺手压缩：合并结果原子写回 JSON，成功后再删除 journal。
    压缩失败则保留 journal，下次读取会再次尝试，不会丢已成功的任务。
    """
    with _STATE_LOCK:
        state = _read_state_file(config_path)
        pending = _read_journal(config_path)
        if not pending:
            return state
        for task_key, last_run in pending.items():
            state[task_key] = {"last_run": last_run}
        if _save_state(config_path, state):
            _clear_journal(config_path)
        return state


def _append_journal(config_path: str, task_keys: Iterable[str], last_run: str) -> None:
    """追加一条或多条 journal 记录并 flush/fsync（持锁调用）。

    返回值无意义：写失败时降级为「读-改-写」JSON，至少保证本次状态不丢。
    """
    journal_path = _get_journal_path(config_path)
    payload = "".join(
        json.dumps({"task": key, "last_run": last_run}, ensure_ascii=False) + "\n"
        for key in task_keys
    )
    try:
        # "a" 模式在 POSIX 上以 O_APPEND 打开，单次小写入不会覆盖并发追加
        with open(journal_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(payload)
            f.flush()
            # flush 只保证进入内核页缓存（进程崩溃/SIGKILL 足够）；fsync
            # 再防机器掉电。单条记录很小，逐任务 fsync 的成本可预期。
            with contextlib.suppress(OSError):
                os.fsync(f.fileno())
        with contextlib.suppress(OSError):
            os.chmod(journal_path, 0o600)
    except IOError as e:
        safe_print("[!] 无法写入调度 journal {}: {}".format(journal_path, e))
        state = _load_state(config_path)
        for key in task_keys:
            state[key] = {"last_run": last_run}
        _save_state(config_path, state)


def should_run_task(config_path: str, task_key: str, cron_minutes: Optional[int]) -> bool:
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


def mark_tasks_run(config_path: str, task_keys: Iterable[Any]) -> None:
    """批量标记任务已执行：一次追加、一次 fsync。

    Args:
        task_keys: 任务标识序列（取自 _comment 字段，支持中文）。
    """
    keys = [str(key) for key in task_keys if str(key or "").strip()]
    if not keys:
        return
    last_run = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # 评审 M5：追加也持锁，避免与其他写入者交错写 journal
    with _STATE_LOCK:
        _append_journal(config_path, keys, last_run)


def mark_task_run(config_path: str, task_key: str) -> None:
    """标记单个任务已执行（任务成功当下即可持久化）。

    只追加一行 journal，不做 JSON 读改写：任务中途被 SIGKILL 时，此前已
    成功任务的 ``last_run`` 仍在下一次 :func:`should_run_task` 中生效。

    Args:
        task_key: 任务标识（取自 _comment 字段，支持中文）。
    """
    mark_tasks_run(config_path, [task_key])
