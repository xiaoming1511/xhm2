#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQL DML 批量执行入口。

无需配置文件，接收 SQL 文件或目录，并提供风险校验、dry-run、事务、
遇错中止和 JSON 输出；完整参数以 ``--help`` 为准。
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import uuid
from typing import Any, NamedTuple, cast

from common.file_lock import acquire_lock, release_lock

# [EXTENSION]: 新增 SQL 数据源（如 PostgreSQL、Oracle）时，
# 参考本模块结构创建新的 sql_xxx/ 模块，复用 _get_dml_safety/_get_dml_runner 模式
# ============================================================
# 动态导入（兼容包模式 + 脚本/crontab 模式，评审 P2-8 样板收敛）
# ============================================================
from common.importer import lazy_module
from common.output import create_formatter
from common.text import read_text_auto
from common.utils import ValidationError, safe_main, safe_print

_dml_safety_mod = lazy_module("dml_safety")
_dml_runner_mod = lazy_module("dml_runner")
_dml_ui_mod = lazy_module("dml_ui")


def _get_dml_safety() -> Any:
    """懒加载 dml_safety 模块。"""
    return _dml_safety_mod.load()


def _get_dml_runner() -> Any:
    """懒加载 dml_runner 模块。"""
    return _dml_runner_mod.load()


def _get_dml_ui() -> Any:
    """懒加载 dml_ui 模块。"""
    return _dml_ui_mod.load()


def _get_risk_high() -> str:
    """惰性读取高风险级别常量（兼容脚本模式，评审 P2-14，避免重复定义漂移）。"""
    return cast(str, _get_dml_safety().RISK_HIGH)


def ensure_audit_writable(log_path: str) -> Any:
    """执行前确认审计日志可写（fail-closed，见 dml_runner.ensure_audit_writable）。"""
    return _get_dml_runner().ensure_audit_writable(log_path)


# 便捷引用（保持调用处代码简洁）
def validate_file_integrity(content: str, file_name: str) -> Any:
    """validate file integrity

    Args:
        content (Any): content 参数
        file_name (Any): file_name 参数
    """
    return _get_dml_safety().validate_file_integrity(content, file_name)


def validate_syntax(task: dict[str, Any], content: str, timeout: int = 30) -> Any:
    """validate syntax

    Args:
        task (Any): task 参数
        content (Any): content 参数
        timeout (Any, optional): 默认值 30
    """
    return _get_dml_safety().validate_syntax(task, content, timeout)


def classify_risk(content: str) -> Any:
    """classify risk

    Args:
        content (Any): content 参数
    """
    return _get_dml_safety().classify_risk(content)


def contains_ddl(content: str) -> Any:
    """contains ddl

    Args:
        content (Any): content 参数
    """
    return _get_dml_safety().contains_ddl(content)


def split_statements(content: str) -> Any:
    """split statements

    Args:
        content (Any): content 参数
    """
    return _get_dml_safety().split_statements(content)


def execute_sql_file(
    task: dict[str, Any],
    sql_content: str,
    file_name: str,
    timeout: int,
    use_transaction: bool,
    verbose: bool = False,
) -> Any:
    """execute sql file

    Args:
        task (Any): task 参数
        sql_content (Any): sql_content 参数
        file_name (Any): file_name 参数
        timeout (Any): timeout 参数
        use_transaction (Any): use_transaction 参数
        verbose (Any, optional): 默认值 False
    """
    return _get_dml_runner().execute_sql_file(
        task, sql_content, file_name, timeout, use_transaction, verbose
    )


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
) -> Any:
    """write audit log

    Args:
        log_path (Any): log_path 参数
        batch_id (Any): batch_id 参数
        idx (Any): idx 参数
        total (Any): total 参数
        file_name (Any): file_name 参数
        risk_level (Any): risk_level 参数
        ok (Any): ok 参数
        stmt_count (Any): stmt_count 参数
        affected_rows (Any): affected_rows 参数
        elapsed (Any): elapsed 参数
        error (Any): error 参数
        skipped (Any): skipped 参数
        rolled_back (Any): rolled_back 参数
        sql_preview (Any): sql_preview 参数
    """
    return _get_dml_runner().write_audit_log(
        log_path,
        batch_id,
        idx,
        total,
        file_name,
        risk_level,
        ok,
        stmt_count,
        affected_rows,
        elapsed,
        error,
        skipped,
        rolled_back,
        sql_preview,
    )


