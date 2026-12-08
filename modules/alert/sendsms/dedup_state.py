#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""告警周期去重状态机 [EXTENSION]（2026-09-05，按监控周期下发）。

背景：监控文件 2~5 分钟更新一次而告警脚本每分钟执行，需保证：
- 故障持续期间，每个监控周期发 1 条短信（故障心跳）；
- 同一周期内告警脚本的重复扫描静默；
- 恢复后短信自然停止（无需恢复通知概念）。

周期标识 = 本轮扫描中"最新鲜"监控文件的 mtime（文件每被监控
进程重写一次即推进一轮）。状态由调用方持有与落盘，配置由调用方
传入，本模块为纯函数，便于单元测试。

并发模型（评审 P2-4）：``alert -rule X`` 是**按规则独立起进程**的，
同一分钟可能有多个进程读写同一个 ``alert_state.json``。因此：
- 写盘用「进程唯一临时名 + 排他 flock + os.replace」，避免两个进程
  互相截断对方的临时文件而写出半截 JSON（损坏后 ``load_state`` 返回空
  dict，等于去重全部失效 → 每分钟重复发短信）；
- 写盘前按 ``touched``/``dropped`` 与磁盘现有内容**合并**，只覆盖本次
  真正判定过的键，不把其他进程刚写入的键回滚掉（丢更新会导致下一轮
  重复发送）。
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
import time
from typing import Any, Iterable

try:  # Windows 无 fcntl：退化为不加锁（生产为 Linux）
    import fcntl
except ImportError:  # pragma: no cover - 平台差异
    fcntl = None  # type: ignore[assignment]  # Windows 无 fcntl，退化为不加锁

STATUS_KEY_CYCLE = "cycle"

# 等锁上限：告警流程不能被锁卡死，超时后降级为「无锁但仍用唯一临时名写入」
_LOCK_TIMEOUT_SEC = 10.0

# 进程内串行化：Windows 没有 flock（fcntl 为 None），线程池并发写同一文件时
# 仍需要互斥，否则「读盘-合并-落盘」之间会互相覆盖。POSIX 上 flock 负责跨进程，
# 本锁负责同进程多线程，两者叠加才完整。
_PROCESS_LOCK = threading.Lock()


def load_state(path: str) -> dict[str, Any]:
    """从磁盘加载状态文件，损坏/缺失返回空 dict。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


def _load_state_strict(path: str) -> dict[str, Any] | None:
    """严格版加载：区分「可安全合并」与「读取失败」（OCR 批次八）。

    Returns:
        {} 表示文件缺失/损坏（可恢复，可当空基线合并）；
        None 表示读取失败（权限/瞬时 IO）——此时若仍以空 dict 为基线
        合并写回，会把磁盘上其他规则进程的状态整体抹掉（去重全部失效）。
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError:
        return {}
    except OSError:
        return None
    return loaded if isinstance(loaded, dict) else {}


class _StateLock:
    """状态文件的排他 advisory 锁（独立的 ``<state>.lock`` 侧文件）。

    锁不能加在状态文件本身上：``os.replace`` 会换掉 inode，加锁无意义。
    """

    def __init__(self, path: str) -> None:
        """初始化锁对象（不立即获取锁）。"""
        self.path = path + ".lock"
        self.fd: int | None = None

    def __enter__(self) -> "_StateLock":
        """获取排他锁；拿不到时在超时后降级继续（不阻塞告警）。"""
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        try:
            self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        except OSError:
            self.fd = None
            return self
        if fcntl is None:
            return self
        deadline = time.monotonic() + _LOCK_TIMEOUT_SEC
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    # OCR：超时后 break 会在未持锁的情况下做读盘-合并-落盘，
                    # 期间其他进程写入的 touched 键被整体覆盖（丢更新 →
                    # 下轮重复发送）。放弃本次写盘，由调用方「保存失败」
                    # 路径提示、下次扫描重试。
                    if self.fd is not None:
                        with contextlib.suppress(OSError):
                            os.close(self.fd)
                        self.fd = None
                    raise OSError(
                        "获取去重状态锁超时: {}（放弃本次写盘，等待重试）".format(self.path)
                    ) from None
                time.sleep(0.05)
        return self

    def __exit__(self, *_exc: Any) -> None:
        """释放锁并关闭句柄。"""
        if self.fd is None:
            return
        if fcntl is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self.fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(self.fd)
        self.fd = None


