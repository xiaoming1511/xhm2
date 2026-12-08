#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""execute_sql.py - SQL 批量执行入口。

通过 mysql --login-path 或 clickhouse-client 连接数据库，流式导出查询结果到文件。
支持任务级超时、并行执行、SQL 安全校验、输出路径白名单、进程锁和定时调度。

用法:
    python3 execute_sql.py <配置文件路径> [--json] [--auto-hint] [--date YYYY-MM-DD]

安全限制详见 print_usage_guide()。
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Any, Tuple, cast


def _bootstrap_repo_root() -> str:
    """把本文件所属仓库根放到 sys.path 首位（脚本模式防加载到其它副本）。

    背景：``cd modules/sql/execute_sql && python3 execute_sql.py`` 时，脚本目录
    在 sys.path 里，但仓库根不在——``common`` / ``modules`` 会按 PYTHONPATH 解析。
    若机器上同时存在 /projects/xhm（旧）与 /projects/xhm2（新），就会新脚本配旧
    模块，报 ``cannot import name 'MAX_TASKS' from .../xhm/.../config.py`` 这类
    看起来「代码缺失」实则「加载错副本」的错误。

    这里向上找同时含 ``common/`` 与 ``modules/`` 的目录作为仓库根并前置，
    保证脚本模式只用自己这一份代码；找不到时退回固定的相对层级。

    Returns:
        仓库根绝对路径
    """
    here = os.path.dirname(os.path.abspath(__file__))
    current = here
    for _ in range(5):
        if os.path.isdir(os.path.join(current, "common")) and os.path.isdir(
            os.path.join(current, "modules")
        ):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return os.path.dirname(os.path.dirname(os.path.dirname(here)))


def _prepare_sys_path() -> None:
    """确保「本模块目录 + 仓库根」位于 sys.path 最前（顺序：根在前）。"""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (here, _bootstrap_repo_root()):
        while path in sys.path:
            sys.path.remove(path)
        sys.path.insert(0, path)


_prepare_sys_path()

from common.clickhouse_client import run_ch_streaming  # noqa: E402  (sys.path 就绪后再导入)
from common.config_path import resolve_config_path as resolve_config_path_shared  # noqa: E402  (sys.path 就绪后再导入)
from common.importer import import_sibling  # noqa: E402  (sys.path 就绪后再导入)
from common.mysql_client import (  # noqa: E402  (sys.path 就绪后再导入)
    get_db_semaphore,
    run_mysql_streaming,
    run_mysql_streaming_multi,
    run_mysqldump,
)
from common.output import create_formatter  # noqa: E402  (sys.path 就绪后再导入)
from common.utils import (  # noqa: E402  (sys.path 就绪后再导入)
    FileOperationError,
    ValidationError,
    format_timestamp,
    install_signal_handlers,
    read_text_auto,
    safe_main,
    safe_print,
)

# 任务类型注册表：新增 type 只需登记 execute 回调，本文件的分派代码不用改
from modules.sql.execute_sql.task_types import (  # noqa: E402  (sys.path 就绪后再导入)
    available_task_types,
    get_task_type,
)

# ================================================
# 动态导入模块（统一处理脚本模式和包模式，评审 P2-8 样板收敛）
# ================================================

# 导入任务准备模块
try:
    task_preparer = import_sibling("task_preparer")
    _validate_task = task_preparer._validate_task
    _render_task_values = task_preparer._render_task_values
    _build_task_label = task_preparer._build_task_label
    _log_task_to_file = task_preparer._log_task_to_file
    _check_task_enabled = task_preparer._check_task_enabled
    _inject_hint = task_preparer._inject_hint
    _report_task_result = task_preparer._report_task_result
    _prepare_dump = task_preparer._prepare_dump
    _prepare_task = task_preparer._prepare_task
    _to_int_setting = task_preparer.to_int_setting
except Exception as e:
    safe_print("[!] 导入 task_preparer 失败: {}".format(e))
    raise

# 导入定时调度模块
try:
    task_scheduler = import_sibling("task_scheduler")
    should_run_task = task_scheduler.should_run_task
    mark_tasks_run = task_scheduler.mark_tasks_run
except Exception as e:
    safe_print("[!] 导入 task_scheduler 失败: {}".format(e))
    raise

from common.file_lock import acquire_lock  # noqa: E402  (sys.path 就绪后再导入)

