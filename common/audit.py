#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
audit.py - 统一操作审计（评审 P1-1 合规红线）

背景：旧实现远程操作「无直接 SSH/rm/scp 审计」（__main__.py 帮助文本自述），
全项目仅 SQL DML 有审计日志。本模块提供 CLI 层统一审计通道：

- JSONL 按日滚动落盘（audit-YYYYMMDD.jsonl），保留策略由运维侧归档（≥180 天）；
- 记录：时间戳 / 操作人 / 动作 / 目标主机 / 命令 / 执行结果 / 详情摘要；
- 零新增依赖（stdlib 即可），文件权限 0o600；
- 审计失败不阻塞主流程，仅打印警告。

配置：framework.yaml ``audit.log_dir``（默认 ~/.xhm/audit）。
"""

from __future__ import annotations

import collections
import contextlib
import datetime
import getpass
import json
import os
import sys
from typing import Any

from common.framework_config import get as get_config
from common.utils import safe_print

DEFAULT_AUDIT_DIR = "~/.xhm/audit"


def audit_dir() -> str:
    """返回审计目录（配置优先，缺省 ~/.xhm/audit）。"""
    return str(get_config("audit", "log_dir", DEFAULT_AUDIT_DIR) or DEFAULT_AUDIT_DIR)


def _audit_file_path(dt: datetime.datetime | None = None) -> str:
    """纯计算某天的审计文件路径（按日滚动），无副作用。"""
    day = (dt or datetime.datetime.now()).strftime("%Y%m%d")
    directory = os.path.expanduser(audit_dir())
    return os.path.join(directory, "audit-{}.jsonl".format(day))


def _ensure_audit_dir() -> None:
    """确保审计目录存在且 0700。

    OCR：读路径不应触发写副作用（查询不存在的日期不该建目录），且
    makedirs/chmod 的 OSError 不能让查询带 traceback 崩掉——写路径
    调用本函数并捕获，读路径只算路径不建目录。
    """
    directory = os.path.dirname(_audit_file_path())
    # 目录 0700（评审 P3-12）：文件本身是 0600，但目录若是 0755，同机其他
    # 用户可 listdir 看到「谁在哪天做过什么」的文件清单与操作频率。
    # 目录已存在时 makedirs 不改权限，因此再显式 chmod 一次（失败不致命）。
    os.makedirs(directory, mode=0o700, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(directory, 0o700)


def _audit_file(dt: datetime.datetime | None = None) -> str:
    """计算并确保某天的审计文件路径（写路径使用）。"""
    path = _audit_file_path(dt)
    _ensure_audit_dir()
    return path


def _current_user() -> str:
    """返回操作人。

    评审：原实现优先读 ``LOGNAME``/``USER`` 环境变量，``LOGNAME=root xhm ...``
    就能把高危操作记到别人头上（审计不可信）。改为以内核态 uid 为准
    （POSIX 下 ``pwd.getpwuid(os.getuid())``），环境变量只作为兜底展示。
    """
    try:
        import pwd  # POSIX only

        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError, OSError):
        pass
    try:
        return getpass.getuser()
    except (OSError, KeyError):
        return os.environ.get("USERNAME") or "unknown"


def log_audit(action: str, target: str, command: str, ok: bool, detail: str | None = None) -> None:
    """写入一条操作审计记录（JSONL 追加，0o600）。

    Args:
        action: 动作类型（如 remote.cmd / deploy.sync / service.stop / sql.dml）
        target: 目标主机/组/资源
        command: 执行的命令或参数摘要
        ok: 执行是否成功
        detail: 详情摘要（可选，截断至 500 字符防爆库）
    """
    record: dict[str, Any] = {
        # OCR 批次二十八：带本地时区偏移（aware timestamp），跨时区/夏令时期间
        # 的审计记录仍可可靠排序与关联；按日滚动的文件名仍用本地日期。
        "ts": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "user": _current_user(),
        "action": action,
        "target": str(target or "-"),
        "command": str(command or "")[:500],
        "ok": bool(ok),
    }
    if detail:
        record["detail"] = str(detail)[:500]
    line = json.dumps(record, ensure_ascii=False)

    try:
        path = _audit_file()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            # OCR：os.write 可能短写（信号中断/磁盘满），返回值被忽略会
            # 产生截断的 JSONL 行、破坏审计链。循环写满全部字节。
            data = (line + "\n").encode("utf-8", errors="replace")
            while data:
                written = os.write(fd, data)
                if written <= 0:
                    raise OSError("os.write 返回 {}，写入未推进".format(written))
                data = data[written:]
        finally:
            os.close(fd)
    except OSError as exc:
        safe_print("[!] 审计写入失败（不影响主流程）: {}".format(exc))


def query_audit(
    limit: int = 100, action: str | None = None, dt: datetime.datetime | None = None
) -> list[dict[str, Any]]:
    """查询今日（或指定日期）审计记录，返回最近 limit 条。

    Args:
        limit: 返回条数上限
        action: 按动作类型过滤（可选）
        dt: 指定日期（缺省今天）

    Returns:
        审计记录列表（按写入顺序）
    """
    records: collections.deque[dict[str, Any]] = collections.deque(maxlen=max(int(limit), 0))
    # OCR 批次二十五：deque(maxlen=limit) 只保留尾部 limit 条——审计文件
    # 一天可涨到数十万行，limit=10 的查询没必要全量物化
    # OCR：查询走纯路径计算（不建目录、不 chmod），log_dir 配置错误时
    # 也不再带 traceback 崩掉查询
    path = _audit_file_path(dt)
    if not os.path.exists(path):
        return list(records)
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                # OCR：截断行/手工编辑/合法非对象 JSON（123、"x"、[...]）会让
                # record.get 抛 AttributeError 中断整个查询
                if not isinstance(record, dict):
                    continue
                if action and record.get("action") != action:
                    continue
                records.append(record)
    except OSError as exc:
        safe_print("[!] 审计读取失败: {}".format(exc))
        return []
    return list(records)


if __name__ == "__main__":
    # 便捷查询：python audit.py [limit] [action]
    _limit = int(sys.argv[1]) if len(sys.argv) > 1 else 100
    _action = sys.argv[2] if len(sys.argv) > 2 else None
    for _record in query_audit(limit=_limit, action=_action):
        safe_print(json.dumps(_record, ensure_ascii=False))