def print_header(*args: Any, **kwargs: Any) -> Any:
    """print header"""
    return _get_dml_ui().print_header(*args, **kwargs)


def print_file_start(*args: Any, **kwargs: Any) -> Any:
    """print file start"""
    return _get_dml_ui().print_file_start(*args, **kwargs)


def print_step(*args: Any, **kwargs: Any) -> Any:
    """print step"""
    return _get_dml_ui().print_step(*args, **kwargs)


def print_verbose(*args: Any, **kwargs: Any) -> Any:
    """print verbose"""
    return _get_dml_ui().print_verbose(*args, **kwargs)


def confirm_high_risk(*args: Any, **kwargs: Any) -> Any:
    """confirm high risk"""
    return _get_dml_ui().confirm_high_risk(*args, **kwargs)


def print_result(*args: Any, **kwargs: Any) -> Any:
    """print result"""
    return _get_dml_ui().print_result(*args, **kwargs)


def print_summary(*args: Any, **kwargs: Any) -> Any:
    """print summary"""
    return _get_dml_ui().print_summary(*args, **kwargs)


def collect_sql_files(args: argparse.Namespace) -> list[str]:
    """收集 SQL 文件列表，按文件名排序。"""
    files: list[str] = []
    seen: set[str] = set()
    for path in args.paths:
        # OCR 批次八：规范化 + 去重——同一路径传两次、或目录与目录内文件
        # 混传时，同一 DML 文件会被重复执行（对生产数据是双重变更）。
        if os.path.isdir(path):
            for name in sorted(os.listdir(path)):
                if name.lower().endswith(".sql"):
                    candidate = os.path.abspath(os.path.join(path, name))
                    if candidate not in seen:
                        seen.add(candidate)
                        files.append(candidate)
        elif os.path.isfile(path):
            candidate = os.path.abspath(path)
            if candidate not in seen:
                seen.add(candidate)
                files.append(candidate)
        else:
            raise ValidationError("路径不存在: {}".format(path))
    return files


def parse_args() -> argparse.Namespace:
    """解析命令行参数。"""
    parser = argparse.ArgumentParser(
        description="SQL DML 批量执行（无需配置文件）",
        add_help=False,
    )
    parser.add_argument("paths", nargs="+", help="SQL 文件或目录路径")
    parser.add_argument("--login-path", required=True, help="mysql --login-path（必填）")
    parser.add_argument("--database", required=True, help="目标数据库（必填）")
    parser.add_argument("--charset", default="utf8mb4", help="连接字符集（默认 utf8mb4）")
    parser.add_argument("--timeout", type=int, default=1800, help="单文件执行超时秒数（默认 1800）")
    parser.add_argument("--dry-run", action="store_true", help="仅校验不执行")
    parser.add_argument("--verbose", action="store_true", help="显示详细输出")
    parser.add_argument("--stop-on-error", action="store_true", help="遇错中止（默认继续）")
    parser.add_argument(
        "--no-transaction", action="store_true", help="禁用事务包裹（默认 DML 文件包裹事务）"
    )
    parser.add_argument(
        "--allow-ddl",
        action="store_true",
        help="显式允许 DDL（CREATE/DROP/ALTER 等默认拒绝，评审 P1-11）",
    )
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    parser.add_argument("-h", "--help", action="help", help="显示帮助")
    return parser.parse_args()


# [EXTENSION]: 新增处理步骤（如 SQL 审批流、备份前置检查）时在 process_one_file 中添加
# 使用方式: 在流程中插入新步骤，保持步骤编号和返回字典结构
def _init_result(idx: int, total: int, file_name: str) -> dict[str, Any]:
    """初始化结果字典。"""
    return {
        "idx": idx,
        "total": total,
        "file": file_name,
        "status": "skipped",
        "error": "",
        "rolled_back": False,
        "stmts": 0,
        "rows": 0,
        "elapsed": 0.0,
    }


