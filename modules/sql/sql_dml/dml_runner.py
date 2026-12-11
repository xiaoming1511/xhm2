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

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import time
from typing import Any, List, Tuple, cast

from common.importer import import_from_root, lazy_module
from common.text import decode_bytes
from common.utils import safe_print

# ============================================================
# 动态导入（兼容包模式 + 脚本/crontab 模式，评审 P2-8 样板收敛）
# ============================================================
_dml_safety_mod = lazy_module("dml_safety")


def _get_dml_safety() -> Any:
    """懒加载 dml_safety 模块（兼容脚本模式）。"""
    return _dml_safety_mod.load()


def contains_ddl(sql_content: str) -> bool:
    """检测 SQL 是否包含 DDL 语句。"""
    return bool(_get_dml_safety().contains_ddl(sql_content))


def has_implicit_commit(sql_content: str) -> bool:
    """检测是否含会让事务提前提交的语句（决定还能不能承诺回滚）。"""
    return bool(_get_dml_safety().has_implicit_commit(sql_content))


def split_statements(sql_content: str) -> list[str]:
    """切分 SQL 语句。"""
    return cast(List[str], _get_dml_safety().split_statements(sql_content))


# ============================================================
# 复用 execute_sql 模块的子进程管理
# ============================================================
# [EXTENSION]: 新增数据源类型时，复用 _import_executor 获取底层执行器
# 使用方式: executor, err = _import_executor(); executor._start_proc(...)
_executor_mod: Any = None
_executor_err: str | None = None


def _import_executor() -> tuple[Any, str | None]:
    """懒加载 mysql_client 模块（兼容包模式和脚本模式）。"""
    global _executor_mod, _executor_err
    if _executor_mod is not None or _executor_err is not None:
        return _executor_mod, _executor_err

    # 从项目根导入 common.mysql_client（脚本模式经 import_from_root 自举路径）
    try:
        _executor_mod = import_from_root("common.mysql_client")
        return _executor_mod, None
    except ImportError as e:
        _executor_err = str(e)
        return None, _executor_err


# ============================================================
# affected rows 解析
# ============================================================
# mysql 客户端输出格式: "Query OK, 3 rows affected"
#                    或: "Records: 3  Duplicates: 0  Warnings: 0"
_AFFECTED_PATTERN_1 = re.compile(r"(\d+)\s+rows?\s+affected", re.IGNORECASE)
_AFFECTED_PATTERN_2 = re.compile(r"Records:\s+(\d+)", re.IGNORECASE)


# [EXTENSION]: 新增数据库客户端输出格式时，添加新的 _AFFECTED_PATTERN 正则
# 使用方式: 定义新的 _AFFECTED_PATTERN_N 并在 parse_affected_rows 中添加匹配逻辑
def parse_affected_rows(stdout: str, stderr: str) -> int:
    """从 mysql 客户端输出解析受影响行数。

    OCR 批次二十七：按行决定格式——混合输出（如 INSERT 的 ``rows affected``
    + LOAD DATA 的 ``Records: N``）原先走「总数为 0 才用 Records: 兜底」，
    混合格式下 Records: 值被静默丢弃、审计日志少报。逐行累加互不吞并。
    """
    total = 0
    text = stdout + "\n" + stderr
    for line in text.splitlines():
        if _AFFECTED_PATTERN_2.search(line):
            # Records: N  Duplicates: ... 行（LOAD DATA），只按该格式计一次
            for m in _AFFECTED_PATTERN_2.finditer(line):
                with contextlib.suppress(ValueError):
                    total += int(m.group(1))
        else:
            for m in _AFFECTED_PATTERN_1.finditer(line):
                with contextlib.suppress(ValueError):
                    total += int(m.group(1))
    return total


# ============================================================
# 核心执行函数
# ============================================================
# SQL 准备与子进程执行（内部函数）
# ============================================================


def _prepare_sql_and_cmd(
    task: dict[str, Any],
    sql_content: str,
    use_transaction: bool,
    verbose: bool,
) -> tuple[tuple[Any, list[str], str, str] | None, str | None]:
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


