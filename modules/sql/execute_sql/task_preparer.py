#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQL 任务准备模块。

负责任务加载、校验、参数渲染、hint 注入、安全检查、路径白名单验证。
"""

from __future__ import annotations

import os
import re

# 确保当前目录在 sys.path 中（解决脚本模式下的导入问题）。
# 先去重再前置：本目录已可能被 execute_sql._prepare_sys_path 插入过，
# 无脑 insert 会留下多份副本，长驻进程里 sys.path 越来越长，
# 模块查找要逐条比对（也把仓库根挤到后面，脚本模式反而更容易命中旧副本）。
import sys
from datetime import datetime
from typing import Any, cast

_HERE = os.path.dirname(os.path.abspath(__file__))
while _HERE in sys.path:
    sys.path.remove(_HERE)
sys.path.insert(0, _HERE)

from common.importer import import_sibling, lazy_module  # noqa: E402  (sys.path 就绪后再导入)
from common.path_validator import validate_path_whitelist  # noqa: E402  (sys.path 就绪后再导入)
from common.utils import ensure_dir, safe_print, write_text  # noqa: E402  (sys.path 就绪后再导入)

# 任务类型注册表：新增 type 只需登记，_validate_task/_prepare_task 都不用改
from modules.sql.execute_sql.task_types import get_task_type  # noqa: E402  (sys.path 就绪后再导入)

# ================================================
# 动态导入模块（统一处理脚本模式和包模式，评审 P2-8 样板收敛）
# ================================================

# 导入 sql_safety 模块
try:
    sql_safety = import_sibling("sql_safety")
    mask_sql = sql_safety.mask_sql
    validate_sql_safety = sql_safety.validate_sql_safety
    validate_sql_functions = sql_safety.validate_sql_functions
    validate_table_names = sql_safety.validate_table_names
    validate_database_name = sql_safety.validate_database_name
    apply_hint = sql_safety.apply_hint
    validate_ch_functions = sql_safety.validate_ch_functions
except (ImportError, AttributeError) as e:
    safe_print("[!] 导入 sql_safety 失败: {}".format(e))
    raise

# 导入 hint_analyzer 模块（延迟导入，在需要时使用）
_hint_analyzer_module = lazy_module("hint_analyzer")


def to_int_setting(value: Any, default: int, field: str, label: str) -> int:
    """把配置里的数值项转成 int，非法值告警后回退默认值（评审 P3-⑫）。

    原实现直接 ``int(task.get("timeout", DEFAULT))``：配置写成 ``"abc"`` / ``[]``
    时抛 ValueError，单任务模式下只报「未知异常」，看不出是哪个字段坏了。

    Args:
        value: 配置原值（None / "" 视为未配置）
        default: 默认值
        field: 字段名（用于错误定位）
        label: 任务标签

    Returns:
        转换后的整数；非法值返回 default
    """
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        safe_print(
            "[!] {} 配置项 '{}' 不是合法整数: {!r}，按默认值 {} 处理".format(
                label, field, value, default
            )
        )
        return default


def _get_hint_analyzer() -> Any:
    """延迟加载 hint_analyzer 模块，避免不必要的导入"""
    return _hint_analyzer_module.load()


def _validate_task(index: int, task: dict[str, Any]) -> bool:
    """Validate required task keys.

    login_path / database 可从 framework.yaml 默认值获取，非必填。
    查询类任务须提供 sql（单条）或 sqls（多条，select/clickhouse 均支持）其一。
    """
    task_type = task.get("type", "select")
    required_keys = ["output_path"]
    missing_keys = [key for key in required_keys if key not in task]
    # 「要不要 sql/sqls」由任务类型声明（requires_sql），不再写死 != "dump"
    if get_task_type(task_type).requires_sql and "sql" not in task and "sqls" not in task:
        missing_keys.append("sql|sqls")
    output_path = task.get("output_path")
    if "output_path" in task and not (isinstance(output_path, str) and output_path.strip()):
        # 评审 P3-16：原实现只查 key 是否存在，值写成 list/dict/空串时
        # 会在后面的 .format / realpath 处抛 TypeError，报错完全指不到字段。
        safe_print(
            "解析失败: 任务 #{} 的 output_path 必须是非空字符串（当前: {!r}）".format(
                index + 1, output_path
            )
        )
        return False
    sqls = task.get("sqls")
    if sqls is not None and not isinstance(sqls, (list, tuple, str)):
        safe_print("解析失败: 任务 #{} 的 sqls 必须是字符串或字符串数组".format(index + 1))
        return False
    if missing_keys:
        safe_print("解析失败: 任务 #{} 缺少必要参数: {}".format(index + 1, missing_keys))
        return False
    return True


# 只匹配「已知形状」的占位符：{today} / {tomorrow} / {month_first_day} / {now}
_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")


def _apply_placeholders(text: str, time_params: dict[str, str], index: int, field: str) -> str:
    """只替换**已知**占位符，其余花括号原样保留（评审 P2-2）。

    为什么不直接用 ``str.format``：它会把 SQL 里任何 ``{}`` 当格式说明符，
    合法 SQL 因此直接抛异常 ——
    ``{p:String}``（ClickHouse 参数化）→ KeyError（被吞，静默下发花括号）；
    ``replaceAll(s,'}','')`` 或 JSON 路径里的 ``}`` → ValueError: Single '}'
    encountered；``{0}`` → IndexError。单任务模式下这些异常一路冒到
    ``safe_main``，整批导出中断且报错里没有任务号。

    这里改为「按名字替换已知键」，未知的 ``{xxx}`` 与所有孤立花括号都保持
    原文，行为可预期。注意：不再支持用 ``{{ }}`` 转义出字面花括号 ——
    全仓配置里没有这种写法，SQL 里的花括号直接写即可。

    Args:
        text: 原始 SQL / 路径模板
        time_params: 时间占位符字典
        index: 任务下标（错误定位用）
        field: 字段名，如 "sql" / "output_path"

    Returns:
        替换后的文本
    """
    unknown: list[str] = []

    def _sub(match: "re.Match[str]") -> str:
        """单个占位符替换。"""
        name = match.group(1)
        if name in time_params:
            return str(time_params[name])
        if name not in unknown:
            unknown.append(name)
        return match.group(0)

    rendered = _PLACEHOLDER_RE.sub(_sub, text)
    if unknown:
        safe_print(
            "警告: 任务 #{} 的 {} 含未定义占位符 {}，已按原样执行".format(
                index + 1, field, sorted(unknown)
            )
        )
    return rendered


def _render_sql_statements(
    index: int, task: dict[str, Any], time_params: dict[str, str]
) -> list[str]:
    """渲染任务 SQL 为「语句列表」。

    支持两种写法（两者同时存在时以 sqls 为准）：
      - "sql":  单条语句字符串；
      - "sqls": 语句数组，select 与 clickhouse 均支持；每条仍按单条语句处理。

    注意：sqls 只要**存在**（即使空数组/空串）即以 sqls 为准——空列表会渲染出
    空语句集，随后被「未解析到任何有效 SQL 语句」拒绝，绝不静默回退到 sql 字段
    （评审 P3-④：原 `if task.get("sqls")` 真值判断会让 `"sqls": []` 静默跑 sql）。
    """
    if task.get("sqls") is not None:
        raw_list = task["sqls"]
        if isinstance(raw_list, str):
            raw_list = [raw_list]
        rendered = [_apply_placeholders(str(stmt), time_params, index, "sqls") for stmt in raw_list]
    else:
        rendered = [_apply_placeholders(str(task.get("sql", "")), time_params, index, "sql")]
    return [stmt for stmt in rendered if stmt.strip()]


def _join_statements(statements: list[str]) -> str:
    """将语句列表拼接为 multiquery 串（';\\n' 分隔，去掉各段首尾分号）。

    clickhouse-client 的 --multiquery 按顺序执行各语句，结果连续写入同一
    输出流；不带尾分号可避免与「多语句注入」检测发生无谓冲突。
    """
    return ";\n".join(stmt.strip().rstrip(";").strip() for stmt in statements)


def _render_output_path(index: int, task: dict[str, Any], time_params: dict[str, str]) -> str:
    """渲染输出路径中的动态占位符，并把相对路径按仓库根展开。

    任务配置里的 output_path 不再写死 /projects/xhm 这类部署名：相对路径
    由这里统一展开到当前仓库根，两套并行部署各写各的目录。
    """
    rendered = _apply_placeholders(str(task["output_path"]), time_params, index, "output_path")
    if not os.path.isabs(rendered) and not rendered.startswith(("/", "\\")):
        from common.paths import get_repo_root

        rendered = os.path.join(get_repo_root(), rendered)
    return rendered


def _render_task_values(
    index: int, task: dict[str, Any], time_params: dict[str, str]
) -> tuple[str, str]:
    """Render dynamic placeholders in SQL and output path.

    SQL 侧：sql 单条 / sqls 多条；多条按 ';\\n' 拼接为 multiquery 串。
    """
    final_sql = _join_statements(_render_sql_statements(index, task, time_params))
    return final_sql, _render_output_path(index, task, time_params)


def _build_task_label(index: int, task: dict[str, Any]) -> str:
    """构建任务标签（含备注，若存在）。"""
    label = "任务 #{}".format(index + 1)
    comment = task.get("_comment", "")
    if comment:
        label += " ({})".format(comment)
    return label


def _log_task_to_file(
    label: str,
    start_str: str,
    end_str: str,
    elapsed: float,
    ok: bool,
    rows: int,
    sql_masked: str,
    output_path: str,
    stderr: str,
) -> None:
    """将任务执行记录追加写入 running.txt，按天分段。"""
    log_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "running.txt")
    today = datetime.now().strftime("%Y-%m-%d")
    header_tag = "{} 执行日志".format(today)

    need_header = True
    if os.path.exists(log_path):
        try:
            with open(log_path, "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 2048))
                need_header = header_tag.encode("utf-8") not in f.read()
        except OSError:
            pass

    lines = []
    if need_header:
        lines.append(
            "\n========================================\n{}\n========================================\n".format(
                header_tag
            )
        )
    status = "成功" if ok else "失败"
    lines.append(
        "[{}] 开始: {} | 结束: {} | 耗时: {:.2f}s | 状态: {} | 行数: {}\n".format(
            label, start_str, end_str, elapsed, status, rows
        )
    )
    lines.append("  SQL(脱敏): {}\n  输出: {}\n".format(sql_masked, output_path))
    if stderr:
        lines.append("  错误: {}\n".format(stderr))
    lines.append("-" * 40 + "\n")
    write_text(log_path, "".join(lines), append=True)


def _check_task_enabled(index: int, task: dict[str, Any]) -> bool:
    """检查任务是否启用。返回 True=禁用(跳过视为成功)，False=启用。"""
    if task.get("enabled", True):
        return False
    label = _build_task_label(index, task)
    safe_print("[i] {} 已禁用（enabled=false），跳过执行".format(label))
    return True


def _sql_has_optimizer_hint(sql: str) -> bool:
    """SQL 的 SELECT 附近是否已带 optimizer hint（/*+ ... */）。"""
    return re.search(r"/\*\+", sql[:120]) is not None


def _inject_hint(
    final_sql: str, task: dict[str, Any], auto_hint: bool, hint: str, label: str
) -> str:
    """注入优化 hint 到 SQL（auto_hint 优先，未注入时回退到配置 hint）。

    OCR 批次五：注入是否发生以「文本真的变了」为准，并以「SQL 是否已含
    optimizer hint」防重复——原来的 ``startswith("select /*+")`` 只对
    SELECT 开头的语句有效，注释 / WITH / 括号开头时既判不了重复、
    又会打出「已注入」的假日志。
    """
    if auto_hint:
        # 使用动态导入获取 hint_analyzer 模块
        hint_analyzer = _get_hint_analyzer()
        final_sql, _reason = hint_analyzer.auto_optimize(task, final_sql)
        if hint and not _sql_has_optimizer_hint(final_sql):
            candidate = apply_hint(final_sql, hint)
            if candidate != final_sql:
                final_sql = candidate
                safe_print("[i] 已注入配置 hint: {}".format(hint))
    elif hint and not _sql_has_optimizer_hint(final_sql):
        candidate = apply_hint(final_sql, hint)
        if candidate != final_sql:
            final_sql = candidate
            safe_print("[i] 已注入优化 hint: {}".format(hint))
        else:
            safe_print("[i] 配置 hint 未注入（语句非 SELECT 开头）")
    elif hint:
        safe_print("[i] 配置 hint 未注入（SQL 已含 optimizer hint）")
    return final_sql


def _report_task_result(
    ok: bool,
    rows: int,
    stderr: str,
    label: str,
    start_str: str,
    end_str: str,
    elapsed: float,
    output_path: str,
) -> None:
    """报告任务执行结果到控制台，显示开始/结束时间和耗时。"""
    if not ok:
        safe_print("[!] 执行错误 ({}): {}".format(label, stderr))
        return
    if rows == 0:
        safe_print("[!] 警告: {} 查询返回 0 行，已覆盖原文件 {}".format(label, output_path))
    safe_print(
        "[i] {} 开始: {} 结束: {} 耗时: {:.2f}s 写入: {} 行".format(
            label, start_str, end_str, elapsed, rows
        )
    )
    safe_print("[+] {} 结果保存至 {}".format(label, output_path))


def _finish_select_prepare(
    final_sql: str, final_output_path: str, separator: str, timeout: int, label: str
) -> dict[str, Any] | None:
    """SELECT 任务准备的公共尾部处理：路径白名单、LIMIT 提示、返回结果。

    Notes:
        [EXTENSION]: 新增数据源类型时，实现差异化准备逻辑（渲染、超时配置、
        数据源特定校验）后调用本函数完成公共尾处理。
        SQL 安全校验已由调用方在 hint 注入之前完成（评审 M3），
        本函数不再重复校验，避免"先执行（元数据查询）后校验"。

    Args:
        final_sql: 渲染后的 SQL 语句
        final_output_path: 渲染后的输出路径
        separator: 列分隔符
        timeout: 超时秒数
        label: 日志标签

    Returns:
        准备好的任务信息 dict，或 None（路径校验失败）
    """
    from modules.sql.execute_sql.config import ALLOWED_OUTPUT_DIRS

    allowed_dirs = list(ALLOWED_OUTPUT_DIRS or [])
    if not validate_path_whitelist(final_output_path, allowed_dirs, label):
        return None
    resolved_path = os.path.realpath(final_output_path)

    sql_masked = mask_sql(final_sql)
    sql_text = final_sql.strip().lower()
    if sql_text.startswith("select") and " limit " not in sql_text:
        safe_print("[i] 提示: {} SELECT 未使用 LIMIT，结果集可能较大".format(label))

    output_dir = os.path.dirname(resolved_path)
    if output_dir:
        ensure_dir(output_dir)

    return {
        "final_sql": final_sql,
        "output_path": resolved_path,
        "separator": separator,
        "timeout": timeout,
        "label": label,
        "sql_masked": sql_masked,
    }


def _validate_dump_tables(task: dict[str, Any], label: str) -> list[str] | tuple[str, ...] | None:
    """规范化并校验 dump 任务的 tables（必须为字符串数组）。

    Returns:
        规范化后的表名列表/元组；配置非法或表名校验失败返回 None。
    """
    # OCR 批次二十七：tables 先规范化并强制校验为字符串数组——裸字符串
    # "t1,t2" 会被逐字符迭代（validate_table_names 按元素正则匹配、
    # ", ".join("t1") 得到 "t, 1"），int/None 元素则直接抛 TypeError 且
    # 报错里没有任务号。配置写错时在准备阶段给出明确错误。
    raw_tables: Any = task.get("tables") or []
    tables: Any = [raw_tables] if isinstance(raw_tables, str) else raw_tables
    if not isinstance(tables, (list, tuple)) or not all(isinstance(t, str) for t in tables):
        safe_print(
            "[!] {} 配置错误: tables 必须是字符串数组（当前: {!r}）".format(
                label, task.get("tables")
            )
        )
        return None
    if not validate_table_names(cast(list[str], tables), label):
        return None
    return cast(list[str] | tuple[str, ...], tables)


def _validate_dump_output_path(final_output_path: str, label: str) -> str | None:
    """校验 dump 输出路径白名单；通过时返回 realpath，否则返回 None。"""
    from modules.sql.execute_sql.config import ALLOWED_OUTPUT_DIRS

    allowed_dirs = list(ALLOWED_OUTPUT_DIRS or [])
    if not validate_path_whitelist(final_output_path, allowed_dirs, label):
        return None
    return os.path.realpath(final_output_path)


def _prepare_dump(
    index: int,
    task: dict[str, Any],
    time_params: dict[str, str],
    label: str,
    auto_hint: bool = False,
) -> dict[str, Any] | None:
    """准备 dump 任务：校验表名、输出路径。"""
    _, final_output_path = _render_task_values(index, task, time_params)
    tables = _validate_dump_tables(task, label)
    if tables is None:
        return None
    # 库名会作为位置参数传给 mysqldump，必须先于执行校验（评审 P1-2）
    if not validate_database_name(task.get("database") or "", label):
        return None
    resolved_path = _validate_dump_output_path(final_output_path, label)
    if resolved_path is None:
        return None
    from modules.sql.execute_sql.config import DEFAULT_DATABASE, DEFAULT_TIMEOUT

    timeout = to_int_setting(task.get("timeout"), DEFAULT_TIMEOUT, "timeout", label)
    dump_desc = "mysqldump {}: {}".format(
        task.get("database") or DEFAULT_DATABASE, ", ".join(tables) if tables else "ALL TABLES"
    )
    output_dir = os.path.dirname(resolved_path)
    if output_dir:
        ensure_dir(output_dir)
    return {
        "type": "dump",
        "output_path": resolved_path,
        "timeout": timeout,
        "label": label,
        "sql_masked": dump_desc,
    }


def _prepare_clickhouse(
    index: int,
    task: dict[str, Any],
    time_params: dict[str, str],
    label: str,
    auto_hint: bool = False,
) -> dict[str, Any] | None:
    """准备 ClickHouse 任务：校验、渲染、安全检查。

    ClickHouse 使用 UTF-8 编码，无需 charset 探测；不注入 MySQL hint。
    支持 sql（单条）与 sqls（多条）：sqls 的每条各自通过安全校验后，以 ';\\n'
    拼接为 multiquery 串，交由 clickhouse-client --multiquery 顺序执行，结果
    连续写入同一个输出文件（run_ch_streaming 已内置临时文件 + 原子替换）。

    Notes:
        SQL 安全校验前移到 hint 分析之前（评审 M3：先校验后执行，
        阻止未校验 SQL 触发任何元数据查询/执行）。
        sqls 逐条校验（每条仍是单条 SELECT），**安全规则不放松**；
        任一条不通过则整体拒绝，不会执行任何语句。
    """
    statements = _render_sql_statements(index, task, time_params)
    final_output_path = _render_output_path(index, task, time_params)
    separator = task.get("separator", "|")
    from modules.sql.execute_sql.config import CLICKHOUSE_DEFAULT_TIMEOUT

    timeout = to_int_setting(task.get("timeout"), CLICKHOUSE_DEFAULT_TIMEOUT, "timeout", label)
    safe_print("正在处理{}...".format(label))
    safe_print("[i] 数据源: ClickHouse")
    if len(statements) > 1:
        safe_print("[i] 多语句模式: {} 条语句顺序写入同一输出文件".format(len(statements)))
    if timeout and timeout > 0:
        safe_print("[i] 超时设置: {} 秒（0=永不超时）".format(timeout))
    else:
        safe_print("[i] 超时设置: 永不超时")

    if not statements:
        safe_print("[!] {} 安全拒绝: 未解析到任何有效 SQL 语句".format(label))
        return None

    # 逐条校验：sql（1 条）与 sqls（N 条）走完全相同的单语句安全规则
    for seq, stmt in enumerate(statements, 1):
        stmt_label = label if len(statements) == 1 else "{} 语句#{}".format(label, seq)
        if not validate_sql_safety(stmt, stmt_label):
            return None
        if not validate_ch_functions(stmt, stmt_label):
            return None

    final_sql = _join_statements(statements)
    return _finish_select_prepare(final_sql, final_output_path, separator, timeout, label)


def _prepare_task(
    index: int, task: dict[str, Any], time_params: dict[str, str], auto_hint: bool
) -> dict[str, Any] | None:
    """准备任务：校验后按任务类型分派（类型表见 task_types 注册表）。

    Returns:
        准备好的任务信息 dict，或 None（校验失败），或 {"skipped": True, ...}（禁用）。
    """
    label = _build_task_label(index, task)
    if _check_task_enabled(index, task):
        return {"skipped": True, "label": label}
    if not _validate_task(index, task):
        return None

    # 新增任务类型只需登记 prepare 回调，这里不用再加 if 分支
    spec = get_task_type(task.get("type"))
    return spec.prepare(index, task, time_params, label, auto_hint)


def _prepare_select(
    index: int,
    task: dict[str, Any],
    time_params: dict[str, str],
    label: str,
    auto_hint: bool = False,
) -> dict[str, Any] | None:
    """默认类型（MySQL 查询导出，sql/sqls）的准备逻辑。"""
    statements = _render_sql_statements(index, task, time_params)
    final_output_path = _render_output_path(index, task, time_params)
    separator = task.get("separator", "|")
    from modules.sql.execute_sql.config import (
        DEFAULT_CHARACTER_SET,
        DEFAULT_TIMEOUT,
    )

    timeout = to_int_setting(task.get("timeout"), DEFAULT_TIMEOUT, "timeout", label)
    hint = task.get("hint", "")
    charset = task.get("charset") or DEFAULT_CHARACTER_SET
    safe_print("正在处理{}...".format(label))
    safe_print("[i] 使用字符集: {}".format(charset))
    if len(statements) > 1:
        safe_print("[i] 多语句模式: {} 条语句顺序写入同一输出文件".format(len(statements)))
    if timeout and timeout > 0:
        safe_print("[i] 超时设置: {} 秒（0=永不超时，多语句时按每条计）".format(timeout))
    else:
        safe_print("[i] 超时设置: 永不超时")

    if not statements:
        safe_print("[!] {} 安全拒绝: 未解析到任何有效 SQL 语句".format(label))
        return None

    # SQL 安全校验前移到 hint 注入之前（评审 M3：先校验后分析，
    # 防止 hint_analyzer 的 SHOW CREATE TABLE 元数据查询先于校验触发）。
    # sqls 逐条校验：每条仍是单条 SELECT，安全规则不放松；任一条不通过则整体拒绝。
    validated: list[str] = []
    for seq, stmt in enumerate(statements, 1):
        stmt_label = label if len(statements) == 1 else "{} 语句#{}".format(label, seq)
        if not validate_sql_safety(stmt, stmt_label):
            return None
        if not validate_sql_functions(stmt, stmt_label):
            return None
        # hint 注入后必须再校验一次：上面两条 validate_* 校验的是注入前的
        # 语句，真正下发执行的是 _inject_hint 的结果。hint 来自任务配置，
        # 注入后若带出危险模式（非注释形式的 SQL 片段），此前无人拦截。
        hinted = _inject_hint(stmt, task, auto_hint, hint, stmt_label)
        if not validate_sql_safety(hinted, stmt_label):
            return None
        if not validate_sql_functions(hinted, stmt_label):
            return None
        validated.append(hinted)

    final_sql = _join_statements(validated)
    prepared = _finish_select_prepare(final_sql, final_output_path, separator, timeout, label)
    if prepared is None:
        return None
    # 多条语句由执行阶段逐条跑（各自一个 mysql 进程），这里保留原始语句列表
    prepared["statements"] = validated
    return prepared
