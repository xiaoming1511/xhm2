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
"""

import json
import os
from typing import Any, Dict, Tuple

STATUS_KEY_CYCLE = "cycle"


def load_state(path: str) -> Dict[str, Any]:
    """从磁盘加载状态文件，损坏/缺失返回空 dict。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def save_state(path: str, state: Dict[str, Any]) -> bool:
    """原子写状态文件（tmp + os.replace），权限 0600。"""
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = "{}.tmp".format(path)
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return True
    except OSError:
        return False


def edge_decision(
    state: Dict[str, Any], key: str, now_ts: float, cycle_token: float
) -> Tuple[bool, str]:
    """判定某告警键本轮是否发送。

    同一键在同一监控周期（cycle_token 相同）内只发 1 条；
    监控文件更新推进周期后再次放行。返回 (是否发送, 原因)。
    """
    entry = state.get(key)
    if isinstance(entry, dict) and entry.get(STATUS_KEY_CYCLE) == cycle_token:
        return False, "same_cycle"
    state[key] = {"ts": now_ts, STATUS_KEY_CYCLE: cycle_token}
    return True, "new_cycle"


def prune_state(
    state: Dict[str, Any], now_ts: float, max_age_sec: int = 86400
) -> int:
    """清理长期未更新的键（默认 24h），防止状态文件无限增长。"""
    stale = [k for k, v in state.items()
             if isinstance(v, dict) and now_ts - v.get("ts", 0) > max_age_sec]
    for k in stale:
        del state[k]
    return len(stale)