# 使用指南文本（配置校验失败时输出）
_USAGE_GUIDE = """
============================================================
[配置校验失败] 请参考以下 JSON 规范进行修正:
------------------------------------------------------------
配置文件定位（与其他需要配置文件的命令统一，见 common/config_path.py）:
  - 裸文件名（如 gongdan.json）: 先在执行时所在目录找，缺失再回退
    「模块目录 → 仓库根」，命中即用、不额外提示
  - 不写参数: 直接报错（不猜默认文件，避免误跑仓库自带的任务配置）
  - 带目录部分（/abs/x.json、./a/x.json）: 按给定路径解析，不存在直接报错
------------------------------------------------------------
方式 A: 任务列表 (推荐)
[{"enabled":true,
  "sql":"SELECT * FROM table WHERE time>='{month_first_day} 00:00:00'",
  "output_path":"/path/monthly_{today}.txt","hint":"/*+ leading(b) use_nl(a) */"}]

方式 B: 单个对象
{"enabled":true,
 "sql":"SELECT * FROM table","output_path":"/path/a.txt"}

方式 C: mysqldump 表数据备份
{"type":"dump","tables":["t1","t2"],
 "output_path":"/path/backup_{today}.sql"}
dump: tables 为空导出整库; dump_options 可选(默认 --single-transaction --no-tablespaces)

方式 D: ClickHouse 查询
{"type":"clickhouse",
 "sql":"SELECT * FROM events WHERE date='{today}'",
 "output_path":"/path/events_{today}.txt","cron_minutes":5}

方式 E: 多条语句（sqls）
MySQL（select，默认类型）——逐条执行，结果依次写入同一文件:
{"sqls":["SELECT * FROM a WHERE d='{today}'",
         "SELECT * FROM b WHERE d='{today}'"],
 "output_path":"/path/merged_{today}.txt","separator":"|","cron_minutes":5}
ClickHouse——拼成 multiquery，由 clickhouse-client 顺序执行:
{"type":"clickhouse",
 "sqls":["SELECT * FROM a WHERE d='{today}'","SELECT * FROM b WHERE d='{today}'"],
 "output_path":"/path/merged_{today}.csv","separator":",","cron_minutes":5}
  sqls: select / clickhouse 均支持；每条仍是单条 SELECT，逐条安全校验，
        任一条不通过则整体拒绝；执行时按顺序写入同一输出文件，
        全部成功才落盘（中途失败保留原文件）
clickhouse: host/port/user/password 默认从 framework.yaml 读取，可在任务中覆盖

可选字段:
  login_path - MySQL login-path; 默认从 sql.default_login_path 读取
  database   - 数据库名; 默认从 sql.default_database 或 clickhouse.default_database 读取
  enabled - true启用(默认)/false禁用
  type    - select(默认) / dump / clickhouse（类型清单见 task_types 注册表，
            新增类型只需 register_task_type 登记，本文件与 task_preparer 都不用改）
  sqls    - 多条 SQL(数组)，select / clickhouse 均支持；与 sql 二选一，同时存在以 sqls 为准
  charset - 连接/数据字符集，默认utf8mb4；GBK库需设置"gbk"避免排序规则冲突
  hint    - SQL优化hint(select 类型，MySQL 专用)
  separator - 列分隔符默认"|"(select/clickhouse 类型)
  timeout - 单任务超时(秒)，默认7200；0=永不超时
  cron_minutes - 任务执行间隔(分钟)，如 5 表示每 5 分钟执行一次；0=每次执行
  _comment - 任务备注

安全限制:
  - 仅允许 SELECT，禁止多语句注入/INTO OUTFILE/LOAD_FILE 等
  - SQL 函数黑名单: sql.disallow_functions
  - ClickHouse 函数黑名单: clickhouse.disallow_functions
  - output_path 必须在 sql.allowed_output_dirs 白名单目录下
  - 路径遍历(../)和符号链接攻击将被拒绝
  - 任务数量上限: sql.max_tasks(默认100)
  - dump类型: 表名校验(仅字母/数字/下划线)
  - SQL字面量脱敏后写入running.txt
输出与日志:
  - running.txt 追加记录任务详情，按天分段
============================================================
"""


def print_usage_guide() -> None:
    """输出使用指南（任务类型清单从注册表实时取）。"""
    safe_print(_USAGE_GUIDE)
    safe_print("当前可用任务类型:")
    for item in available_task_types():
        safe_print("  - {}".format(item))