def _read_and_validate(
    file_path: str, log_path: str, batch_id: str, idx: int, total: int, file_name: str
) -> tuple[dict[str, Any], str]:
    """读取 SQL 文件并校验完整性。

    Returns:
        (result, content) — 校验失败时 content 为空字符串，result 含错误信息
    """
    try:
        content = read_text_auto(file_path)
    except (OSError, ValueError) as exc:
        print_step("校验", "失败", "读取文件异常: {}".format(exc))
        result = _init_result(idx, total, file_name)
        result["status"] = "failed"
        result["error"] = "读取失败: {}".format(exc)
        write_audit_log(
            log_path,
            batch_id,
            idx,
            total,
            file_name,
            "UNKNOWN",
            False,
            0,
            0,
            0.0,
            result["error"],
            True,
            False,
            "",
        )
        return result, ""

    ok, reason = validate_file_integrity(content, file_name)
    if not ok:
        print_step("校验", "失败", reason)
        result = _init_result(idx, total, file_name)
        result["status"] = "failed"
        result["error"] = reason
        write_audit_log(
            log_path,
            batch_id,
            idx,
            total,
            file_name,
            "UNKNOWN",
            False,
            0,
            0,
            0.0,
            reason,
            True,
            False,
            content[:200],
        )
        return result, ""

    print_step("校验", "OK", reason)
    return {}, content


class _ExecutionContext(NamedTuple):
    """Carry immutable metadata through one SQL file execution."""

    task: dict[str, Any]
    args: Any
    batch_id: str
    log_path: str
    idx: int
    total: int
    file_name: str


def _validate_sql_syntax(
    content: str, risk_level: str, result: dict[str, Any], context: _ExecutionContext
) -> bool:
    """Validate SQL syntax and audit a rejected statement."""
    syntax_ok, syntax_err = validate_syntax(context.task, content, timeout=30)
    if syntax_ok:
        print_step("语法", "OK", syntax_err if syntax_err != "OK" else "")
        return True
    print_step("语法", "失败", syntax_err)
    result["error"] = "语法错误: {}".format(syntax_err)
    write_audit_log(
        context.log_path,
        context.batch_id,
        context.idx,
        context.total,
        context.file_name,
        risk_level,
        False,
        0,
        0,
        0.0,
        result["error"],
        True,
        False,
        content[:200],
    )
    return False


def _handle_execution_skip(
    content: str,
    risk_level: str,
    risk_hits: list[str],
    result: dict[str, Any],
    context: _ExecutionContext,
) -> bool:
    """Handle dry-run and rejected high-risk operations before execution."""
    if context.args.dry_run:
        print_step("dry-run", "跳过执行", "仅校验")
        result.update(status="skipped", error="dry-run")
        write_audit_log(
            context.log_path,
            context.batch_id,
            context.idx,
            context.total,
            context.file_name,
            risk_level,
            True,
            len(split_statements(content)),
            0,
            0.0,
            "dry-run",
            True,
            False,
            content[:200],
        )
        return True
    if risk_level != _get_risk_high():
        return False
    preview = content.strip().split("\n")[0] if content.strip() else ""
    if confirm_high_risk(context.file_name, risk_hits, preview, context.args.json):
        return False
    print_step("确认", "取消", "用户拒绝执行高风险操作")
    result["error"] = "用户取消"
    write_audit_log(
        context.log_path,
        context.batch_id,
        context.idx,
        context.total,
        context.file_name,
        risk_level,
        False,
        0,
        0,
        0.0,
        "用户取消",
        True,
        False,
        content[:200],
    )
    return True


