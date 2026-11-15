#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MySQL 字符集管理模块。

负责数据库字符集自动探测、MySQL 字符集 → Python codec 映射、缓存管理。
"""

import contextlib
import os
import subprocess
import threading
from typing import Any, Dict, List, Tuple

from common.framework_config import get as get_config
from common.utils import safe_print

# 按 (login_path, database) 缓存自动探测到的数据库字符集，避免重复探测
_charset_cache: Dict[Tuple[str, str], str] = {}
_charset_cache_lock = threading.Lock()


def _get_task_charset(task: Dict[str, Any]) -> str:
    """获取任务字符集，优先级：task.charset 显式指定 > 自动探测 > 配置默认值。

    自动探测：先用 utf8mb4 发一条纯 ASCII 的元数据查询，读取 information_schema
    获取该数据库的 DEFAULT_CHARACTER_SET_NAME，缓存结果。
    """
    # 1. 用户显式指定了 charset，直接用
    explicit = task.get("charset")
    if explicit:
        return str(explicit)

    default_charset = get_config("sql", "default_character_set", "utf8mb4")
    login_path = task.get("login_path") or get_config("sql", "default_login_path", "default")
    database = task.get("database") or get_config("sql", "default_database", "default")
    db_key = (login_path, database)

    # 2. 检查缓存
    with _charset_cache_lock:
        cached = _charset_cache.get(db_key)
        if cached is not None:
            return cached

    # 3. 自动探测：纯 ASCII 查询，不包含中文，utf8mb4 连接下不会触发 collation 冲突
    probed = _probe_db_charset(task, default_charset)

    with _charset_cache_lock:
        _charset_cache[db_key] = probed
    return probed


def _mysql_charset_to_codec(charset: str) -> str:
    """将 MySQL 字符集名映射为 Python codec 名。

    MySQL 字符集名（如 utf8mb4、utf8mb3）与 Python 标准 codec 名不同，
    直接用于 str.encode() 会触发 LookupError: unknown encoding。
    映射后用于 encode/decode，传 mysql 命令行时仍使用原始 MySQL 名。
    """
    mapping = {
        "utf8mb4": "utf-8",
        "utf8mb3": "utf-8",
        "utf8": "utf-8",
        "gbk": "gbk",
        "gb18030": "gb18030",
        "latin1": "latin-1",
        "ascii": "ascii",
        "binary": "latin-1",
    }
    return mapping.get(charset.lower(), "utf-8")


def _terminate_process_tree(proc: subprocess.Popen) -> None:
    """升级式终止整棵探测子进程并收割（OCR 批次七）。

    communicate(timeout)/kill() 只作用于直接子进程；探测命令经过 ssh 时，
    孙进程会继续持有管道甚至运行。start_new_session 使子进程独立成组，
    这里按进程组 terminate → kill 升级，并保证收割完成。
    """
    import signal
    with contextlib.suppress(Exception):
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    try:
        proc.wait(timeout=3)
    except Exception:
        with contextlib.suppress(Exception):
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        with contextlib.suppress(Exception):
            proc.wait(timeout=3)


def _execute_charset_probe(probe_cmd: List[str], sql_bytes: bytes, default_charset: str) -> str:
    """执行字符集探测命令，返回探测到的字符集名称。

    OCR 批次七：超时必须终止**整棵**进程树并完成收割，而不是只杀直接
    子进程；未收割前不判定 returncode，避免信号打到已复用的 PID。
    """
    proc = None
    try:
        proc = subprocess.Popen(
            probe_cmd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=False,
            start_new_session=True,
            env={"PATH": os.environ.get("PATH", ""),
                 "HOME": os.environ.get("HOME", "")},
        )
    except Exception:
        return default_charset
    try:
        stdout_bytes, _stderr_bytes = proc.communicate(input=sql_bytes, timeout=15)
        if proc.returncode != 0:
            return default_charset
        charset_name = stdout_bytes.decode("ascii", errors="ignore").strip().lower()
        if charset_name and charset_name in (
            "utf8mb4", "utf8", "gbk", "gb18030", "latin1",
            "utf8mb3", "ascii", "binary",
        ):
            return "utf8" if charset_name == "utf8mb3" else charset_name
    except subprocess.TimeoutExpired:
        _terminate_process_tree(proc)
        return default_charset
    except Exception:
        if proc.poll() is None:
            _terminate_process_tree(proc)
        return default_charset
    return default_charset


def _probe_db_charset(task: Dict[str, Any], default_charset: str) -> str:
    """探测数据库默认字符集。

    用 utf8mb4 连接发一条纯 ASCII 的 information_schema 查询，
    读取 DEFAULT_CHARACTER_SET_NAME。查询只涉及系统库的 ASCII 字段，
    不会触发中文 collation 冲突。
    探测失败时回退到配置默认值（utf8mb4）。
    """
    # 延迟导入避免循环依赖
    from common.mysql_client import _DB_IDENT_PATTERN, get_mysql_cmd

    database = str(task.get("database") or get_config("sql", "default_database", "default"))
    login_path = task.get("login_path") or get_config("sql", "default_login_path", "default")

    # 评审 H1：database 会被拼进 SQL 字符串字面量，且探测路径在
    # build_mysql_cmd() 的 _safe_positional() 校验**之前**执行，
    # 因此必须在这里独立校验，否则 `x'; DROP TABLE t; -- ` 可执行任意 SQL。
    if not _DB_IDENT_PATTERN.match(database):
        safe_print("[!] 数据库名含非法字符，已跳过字符集探测（使用默认值 {}）: {!r}".format(
            default_charset, database))
        return default_charset

    probe_sql = (
        "SELECT DEFAULT_CHARACTER_SET_NAME FROM "
        "information_schema.SCHEMATA WHERE SCHEMA_NAME='{}' LIMIT 1"
    ).format(database)
    sql_bytes = (probe_sql + "\n").encode("ascii")

    # 探测时强制用 utf8mb4 启动（ASCII 安全），不经过 _get_task_charset 避免递归
    probe_cmd = [get_mysql_cmd()]
    # 评审 M-9：login_path 为空时不能拼 `--login-path=`，否则探测必然鉴权失败，
    # 白白付出一次连接超时（最长 15s）；与 build_mysql_cmd 的真值判断保持一致。
    if login_path:
        probe_cmd.append("--login-path={}".format(login_path))
    probe_cmd.extend(["--default-character-set=utf8mb4", "-N", "-B", "information_schema"])

    result = _execute_charset_probe(probe_cmd, sql_bytes, default_charset)
    if result != default_charset:
        safe_print("[i] 自动探测数据库字符集: {} -> {}".format(database, result))
    return result