def _merge_state(
    disk: dict[str, Any], mine: dict[str, Any], touched: Iterable[str], dropped: Iterable[str]
) -> dict[str, Any]:
    """把本轮内存状态合并进磁盘状态（评审 P2-4 防丢更新）。

    规则：本进程判定过的键（``touched``）以内存为准；没碰过的键优先保留
    磁盘上的值（可能是别的规则进程刚写的）；``dropped`` 是本轮 prune 掉
    的过期键，合并后必须仍然删除，否则状态文件只增不减。

    Args:
        disk: 写盘前重新读到的磁盘内容
        mine: 本进程内存状态
        touched: 本进程做过 edge_decision 的键
        dropped: 本进程 prune 掉的键

    Returns:
        待写入的合并结果
    """
    touched_set = set(touched)
    merged = dict(disk)
    # OCR：`key not in merged` 分支会把本进程内存里「未判定过」的旧键
    # 回写磁盘，复活其他进程刚撤销/prune 的键——失败告警被继续抑制、
    # 状态文件只增不减。合并语义以磁盘为准：只有本进程真正判定过的键
    # 才允许覆盖/新增。
    for key, value in mine.items():
        if key in touched_set:
            merged[key] = value
    for key in dropped:
        merged.pop(key, None)
    return merged


def save_state(
    path: str,
    state: dict[str, Any],
    touched: Iterable[str] | None = None,
    dropped: Iterable[str] | None = None,
) -> bool:
    """原子写状态文件（唯一临时名 + flock + os.replace），权限 0600。

    Args:
        path: 状态文件路径
        state: 内存状态
        touched: 本轮判定过的键；给出时与磁盘内容合并（防并发丢更新）
        dropped: 本轮 prune 掉的键

    Returns:
        True 表示写盘成功
    """
    parent = os.path.dirname(path)
    tmp = ""
    try:
        if parent:
            os.makedirs(parent, exist_ok=True)
        with _PROCESS_LOCK, _StateLock(path):
            if touched is None:
                payload = state
            else:
                # OCR 批次八：读取失败时放弃合并写并如实返回失败——
                # 以空基线继续写会把磁盘上其他规则的状态整体抹掉。
                baseline = _load_state_strict(path)
                if baseline is None:
                    return False
                payload = _merge_state(baseline, state, touched, dropped or ())
            # mkstemp：同进程多线程/多进程各拿各的唯一文件名，绝不互相截断。
            # （用 pid 命名不够：线程池里同一进程的多个写者会撞名）
            fd, tmp = tempfile.mkstemp(
                prefix=os.path.basename(path) + ".", suffix=".tmp", dir=parent or "."
            )
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                json.dump(payload, f, ensure_ascii=False)
            _replace_with_retry(tmp, path)
            tmp = ""
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)
        return True
    except OSError:
        return False
    finally:
        if tmp:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def _replace_with_retry(src: str, dst: str, attempts: int = 5) -> None:
    """``os.replace`` 带重试（Windows 上目标被读打开时会短暂 PermissionError）。

    Args:
        src: 临时文件
        dst: 目标文件
        attempts: 最多尝试次数
    """
    last: OSError | None = None
    for index in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:  # 仅 Windows 会出现
            last = exc
            time.sleep(0.05 * (index + 1))
    if last is not None:
        raise last
    raise OSError("os.replace 失败: {}".format(dst))


def edge_decision(
    state: dict[str, Any], key: str, now_ts: float, cycle_token: float
) -> tuple[bool, str]:
    """判定某告警键本轮是否发送。

    同一键在同一监控周期（cycle_token 相同）内只发 1 条；
    监控文件更新推进周期后再次放行。返回 (是否发送, 原因)。
    """
    entry = state.get(key)
    if isinstance(entry, dict) and entry.get(STATUS_KEY_CYCLE) == cycle_token:
        return False, "same_cycle"
    state[key] = {"ts": now_ts, STATUS_KEY_CYCLE: cycle_token}
    return True, "new_cycle"


def prune_state(state: dict[str, Any], now_ts: float, max_age_sec: int = 86400) -> int:
    """清理长期未更新的键（默认 24h），防止状态文件无限增长。"""
    stale = []
    for k, v in state.items():
        # OCR：状态文件是用户可编辑 JSON——ts 可能是字符串/None（减法抛
        # TypeError 打断收尾、cron 一条告警都发不出），非 dict 条目永不
        # 满足条件、永不清理还被合并写反复回写。统一视为过期清理。
        ts = None
        if isinstance(v, dict):
            raw_ts = v.get("ts")
            if isinstance(raw_ts, (int, float)):
                ts = raw_ts
        if ts is None or now_ts - ts > max_age_sec:
            stale.append(k)
    for k in stale:
        del state[k]
    return len(stale)