# 配置文件定位统一走 common.config_path（与 check-files / alert 同一口径）：
#   带目录部分 → 按给定路径；裸文件名 → 当前目录 → 模块目录 → 仓库根；
#   不给 → 报错（不猜默认文件，避免 `xhm sql` 手滑跑到仓库自带的生产任务配置）
_EXECUTE_SQL_USAGE = (
    "python3 execute_sql.py <配置文件路径> [--json] [--auto-hint] [--date YYYY-MM-DD]"
)


def resolve_config_path(raw: str | None) -> str:
    """解析任务配置文件路径（规则见 ``common.config_path``）。

    Args:
        raw: 命令行给出的路径，``None`` 或空串表示未指定（将报错）

    Returns:
        配置文件绝对路径

    Raises:
        FileOperationError: 指定路径不存在，或裸文件名在所有目录都找不到
        ValidationError: 未指定配置文件
    """
    resolved = resolve_config_path_shared(
        raw,
        module_file=__file__,
        label="任务配置文件",
        usage=_EXECUTE_SQL_USAGE,
        required=True,
    )
    return cast(str, resolved)


def get_dynamic_params(target_date: str | None = None) -> dict[str, str]:
    """get dynamic params.

    Args:
        target_date: 指定查询日期（YYYY-MM-DD），默认为今天。
    """
    real_now = datetime.now()
    if target_date:
        try:
            now = datetime.strptime(target_date, "%Y-%m-%d")
        except ValueError:
            safe_print("警告: 日期格式错误（应为 YYYY-MM-DD），将使用今天")
            now = real_now
    else:
        now = real_now
    month_first = now.replace(day=1)
    tomorrow = now + timedelta(days=1)
    return {
        "today": now.strftime("%Y-%m-%d"),
        "tomorrow": tomorrow.strftime("%Y-%m-%d"),
        "month_first_day": month_first.strftime("%Y-%m-%d"),
        # 带时分（到分钟）的执行时刻，用于输出文件名防覆盖，不受 --date 影响
        "now": real_now.strftime("%Y-%m-%d_%H%M"),
    }


@safe_main
def main() -> None:
    """main"""
    # 安装信号处理器，确保 Ctrl+C 时清理子进程并优雅退出
    install_signal_handlers()

    json_mode = "--json" in sys.argv
    auto_hint = "--auto-hint" in sys.argv
    target_date = None

    args = []
    i = 1
    while i < len(sys.argv):
        arg = sys.argv[i]
        if arg == "--json":
            json_mode = True
        elif arg == "--auto-hint":
            auto_hint = True
        elif arg == "--date":
            # OCR 批次二十七：--date 缺值或未知/拼错的旗标（如 --jsno）原先被
            # 静默吞掉或塞进 args 当配置文件路径，用户只看到「任务配置文件不存在」
            # 或运行用了今天的日期。显式报错，给出用法。
            if i + 1 >= len(sys.argv):
                raise ValidationError(
                    "--date 需要 YYYY-MM-DD 参数（用法: {}）".format(_EXECUTE_SQL_USAGE)
                )
            target_date = sys.argv[i + 1]
            i += 1
        elif arg.startswith("-"):
            raise ValidationError("未知参数: {}（用法: {}）".format(arg, _EXECUTE_SQL_USAGE))
        else:
            args.append(arg)
        i += 1

    fmt = create_formatter(json_mode=json_mode, command="sql")

    # 配置文件解析：裸文件名回退（当前目录 → 模块目录 → 仓库根），命中即用
    # 不写参数直接报错（详见 common/config_path.py）
    config_path = resolve_config_path(args[0] if args else None)
    run_mysql_export(config_path, fmt, auto_hint=auto_hint, target_date=target_date)


def _load_tasks(file_path: str) -> list[dict[str, Any]]:
    """加载任务配置"""
    target_file = os.path.abspath(file_path)
    if not os.path.exists(target_file):
        raise FileOperationError("找不到指定的文件", path=target_file)

    try:
        content = read_text_auto(target_file)
    except Exception as e:
        raise FileOperationError("无法识别文件编码", path=file_path, detail=str(e)) from e

    try:
        data = json.loads(content)
        if isinstance(data, dict):
            safe_print("提示: 检测到单个对象配置，已自动转换为任务列表。")
            return [data]
        elif isinstance(data, list):
            return data
        else:
            raise FileOperationError("JSON 根节点必须是对象或列表")
    except (json.JSONDecodeError, ValueError) as exc:
        safe_print("解析失败: 文件 {} 格式非法。".format(file_path))
        safe_print("错误细节: {}".format(exc))
        print_usage_guide()
        return []


