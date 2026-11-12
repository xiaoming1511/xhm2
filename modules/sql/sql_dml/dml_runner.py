#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQL 执行器：mysql 子进程 + 事务包裹 + affected rows 解析。

回滚机制:
  数据库 autocommit=1 下，临时文件构造:
    START TRANSACTION;
    <原 SQL 内容>;
    COMMIT;
  mysql 默认遇错停止（不加 --force），失败时 COMMIT 不会执行，
  连接断开时未提交事务自动 ROLLBACK，数据库状态 = 执行前状态。

  DDL 语句（CREATE/ALTER/DROP/TRUNCATE）在 MySQL 中隐式提交，
  事务不可回滚，单独执行不包裹事务。
"""

import os
import re
import time
from typing import Any, Dict, Tuple

from common.utils import safe_print
from common.text import decode_bytes
from common.importer import lazy_module, import_from_root


# ============================================================
# 动态导入（兼容包模式 + 脚本/crontab 模式，评审 P2-8 样板收敛）
# ============================================================
_dml_safety_mod = lazy_module("dml_safety")


def _get_dml_safety():
    """懒加载 dml_safety 模块（兼容脚本模式）。"""
    return _dml_safety_mod.load()

def contains_ddl(sql_content: str) -> bool:
    """检测 SQL 是否包含 DDL 语句。"""
    return bool(_get_dml_safety().contains_ddl(sql_content))

def split_statements(sql_content: str):
    """切分 SQL 语句。"""
    return _get_dml_safety().split_statements(sql_content)


# ============================================================
# 复用 execute_sql 模块的子进程管理
# ============================================================
# [EXTENSION]: 新增数据源类型时，复用 _import_executor 获取底层执行器
# 使用方式: executor, err = _import_executor(); executor._start_proc(...)
_executor_mod = None
_executor_err = None

def _import_executor():
    """懒加载 mysql_client 模块（兼容包模式和脚本模式）。"""
    global _executor_mod, _executor_err
    if _executor_mod is not None or _executor_err is not None:
        return _executor_mod, _executor_err

    # 从项目根导入 common.mysql_client（脚本模式经 import_from_root 自举路径）
    try:
        _executor_mod = import_from_root('common.mysql_client')
        return _executor_mod, None
    except ImportError as e:
        _executor_err = str(e)
        return None, _executor_err


# ============================================================
# affected rows 解析
# ============================================================
# mysql 客户端输出格式: "Query OK, 3 rows affected"
#                    或: "Records: 3  Duplicates: 0  Warnings: 0"
_AFFECTED_PATTERN_1 = re.compile(r'(\d+)\s+rows?\s+affected', re.IGNORECASE)
_AFFECTED_PATTERN_2 = re.compile(r'Records:\s+(\d+)', re.IGNORECASE)


# [EXTENSION]: 新增数据库客户端输出格式时，添加新的 _AFFECTED_PATTERN 正则
# 使用方式: 定义新的 _AFFECTED_PATTERN_N 并在 parse_affected_rows 中添加匹配逻辑
def parse_affected_rows(stdout: str, stderr: str) -> int:
    """从 mysql 客户端输出解析受影响行数。"""
    total = 0
    text = stdout + "\n" + stderr
    for m in _AFFECTED_PATTERN_1.finditer(text):
        try:
            total += int(m.group(1))
        except ValueError:
            pass
    if total == 0:
        for m in _AFFECTED_PATTERN_2.finditer(text):
            try:
                total += int(m.group(1))
            except ValueError:
                pass
    return total


# ============================================================
# 核心执行函数
# ============================================================
# SQL 准备与子进程执行（内部函数）
# ============================================================

def _prepare_sql_and_cmd(task, sql_content, use_transaction, verbose):
    """准备 SQL 和命令：字符集检测 + 事务包裹 + 命令构建。

    Returns:
        (cmd, sql_bytes) 或 None（加载失败时）
    """
    executor, import_err = _import_executor()
    if executor is None:
        return None, "无法加载 mysql_client: {}".format(import_err)

    charset = executor._get_task_charset(task)
    codec = executor._mysql_charset_to_codec(charset)

    final_sql = sql_content
    if use_transaction:
        stripped = final_sql.rstrip()
        if not stripped.endswith(";"):
            stripped += ";"
        final_sql = "START TRANSACTION;\n{}\nCOMMIT;\n".format(stripped)

    if verbose:
        preview = final_sql[:300] + ("..." if len(final_sql) > 300 else "")
        safe_print("[verbose] SQL 预览:\n{}".format(preview))

    cmd = executor.build_mysql_cmd(task, sql=None)
    if verbose:
        safe_print("[verbose] 命令: {} ... | stdin=SQL".format(" ".join(cmd)))

    return (executor, cmd, final_sql, codec), None


def _run_mysql_subprocess(executor, cmd, sql_bytes, timeout, verbose):
    """启动 mysql 子进程，返回 (ok, stdout_text, stderr_text, elapsed)。"""
    try:
        proc, timer, stderr_thread, stderr_buffer = executor._start_proc(
            cmd, timeout, stdin_data=sql_bytes)
    except Exception as exc:
        return False, "", str(exc), 0.0

    start_ts = time.time()
    try:
        stdout_bytes = proc.stdout.read()
        returncode, stderr_text = executor._finalize_mysql_proc(
            proc, timer, stderr_thread, stderr_buffer)
    except Exception as exc:
        executor._cleanup_on_exception(proc, "")
        return False, "", str(exc), 0.0

    elapsed = time.time() - start_ts
    stdout_text = decode_bytes(stdout_bytes).strip()
    return returncode == 0, stdout_text, stderr_text, elapsed


# ============================================================
# [EXTENSION]: 新增执行策略（如非事务模式、批量模式）时扩展此函数
# 使用方式: 新增参数控制执行行为，保持返回签名 (bool, int, int, str, bool)
def execute_sql_file(task: Dict[str, Any], sql_content: str,
                     file_name: str, timeout: int,
                     use_transaction: bool, verbose: bool = False
                     ) -> Tuple[bool, int, int, str, bool]:
    """执行单个 SQL 文件的内容。

    处理流程: DDL 检测 → 事务决策 → 字符集适配 → 子进程执行 → 结果解析

    Returns:
        (ok, stmt_count, affected_rows, error, rolled_back)
    """
    stmt_count = len(split_statements(sql_content))
    has_ddl = contains_ddl(sql_content)

    # DDL 语句强制禁用事务（MySQL DDL 隐式提交，事务无效）
    if has_ddl and use_transaction:
        safe_print("[i] 检测到 DDL 语句，DDL 隐式提交不可回滚，禁用事务包裹")
        use_transaction = False

    # 准备 SQL 和命令
    result, err = _prepare_sql_and_cmd(task, sql_content, use_transaction, verbose)
    if err:
        return False, stmt_count, 0, err, False
    executor, cmd, final_sql, codec = result

    # 执行子进程
    sql_bytes = final_sql.encode(codec)
    ok, stdout_text, stderr_text, elapsed = _run_mysql_subprocess(
        executor, cmd, sql_bytes, timeout, verbose)

    if not ok:
        error = stderr_text or "mysql 退出码"
        rolled_back = use_transaction  # 事务模式下失败即回滚
        return False, stmt_count, 0, error, rolled_back

    affected = parse_affected_rows(stdout_text, stderr_text)
    if verbose and stdout_text:
        safe_print("[verbose] stdout: {}".format(stdout_text[:200]))
    return True, stmt_count, affected, "", False


def write_audit_log(log_path: str, batch_id: str, idx: int, total: int,
                    file_name: str, risk_level: str, ok: bool,
                    stmt_count: int, affected_rows: int, elapsed: float,
                    error: str, skipped: bool, rolled_back: bool,
                    sql_preview: str) -> None:
    """追加写入审计日志（按天分段）。"""
    from datetime import datetime
    today = datetime.now().strftime("%Y-%m-%d")
    header = "==== {} SQL DML 审计日志 ====".format(today)

    need_header = True
    if os.path.exists(log_path):
        try:
            with open(log_path, "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 2048))
                need_header = header.encode("utf-8") not in f.read()
        except Exception:
            pass

    lines = []
    if need_header:
        lines.append("\n{}\n".format(header))

    status = "SKIPPED" if skipped else ("SUCCESS" if ok else "FAILED")
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines.append("[{}] batch={} [{}/{}] {} | {} | {} | stmts={} rows={} | {:.2f}s".format(
        timestamp, batch_id, idx, total, file_name, risk_level, status,
        stmt_count, affected_rows, elapsed))
    if error:
        lines.append("  error: {}".format(error[:300]))
    if rolled_back:
        lines.append("  事务已回滚，数据库状态 = 执行前")
    lines.append("  sql: {}".format(sql_preview[:200]))
    lines.append("-" * 40)

    try:
        with open(log_path, "a", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
    except Exception as exc:
        safe_print("[!] 审计日志写入失败: {}".format(exc))