def _run_sql_content(
    content: str, risk_level: str, result: dict[str, Any], context: _ExecutionContext
) -> dict[str, Any]:
    """Execute validated SQL and write the final audit record."""
    use_transaction = not context.args.no_transaction
    print_step("执行", "启动", "事务: {}".format("是" if use_transaction else "否"))
    start_ts = time.time()
    ok, stmt_count, affected, error, rolled_back = execute_sql_file(
        context.task,
        content,
        context.file_name,
        context.args.timeout,
        use_transaction,
        context.args.verbose,
    )
    elapsed = time.time() - start_ts
    result.update(
        stmts=stmt_count,
        rows=affected,
        elapsed=elapsed,
        rolled_back=rolled_back,
        status="success" if ok else "failed",
        error=error,
    )
    print_result(
        context.idx,
        context.total,
        context.file_name,
        ok,
        stmt_count,
        affected,
        elapsed,
        error=error,
        rolled_back=rolled_back,
    )
    write_audit_log(
        context.log_path,
        context.batch_id,
        context.idx,
        context.total,
        context.file_name,
        risk_level,
        ok,
        stmt_count,
        affected,
        elapsed,
        error,
        False,
        rolled_back,
        content[:200],
    )
    return result


def _execute_sql_content(
    content: str,
    file_name: str,
    task: dict[str, Any],
    args: argparse.Namespace,
    batch_id: str,
    log_path: str,
    idx: int,
    total: int,
) -> dict[str, Any]:
    """执行 SQL 内容（风险→语法→dry-run→确认→执行→审计）。

    Returns:
        结果字典
    """
    context = _ExecutionContext(task, args, batch_id, log_path, idx, total, file_name)
    result = _init_result(idx, total, file_name)
    risk_level, risk_hits = classify_risk(content)
    print_step("风险", risk_level, ", ".join(risk_hits) if risk_hits else "无")

    # 评审 P1-11：DDL 一律硬拦截，除非显式 --allow-ddl
    # （contains_ddl 曾未被调用，DDL 以 MEDIUM 静默放行；此处接入真实链路）
    if contains_ddl(content) and not context.args.allow_ddl:
        print_step("DDL", "拒绝", "含 DDL 语句，需显式 --allow-ddl 确认")
        result.update(status="failed", error="DDL 未授权: 需要 --allow-ddl")
        write_audit_log(
            context.log_path,
            context.batch_id,
            context.idx,
            context.total,
            context.file_name,
            "DDL",
            False,
            0,
            0,
            0.0,
            "DDL 未授权: 需要 --allow-ddl",
            True,
            False,
            content[:200],
        )
        return result

    if not _validate_sql_syntax(content, risk_level, result, context):
        return result
    if _handle_execution_skip(content, risk_level, risk_hits, result, context):
        return result
    return _run_sql_content(content, risk_level, result, context)


def process_one_file(
    idx: int,
    total: int,
    file_path: str,
    args: argparse.Namespace,
    task: dict[str, Any],
    batch_id: str,
    log_path: str,
) -> dict[str, Any]:
    """处理单个 SQL 文件。

    Returns:
        结果字典 {idx, file, status, error, rolled_back, stmts, rows, elapsed}
    """
    file_name = os.path.basename(file_path)
    print_file_start(idx, total, file_name)

    # 1-2. 读取文件 + 完整性校验
    err_result, content = _read_and_validate(file_path, log_path, batch_id, idx, total, file_name)
    if err_result:
        return err_result

    # 3-7. 风险 → 语法 → dry-run → 确认 → 执行 → 审计
    return _execute_sql_content(content, file_name, task, args, batch_id, log_path, idx, total)


def _process_files(
    files: list[str], args: Any, task: dict[str, Any], batch_id: str, log_path: str, lock_file: str
) -> tuple[list[dict[str, Any]], float]:
    """Process SQL files sequentially and always release the process lock."""
    results: list[dict[str, Any]] = []
    total_start = time.time()
    try:
        for idx, file_path in enumerate(files, start=1):
            result = process_one_file(idx, len(files), file_path, args, task, batch_id, log_path)
            results.append(result)
            if args.stop_on_error and result["status"] == "failed":
                safe_print("[!] --stop-on-error 已触发，中止后续文件")
                break
    finally:
        release_lock(lock_file)
        safe_print("[i] 进程锁已释放")
    return results, time.time() - total_start