def _check_cron_skip(
    config_path: str, task_key: str, cron_minutes: int, label: str
) -> dict[str, Any] | None:
    """检查定时调度，返回跳过结果或 None。"""
    if config_path and not should_run_task(config_path, task_key, int(cron_minutes)):
        safe_print("[i] {} 未到执行间隔（cron_minutes={}），跳过".format(label, cron_minutes))
        return {
            "ok": True,
            "skipped": True,
            "label": label,
            "rows": 0,
            "elapsed": 0,
            "start": "",
            "end": "",
            "output_path": "",
            "stderr": "",
        }
    return None


def _execute_task_by_type(
    task_type: str, task: dict[str, Any], prepared: dict[str, Any], label: str, semaphore
) -> tuple[bool, int, str]:
    """按任务类型分派执行（类型表见 task_types 注册表）。"""
    sem_ctx = semaphore if semaphore is not None else contextlib.nullcontext()
    with sem_ctx:
        spec = get_task_type(task_type)
        return cast(Tuple[bool, int, str], spec.execute(task, prepared, label))


def _execute_dump(
    task: dict[str, Any], prepared: dict[str, Any], label: str
) -> tuple[bool, int, str]:
    """dump 类型：调用 mysqldump。"""
    return cast(
        Tuple[bool, int, str],
        run_mysqldump(task, prepared["output_path"], prepared["timeout"], label),
    )


def _execute_clickhouse(
    task: dict[str, Any], prepared: dict[str, Any], label: str
) -> tuple[bool, int, str]:
    """clickhouse 类型：走 ClickHouse 流式查询。"""
    return cast(
        Tuple[bool, int, str],
        run_ch_streaming(
            task,
            prepared["final_sql"],
            prepared["output_path"],
            prepared["separator"],
            prepared["timeout"],
            label,
        ),
    )


def _execute_sqls(
    task: dict[str, Any], prepared: dict[str, Any], label: str
) -> tuple[bool, int, str]:
    """默认类型（sql/sqls）：单条直跑，多条逐条追加写同一文件。"""
    statements = prepared.get("statements") or [prepared["final_sql"]]
    if len(statements) > 1:
        return cast(
            Tuple[bool, int, str],
            run_mysql_streaming_multi(
                task,
                statements,
                prepared["output_path"],
                prepared["separator"],
                prepared["timeout"],
                label,
            ),
        )
    return cast(
        Tuple[bool, int, str],
        run_mysql_streaming(
            task,
            statements[0],
            prepared["output_path"],
            prepared["separator"],
            prepared["timeout"],
            label,
        ),
    )


def _process_task(
    index: int,
    task: dict[str, Any],
    time_params: dict[str, str],
    auto_hint: bool = False,
    semaphore=None,
    config_path: str | None = None,
) -> dict[str, Any]:
    """执行一个 SQL 导出任务。

    Returns:
        包含执行结果的字典：ok/rows/elapsed/start/end/label/output_path/stderr/skipped。
    """
    label = _build_task_label(index, task)
    # OCR 批次二十七：_comment 配成 null/数字时原写法直接 AttributeError，
    # 且发生在 _prepare_task 校验之前，报错变成 worker 线程的「执行异常」。
    # 与 _build_task_label 的容错口径对齐，非字符串一律转空串处理。
    task_key = str(task.get("_comment") or "").strip() or "task_{}".format(index + 1)

    # 定时调度检查（非法值告警后按 0 处理，避免单任务模式下报「未知异常」）
    cron_minutes = _to_int_setting(task.get("cron_minutes"), 0, "cron_minutes", label)
    skip_result = _check_cron_skip(config_path or "", task_key, cron_minutes, label)
    if skip_result:
        return skip_result

    # 准备阶段（含 auto-hint 的元数据查询）同样会建立 DB 连接，
    # 必须与导出阶段共用同一个信号量，否则 sql.max_db_connections 形同虚设（评审 P2-11）
    sem_ctx = semaphore if semaphore is not None else contextlib.nullcontext()
    with sem_ctx:
        prepared = _prepare_task(index, task, time_params, auto_hint)
    if prepared is None:
        return {
            "ok": False,
            "label": label,
            "rows": 0,
            "elapsed": 0,
            "start": "",
            "end": "",
            "output_path": "",
            "stderr": "校验失败",
        }
    if prepared.get("skipped"):
        return {
            "ok": True,
            "skipped": True,
            "label": label,
            "rows": 0,
            "elapsed": 0,
            "start": "",
            "end": "",
            "output_path": "",
            "stderr": "",
        }

    start_ts = time.time()
    start_str = format_timestamp("%Y-%m-%d %H:%M:%S", datetime.fromtimestamp(start_ts))
    ok, rows, stderr = _execute_task_by_type(
        task.get("type", "select"), task, prepared, label, semaphore
    )
    end_ts = time.time()
    end_str = format_timestamp("%Y-%m-%d %H:%M:%S", datetime.fromtimestamp(end_ts))
    elapsed = end_ts - start_ts

    _report_task_result(
        ok, rows, stderr, label, start_str, end_str, elapsed, prepared["output_path"]
    )
    _log_task_to_file(
        label,
        start_str,
        end_str,
        elapsed,
        ok,
        rows,
        prepared["sql_masked"],
        prepared["output_path"],
        stderr,
    )

    # last_run 由调用方在全部任务结束后批量写一次（见 _run_*_tasks），
    # 避免每个成功任务都读改写状态文件。
    return {
        "ok": ok,
        "task_key": task_key,
        "label": label,
        "rows": rows,
        "elapsed": elapsed,
        "start": start_str,
        "end": end_str,
        "output_path": prepared["output_path"],
        "stderr": stderr,
    }