def _run_mysql_subprocess(
    executor: Any, cmd: list[str], sql_bytes: bytes, timeout: int
) -> tuple[bool, str, str, float]:
    """启动 mysql 子进程，返回 (ok, stdout_text, stderr_text, elapsed)。

    OCR 批次二十七：删除从未被读取的 ``verbose`` 形参——所有 verbose 输出
    都发生在调用方/_prepare_sql_and_cmd，本函数并不打日志。
    """
    try:
        proc, timer, stderr_thread, stderr_buffer = executor._start_proc(
            cmd, timeout, stdin_data=sql_bytes
        )
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        LookupError,
        subprocess.SubprocessError,
    ) as exc:
        return False, "", str(exc), 0.0

    start_ts = time.time()
    try:
        stdout_bytes = proc.stdout.read()
        returncode, stderr_text = executor._finalize_mysql_proc(
            proc, timer, stderr_thread, stderr_buffer
        )
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        LookupError,
        subprocess.SubprocessError,
    ) as exc:
        executor._cleanup_on_exception(proc, "")
        return False, "", str(exc), 0.0

    elapsed = time.time() - start_ts
    stdout_text = decode_bytes(stdout_bytes).strip()
    return returncode == 0, stdout_text, stderr_text, elapsed


# ============================================================
# [EXTENSION]: 新增执行策略（如非事务模式、批量模式）时扩展此函数
# 使用方式: 新增参数控制执行行为，保持返回签名 (bool, int, int, str, bool)
def execute_sql_file(
    task: dict[str, Any],
    sql_content: str,
    file_name: str,
    timeout: int,
    use_transaction: bool,
    verbose: bool = False,
) -> tuple[bool, int, int, str, bool]:
    """执行单个 SQL 文件的内容。

    处理流程: DDL 检测 → 事务决策 → 字符集适配 → 子进程执行 → 结果解析

    Returns:
        (ok, stmt_count, affected_rows, error, rolled_back)
    """
    stmt_count = len(split_statements(sql_content))
    has_ddl = contains_ddl(sql_content)

    # DDL / 锁表 / 改 autocommit 等语句在 MySQL 中都是隐式提交：
    # 事务包裹对它们无效，继续包着只会在失败时谎报「已回滚」。
    if use_transaction and has_implicit_commit(sql_content):
        kind = (
            "DDL 语句" if has_ddl else "隐式提交语句（LOCK TABLES / SET autocommit / ANALYZE 等）"
        )
        safe_print(
            "[i] 检测到{}，MySQL 会隐式提交该语句之前的事务，"
            "故禁用事务包裹；本次失败**无法**整体回滚，请核对影响行数".format(kind)
        )
        use_transaction = False

    # 准备 SQL 和命令
    result, err = _prepare_sql_and_cmd(task, sql_content, use_transaction, verbose)
    if err:
        return False, stmt_count, 0, err, False
    executor, cmd, final_sql, codec = cast(Tuple[Any, List[str], str, str], result)

    # 执行子进程
    # OCR 批次八：encode 必须兜底——SQL 含目标编码表示不了的字符
    # （如 GBK 里没有的生僻字）时 UnicodeEncodeError 会裸抛，
    # 调用方拿不到 (ok, stmt_count, affected, error, rolled_back) 契约。
    try:
        sql_bytes = final_sql.encode(codec)
    except UnicodeEncodeError as exc:
        return (
            False,
            stmt_count,
            0,
            "SQL 含无法用 {} 编码的字符: {}".format(codec, exc),
            use_transaction,
        )
    ok, stdout_text, stderr_text, _elapsed = _run_mysql_subprocess(
        executor, cmd, sql_bytes, timeout
    )

    if not ok:
        error = stderr_text or "mysql 退出码"
        rolled_back = use_transaction  # 事务模式下失败即回滚
        return False, stmt_count, 0, error, rolled_back

    affected = parse_affected_rows(stdout_text, stderr_text)
    if verbose and stdout_text:
        safe_print("[verbose] stdout: {}".format(stdout_text[:200]))
    return True, stmt_count, affected, "", False