def _output_summary(
    results: list[dict[str, Any]], elapsed: float, log_path: str, batch_id: str, args: Any, fmt: Any
) -> None:
    """Write text and optional JSON summaries for a SQL DML batch."""
    counts = {
        status: sum(1 for result in results if result["status"] == status)
        for status in ("success", "failed", "skipped")
    }
    failed_list = [result for result in results if result["status"] == "failed"]
    skipped_list = [
        {
            "idx": result["idx"],
            "total": result["total"],
            "file": result["file"],
            "reason": result["error"],
        }
        for result in results
        if result["status"] == "skipped"
    ]
    print_summary(
        len(results),
        counts["success"],
        counts["failed"],
        counts["skipped"],
        elapsed,
        failed_list,
        skipped_list,
        log_path,
    )
    # 有失败项必须非零退出：原实现无论成败都走 fmt.success() 且丢弃
    # output_result() 返回值，于是「10 个文件里 3 个执行失败」与「全部成功」
    # 对 cron / 流水线完全一致 —— DML 改的是生产数据，不能静默。
    if counts["failed"]:
        fmt.add_error("{} 个 SQL 文件执行失败".format(counts["failed"]))
    if args.json:
        fmt.success(
            "SQL DML 执行完成",
            data={
                "batch_id": batch_id,
                "total": len(results),
                **counts,
                "elapsed_sec": round(elapsed, 2),
                "results": results,
            },
        )
        exit_code = fmt.output_result()
    else:
        exit_code = 1 if counts["failed"] else 0
    if exit_code:
        sys.exit(exit_code)


@safe_main
def main() -> None:
    """主入口。"""
    args = parse_args()
    fmt = create_formatter(json_mode=args.json, command="sql_dml")

    # 收集 SQL 文件
    files = collect_sql_files(args)
    if not files:
        raise ValidationError("未找到 SQL 文件")

    # 进程锁（OCR 批次二十七：以审计日志所在目录为锁资源）——原实现按
    # args.paths[0] 的 realpath 加锁，但审计日志按第一个采集文件的目录
    # 落盘：`dir/` 与 `dir/a.sql` 两次调用会拿到不同的锁却写同一个
    # sql_dml.log，可能并发执行同一 DML 文件。锁与共享资源对齐。
    lock_resource = os.path.dirname(os.path.abspath(files[0]))
    lock_file = acquire_lock(lock_resource, lock_prefix="sql_dml_")
    if lock_file is None:
        raise ValidationError("无法获取进程锁，另一进程正在执行")

    # 任务字典（传给 execute_sql 模块的函数）
    task = {
        "login_path": args.login_path,
        "database": args.database,
        "charset": args.charset,
    }

    # 审计日志路径（与第一个 SQL 文件同目录）
    # OCR 批次二十七：删除不可达的 else os.getcwd() 分支——files 上面已
    # 校验非空（否则已 raise ValidationError），保留死分支会掩盖真实 bug。
    log_dir = os.path.dirname(os.path.abspath(files[0]))
    log_path = os.path.join(log_dir, "sql_dml.log")
    batch_id = uuid.uuid4().hex[:12]

    # 执行前预检审计可写（fail-closed）：DML 会删改生产数据，审计日志是唯一
    # 留痕。原来写失败只打一句警告就继续，等于允许「无记录地改数据」。
    audit_ok, audit_err = ensure_audit_writable(log_path)
    if not audit_ok:
        raise ValidationError(
            "审计日志不可用，已拒绝执行（不做无留痕的数据变更）: {}。"
            "请检查目录权限/磁盘空间，或把 SQL 文件移到可写目录再执行。".format(audit_err)
        )

    print_header(
        len(files),
        args.paths[0],
        args.login_path,
        args.database,
        args.charset,
        not args.no_transaction,
    )
    safe_print("[i] 进程锁: {}".format(lock_file))
    safe_print("[i] 审计日志: {}".format(log_path))
    safe_print("[i] 批次 ID: {}".format(batch_id))

    results, total_elapsed = _process_files(files, args, task, batch_id, log_path, lock_file)
    _output_summary(results, total_elapsed, log_path, batch_id, args, fmt)


if __name__ == "__main__":
    main()