def _build_result_entry(task_num: int, result: dict[str, Any]) -> dict[str, Any]:
    """构建 JSON 输出的任务结果条目，包含运行时间信息。"""
    entry = {
        "task": task_num,
        "status": "skipped"
        if result.get("skipped")
        else ("completed" if result["ok"] else "failed"),
        "label": result.get("label", ""),
        "start_time": result.get("start", ""),
        "end_time": result.get("end", ""),
        "elapsed_sec": round(result.get("elapsed", 0), 2),
        "rows": result.get("rows", 0),
    }
    if result.get("output_path"):
        entry["output_path"] = result["output_path"]
    if result.get("stderr"):
        entry["error"] = result["stderr"]
    return entry


def _run_single_task(
    task: dict[str, Any], time_params: dict[str, str], auto_hint: bool, semaphore, config_path: str
) -> tuple[list[dict], list[int]]:
    """执行单个任务，返回 (results, failed_indices)。"""
    result = _process_task(
        0, task, time_params, auto_hint=auto_hint, semaphore=semaphore, config_path=config_path
    )
    if config_path and result["ok"] and not result.get("skipped") and result.get("task_key"):
        mark_tasks_run(config_path, [result["task_key"]])
    results = [_build_result_entry(1, result)]
    failed = [] if result["ok"] else [1]
    return results, failed


def _run_parallel_tasks(
    tasks: list[dict[str, Any]],
    time_params: dict[str, str],
    auto_hint: bool,
    semaphore,
    max_workers: int,
    config_path: str,
) -> tuple[list[dict], list[int]]:
    """并行执行多个任务，返回 (results, failed_indices)。"""
    results: list[dict] = []
    failed_indices: list[int] = []
    successful_keys: list[str] = []
    safe_print("[i] 共 {} 个任务，并行执行（max_workers={}）".format(len(tasks), max_workers))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(
                _process_task, idx, task, time_params, auto_hint, semaphore, config_path
            ): idx
            for idx, task in enumerate(tasks)
        }
        for future in as_completed(futures):
            idx = futures[future]
            try:
                result = future.result()
                results.append(_build_result_entry(idx + 1, result))
                if not result["ok"]:
                    failed_indices.append(idx + 1)
                elif not result.get("skipped") and result.get("task_key"):
                    successful_keys.append(result["task_key"])
            except Exception as exc:
                safe_print("[!] 任务 #{} 执行异常: {}".format(idx + 1, exc))
                results.append(
                    {
                        "task": idx + 1,
                        "status": "failed",
                        "label": "",
                        "start_time": "",
                        "error": str(exc),
                    }
                )
                failed_indices.append(idx + 1)
    # 全部任务结束后一次性写状态文件：100 个成功任务只产生 1 次 JSON 读写。
    # 失败/跳过的任务不写 last_run，语义与逐任务写入时一致。
    if config_path and successful_keys:
        mark_tasks_run(config_path, successful_keys)
    # OCR 批次二十七：as_completed 完成序 ≠ 配置任务序，JSON 里的 tasks 数组
    # 原先与任务序号错位，按位置映射任务的消费方会张冠李戴。循环结束后
    # 统一按任务号排序，并给异常条目补齐 label/start_time 字段保持对称。
    results.sort(key=lambda entry: entry.get("task", 0))
    return results, failed_indices