def write_audit_log(
    log_path: str,
    batch_id: str,
    idx: int,
    total: int,
    file_name: str,
    risk_level: str,
    ok: bool,
    stmt_count: int,
    affected_rows: int,
    elapsed: float,
    error: str,
    skipped: bool,
    rolled_back: bool,
    sql_preview: str,
) -> bool:
    """追加写入审计日志（按天分段，文件权限 0600）。

    Returns:
        True 表示已落盘；False 表示写入失败（调用方决定是否中止）

    为什么返回 bool：DML 是删改生产数据的操作，审计日志是唯一的留痕。原实现
    写失败只 ``safe_print`` 一句警告就继续，于是「执行了但没留痕」和「正常
    执行」在退出码上完全一样——事后追责时无法证明做过什么。

    权限 0600：日志含 SQL 预览（可能带业务数据），与 common/audit.py 的
    audit-*.jsonl 保持同一口径；原来走 umask 默认 0644，同机其他用户可读。
    """
    from datetime import datetime

    today = datetime.now().strftime("%Y-%m-%d")
    header = "==== {} SQL DML 审计日志 ====".format(today)

    need_header = True
    if os.path.exists(log_path):
        try:
            # OCR 批次二十七：表头存在性只看文件**头部**——原先读尾部 2KB，
            # 当天日志一旦超过 2KB，当天表头就不再出现在窗口里，导致每次
            # 追加前都重复写入表头，破坏「每天一个表头」的约定并撑爆文件。
            with open(log_path, "rb") as f:
                need_header = header.encode("utf-8") not in f.read(4096)
        except OSError:
            pass

    lines = []
    if need_header:
        lines.append("\n{}\n".format(header))

    status = "SKIPPED" if skipped else ("SUCCESS" if ok else "FAILED")
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines.append(
        "[{}] batch={} [{}/{}] {} | {} | {} | stmts={} rows={} | {:.2f}s".format(
            timestamp,
            batch_id,
            idx,
            total,
            file_name,
            risk_level,
            status,
            stmt_count,
            affected_rows,
            elapsed,
        )
    )
    if error:
        # OCR 批次二十七：压平换行——error/sql 预览里多行 INSERT/UPDATE 是
        # 常态，直接内插会破坏一行一条记录的审计格式，后续无法 grep/解析。
        lines.append("  error: {}".format(error[:300].replace("\r", " ").replace("\n", " ")))
    if rolled_back:
        lines.append("  事务已回滚，数据库状态 = 执行前")
    lines.append("  sql: {}".format(sql_preview[:200].replace("\r", " ").replace("\n", " ")))
    lines.append("-" * 40)

    try:
        with open(log_path, "a", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
        # OCR：0600 保证只对新文件成立；预存文件（umask 0644 或外部拷入）
        # 会保留宽松权限，SQL 预览对其他本地用户可读。无条件收紧。
        with contextlib.suppress(OSError):
            os.chmod(log_path, 0o600)
        return True
    except (OSError, ValueError) as exc:
        safe_print("[!] 审计日志写入失败: {}".format(exc))
        return False


def ensure_audit_writable(log_path: str) -> tuple[bool, str]:
    """执行前的审计可写性预检（fail-closed）。

    删改生产数据前先确认「这次操作能留下记录」。目录不可写、磁盘满、路径被
    改成只读挂载时，宁可不执行这批 DML，也不要留下无从追溯的变更。

    Returns:
        (是否可写, 失败原因)
    """
    try:
        parent = os.path.dirname(os.path.abspath(log_path))
        os.makedirs(parent, mode=0o700, exist_ok=True)
    except OSError as exc:
        return False, "审计目录不可创建: {}".format(exc)

    # OCR 批次二十七：log_path 已存在时必须是可写的**普通文件**——目录或
    # 其他非普通文件 os.access(W_OK) 同样可能通过（目录可写），而试写探针
    # 探的是 log_path+'.probe' 这个不同路径，预检会放行、真正的失败拖到
    # write_audit_log 才暴露（此时 DML 已执行并提交，fail-closed 失效）。
    if os.path.exists(log_path) and (
        not os.path.isfile(log_path) or not os.access(log_path, os.W_OK)
    ):
        return False, "审计日志不是可写普通文件: {}".format(log_path)
    if not os.path.exists(log_path) and not os.access(parent, os.W_OK):
        return False, "审计目录不可写: {}".format(parent)

    # 试探写入：os.access 在只读挂载/配额耗尽时不可靠
    probe = "{}.probe".format(log_path)
    try:
        with open(probe, "a", encoding="utf-8") as handle:
            handle.write("")
        os.unlink(probe)
    except OSError as exc:
        return False, "审计日志试写失败: {}".format(exc)
    return True, ""
