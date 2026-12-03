#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用户交互模块：进度可视化、高风险确认、verbose 输出。"""

from __future__ import annotations

import time
from typing import Any

from common.utils import safe_print


def print_header(
    total: int, file_dir: str, login_path: str, database: str, charset: str, transaction: bool
) -> None:
    """打印执行头信息。"""
    safe_print("=" * 60)
    safe_print("SQL DML 批量执行")
    safe_print("=" * 60)
    safe_print("[i] 文件目录: {}".format(file_dir))
    safe_print("[i] 文件数量: {}".format(total))
    safe_print(
        "[i] 数据库: login-path={}, database={}, charset={}".format(login_path, database, charset)
    )
    safe_print(
        "[i] 事务模式: {}".format(
            "DML 包裹事务 (遇错自动 ROLLBACK)" if transaction else "禁用事务（逐条 autocommit）"
        )
    )


def print_file_start(idx: int, total: int, file_name: str) -> None:
    """单文件处理开始。"""
    safe_print("")
    safe_print("-" * 60)
    safe_print("[{}/{}] 文件: {}".format(idx, total, file_name))


def print_step(step: str, status: str, detail: str = "") -> None:
    """打印单步状态。"""
    line = "[{}] {}".format(step, status)
    if detail:
        line += " | " + detail
    safe_print(line)


def print_verbose(content: str, verbose: bool) -> None:
    """verbose 模式输出详细内容。"""
    if not verbose:
        return
    safe_print("[verbose] {}".format(content))


# [EXTENSION]: 新增确认策略（如飞书审批、钉钉审批）时扩展此函数
# 使用方式: 添加新的确认渠道，返回 bool 表示是否继续执行
def confirm_high_risk(
    file_name: str, risk_hits: list[str], sql_preview: str, json_mode: bool
) -> bool:
    """高风险操作交互式确认。

    Args:
        file_name: 文件名
        risk_hits: 命中的风险规则描述列表
        sql_preview: SQL 预览（脱敏后前 200 字符）
        json_mode: JSON 模式（跳过交互，默认拒绝）

    Returns:
        True 表示用户确认执行
    """
    safe_print("")
    safe_print("[!] 高风险操作警告")
    safe_print("    文件: {}".format(file_name))
    safe_print("    风险: {}".format(", ".join(risk_hits)))
    safe_print("    SQL: {}...".format(sql_preview[:200]))

    if json_mode:
        safe_print("[!] JSON 模式跳过高风险操作（默认拒绝）")
        return False

    try:
        answer = input("[?] 确认执行？输入 YES 继续: ").strip()
    except (EOFError, OSError, RuntimeError):
        # OCR 批次二十七：cron/supervisor 下 stdin 关闭会抛 OSError，
        # pythonw/嵌入式环境 sys.stdin 为 None 会抛 RuntimeError——
        # 与 EOFError 一样按「非交互式 → 默认拒绝」处理，不再向上冒泡。
        safe_print("[!] 非交互式终端，默认拒绝")
        return False

    if answer != "YES":
        safe_print("[i] 用户取消执行")
        return False

    # 强制延迟 5 秒（避免误操作）
    safe_print("[i] 等待 5 秒后执行...")
    time.sleep(5)
    return True


def print_result(
    idx: int,
    total: int,
    file_name: str,
    ok: bool,
    stmt_count: int,
    affected_rows: int,
    elapsed: float,
    error: str = "",
    skipped: bool = False,
    rolled_back: bool = False,
) -> None:
    """打印单文件执行结果。"""
    if skipped:
        status = "SKIPPED"
        detail = error or "跳过"
    elif ok:
        status = "OK"
        detail = "{} stmts | {} rows | {:.2f}s".format(stmt_count, affected_rows, elapsed)
    else:
        status = "FAILED"
        detail = "{} stmts | {:.2f}s".format(stmt_count, elapsed)
        if rolled_back:
            detail += " | 已回滚"
        if error:
            detail += " | " + error[:120]
    # OCR 批次二十七：结果行带上序号与文件名——批量执行（尤其交错输出/
    # --stop-on-error 场景）下原先的 `[结果] OK/FAILED ...` 无法区分归属
    # 文件，idx/total/file_name 三个死参数也一并生效。
    safe_print("[结果] [{}/{}] {} | {} | {}".format(idx, total, file_name, status, detail))


def print_summary(
    total: int,
    success: int,
    failed: int,
    skipped: int,
    elapsed: float,
    failed_list: list[dict[str, Any]],
    skipped_list: list[dict[str, Any]],
    log_path: str,
) -> None:
    """打印总结报告。"""
    safe_print("")
    safe_print("=" * 60)
    safe_print("执行总结")
    safe_print("=" * 60)
    safe_print("总文件数: {}".format(total))
    safe_print("成功: {}".format(success))
    safe_print("失败: {}".format(failed))
    safe_print("跳过: {}".format(skipped))
    safe_print("总耗时: {:.2f}s".format(elapsed))

    if failed_list:
        safe_print("")
        safe_print("失败清单:")
        for item in failed_list:
            rolled = " | 已回滚" if item.get("rolled_back") else ""
            safe_print(
                "  [{}/{}] {}: {}{}".format(
                    item["idx"], item["total"], item["file"], item["error"], rolled
                )
            )

    if skipped_list:
        safe_print("")
        safe_print("跳过清单:")
        for item in skipped_list:
            safe_print(
                "  [{}/{}] {}: {}".format(item["idx"], item["total"], item["file"], item["reason"])
            )

    safe_print("")
    safe_print("审计日志: {}".format(log_path))