def _guard_export_run(lock_file, file_path, max_workers, target_date) -> tuple:
    """执行前守卫检查：锁/任务加载/任务数上限（run_mysql_export 辅助）。

    OCR 批次二十七：删除从未使用的 ``fmt`` 形参（本函数所有输出走
    safe_print / 抛 ValidationError，并不经由 formatter）。

    Returns:
        (tasks, time_params, semaphore)

    Raises:
        ValidationError: 拿不到锁 / 任务为空 / 任务数超限 —— 三条都是「没有
            导出任何数据」，必须以非零退出码上报，不能静默 return
    """
    if lock_file is None:
        raise ValidationError(
            "无法获取锁，中止执行。请等待其他进程完成或手动清理锁文件"
            "（退出码非 0，避免 cron 把「没跑」当成「跑成功」）"
        )
    tasks = _load_tasks(file_path)
    if not tasks:
        raise ValidationError("任务配置为空（{}），未导出任何数据".format(file_path))
    from modules.sql.execute_sql.config import MAX_TASKS

    max_tasks = int(MAX_TASKS)
    if max_tasks > 0 and len(tasks) > max_tasks:
        raise ValidationError(
            "任务数量 {} 超过上限 {}，拒绝执行（可在 framework.yaml 调整 sql.max_tasks）".format(
                len(tasks), max_tasks
            )
        )
    time_params = get_dynamic_params(target_date)
    return tasks, time_params, get_db_semaphore(max_workers)


def run_mysql_export(
    file_path: str,
    fmt=None,
    max_workers: int | None = None,
    auto_hint: bool = False,
    target_date: str | None = None,
) -> None:
    """执行 MySQL 导出：加载任务、并行导出并输出结果。"""
    if fmt is None:
        fmt = create_formatter()
    if max_workers is None:
        from common.config import PARALLEL_WORKERS

        max_workers = int(PARALLEL_WORKERS)
    max_workers = max(1, max_workers)

    lock_file = acquire_lock(file_path, lock_prefix="execute_sql_")
    # OCR 批次二十七：删除「guarded is None 则静默 return」的不可达分支——
    # _guard_export_run 要么返回 3 元组、要么抛 ValidationError（其 docstring
    # 已明确），静默 return 会让 cron 把「什么都没导出」当成成功，恰是该
    # 守卫刻意移除的失效路径。
    tasks, time_params, semaphore = _guard_export_run(
        lock_file, file_path, max_workers, target_date
    )

    if auto_hint:
        safe_print("[i] 自动优化模式已启用，将分析 SQL 并查询表元数据")

    if target_date:
        safe_print("[i] 查询日期: {} ~ {}".format(time_params["today"], time_params["tomorrow"]))

    if len(tasks) == 1:
        results, failed_indices = _run_single_task(
            tasks[0], time_params, auto_hint, semaphore, file_path
        )
    else:
        results, failed_indices = _run_parallel_tasks(
            tasks, time_params, auto_hint, semaphore, max_workers, file_path
        )

    # 失败任务先登记，再输出结果：原来只 sys.exit(2)，JSON 里却是
    # success:true / code:0 —— 只看 JSON 的消费方（如管道里的 jq）会判定成功。
    if failed_indices:
        fmt.add_error(
            "{} 个任务失败: #{}".format(
                len(failed_indices), ", #".join(str(i) for i in failed_indices)
            ),
            code=2,
        )
    fmt.success("SQL 导出完成", data={"tasks": results, "file": file_path})
    fmt.output_result()

    if failed_indices:
        safe_print("[!] 失败任务清单: #{}".format(", #".join(str(i) for i in failed_indices)))
        safe_print("[!] 共 {} 个任务失败".format(len(failed_indices)))
        sys.exit(2)


if __name__ == "__main__":
    main()


# ============================================================
# cli.py 唯一路由自注册（评审 #2）：import 时注册；
# 脚本模式（python3 xxx.py）运行时由 __main__ guard 跳过
# ============================================================
if __name__ != "__main__":
    from common.entrypoint import register_module_entry

    register_module_entry("sql-execute")
