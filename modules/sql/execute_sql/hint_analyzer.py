#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hint_analyzer.py - GoldenDB SQL 自动优化 hint 分析器

通过解析 SQL 结构 + 查询表元数据，自动决策最优 JOIN 策略。

决策规则:
  1. 单表查询           → 不加 hint
  2. 两表都大且无过滤    → use_hash（避免 NL 全表扫描）
  3. 被驱动表无索引      → 不加 use_nl（否则每次全表扫描）
  4. 驱动表也很大        → use_hash（NL 循环次数太多）
  5. 小表驱动大表有索引  → leading(小表) use_nl(大表)
  6. 解析失败或元数据缺失 → 不加 hint（交给优化器）
"""

from __future__ import annotations

import contextlib
import re
import threading
from typing import Any

from common.exceptions import XhmError
from common.mysql_client import run_mysql_query
from common.utils import safe_print

# 表名白名单：解析器用 [\w.]+ 提取表名，元数据查询前再校验一次（评审 M3）
_TABLE_NAME_PATTERN = re.compile(r"^[\w.]+$")


def _sql_literal_escape(value: str) -> str:
    """SQL 字符串字面量转义（单引号翻倍），防元数据查询 SQL 注入（评审 M3）。

    Args:
        value: 待嵌入 SQL 字符串字面量的值

    Returns:
        转义后的值
    """
    return str(value).replace("'", "''")


class TableInfo:
    """表信息（解析+元数据）"""

    def __init__(self, name: str, alias: str):
        """init

        Args:
            name (str): name 参数
            alias (str): alias 参数
        """
        self.name = name
        self.alias = alias
        self.join_column: str = ""  # JOIN 使用的列
        self.in_where: bool = False  # 是否出现在 WHERE 条件中
        self.rows: int = -1  # 表估算行数；-1 = 未知（OCR 批次二十七：
        # 与 0 区分——行数查询失败/表不在 information_schema 时原先落 0，
        # 被规则引擎当成真实的 0 行估计，矛盾地输出「小表(0行)→leading+use_nl」）
        self.has_join_index: bool = False  # JOIN 列是否有索引
        self.shard_key: str | None = None  # 分片键（查不到为 None）

    def __repr__(self) -> str:
        """返回 TableInfo 的调试字符串。"""
        return "TableInfo({} as {}, rows={}, join_col={}, has_idx={}, in_where={})".format(
            self.name, self.alias, self.rows, self.join_column, self.has_join_index, self.in_where
        )


# ============================================================
# 第一部分：SQL 解析（纯 Python 正则，支持常见 SELECT...JOIN...WHERE）
# ============================================================


def _parse_from_clause(sql_clean: str, tables: list[TableInfo]) -> None:
    """解析 FROM 子句，提取所有表名和别名。"""
    from_match = re.search(
        r"\bfrom\s+(.*?)\s*(?:\bwhere\b|\bgroup\s+by\b|\border\s+by\b|\blimit\b|;|$)",
        sql_clean,
        re.IGNORECASE,
    )
    if not from_match:
        return
    from_clause = from_match.group(1)

    # 提取 JOIN 表
    # OCR 批次五：别名必须可选并用关键字负向断言保护，否则
    # `JOIN t2 ON t1.id = t2.id` 会把 `ON` 记成 t2 的别名，
    # 后续按别名匹配 join 列/WHERE 引用时永远找不到 t2，
    # 分析器因此误报「被驱动表无索引」。无别名时回退用表名末段。
    join_pattern = re.compile(
        r"\b(?:inner\s+|left\s+|right\s+|cross\s+)?join\s+([\w.]+)"
        r"(?:\s+(?:as\s+)?(?!on\b|using\b|where\b|group\b|order\b|limit\b)(\w+))?",
        re.IGNORECASE,
    )
    for join_match in join_pattern.finditer(from_clause):
        name = join_match.group(1)
        tables.append(TableInfo(name, join_match.group(2) or name.split(".")[-1]))
    from_clause_no_joins = join_pattern.sub("", from_clause)

    # 移除 ON 条件
    # OCR 批次二十七：原 `on\s+.*$` 把第一个 ON 到行尾全部删掉——逗号连接
    # 的表在 ON 之后时被整表丢弃，多段 JOIN 链中第二段起的表也全部丢失。
    # 改为只删除 ON 的比较表达式本身（可重复匹配）。
    from_clause_no_joins = re.sub(
        r"\bon\s+[\w.]+\s*=\s*[\w.]+", "", from_clause_no_joins, flags=re.IGNORECASE
    )

    # 按逗号切分旧式连接表，逐段解析（别名可选，缺省用表名末段）。
    # OCR 批次五：原 findall 正则要求每张表后面**必须**再跟一个词当别名，
    # `FROM t1, t2 WHERE ...` 里 t1/t2 都会因为「后面没有词」而整表丢失；
    # 且不区分大小写时 `a.t1 AS x` 会把字面量 "AS" 记成别名。
    # 改为按逗号切段后逐段匹配，别名缺省回退表名末段。
    for part in from_clause_no_joins.split(","):
        part = part.strip()
        if not part:
            continue
        m = re.match(r"([\w.]+)(?:\s+(?:as\s+)?(\w+))?$", part, re.IGNORECASE)
        if not m:
            continue
        name = m.group(1)
        alias = m.group(2)
        if alias and alias.lower() in (
            "on",
            "using",
            "where",
            "group",
            "order",
            "limit",
            "as",
            "join",
        ):
            alias = None
        tables.append(TableInfo(name, alias or name.split(".")[-1]))


def parse_sql(sql: str) -> list[TableInfo]:
    """解析 SQL，提取表名、别名、JOIN 列、WHERE 过滤的表。"""
    sql_clean = re.sub(r"\s+", " ", sql.strip())
    tables: list[TableInfo] = []

    _parse_from_clause(sql_clean, tables)

    if len(tables) < 2:
        return tables

    _extract_join_columns(sql_clean, tables)
    _extract_where_tables(sql_clean, tables)
    return tables


def _extract_join_columns(sql_clean: str, tables: list[TableInfo]) -> None:
    """提取 ON 条件中的 JOIN 列，填充到 tables 的 join_column 字段。"""
    for m in re.finditer(r"\bon\s+(\w+)\.(\w+)\s*=\s*(\w+)\.(\w+)", sql_clean, re.IGNORECASE):
        left_alias, left_col, right_alias, right_col = m.groups()
        for t in tables:
            if t.alias.lower() == left_alias.lower():
                t.join_column = left_col
            if t.alias.lower() == right_alias.lower():
                t.join_column = right_col


def _extract_where_tables(sql_clean: str, tables: list[TableInfo]) -> None:
    """提取 WHERE 中出现的表别名，标记 in_where=True。"""
    where_match = re.search(
        r"\bwhere\s+(.*?)(?:\bgroup\s+by\b|\border\s+by\b|\blimit\b|;|$)", sql_clean, re.IGNORECASE
    )
    if not where_match:
        return
    where_clause = where_match.group(1)
    for t in tables:
        if re.search(r"\b" + re.escape(t.alias) + r"\.", where_clause, re.IGNORECASE):
            t.in_where = True


# ============================================================
# 第二部分：元数据查询（information_schema 批量 + 进程内缓存）
# ============================================================
#
# 性能说明（评审 P2-5）：旧实现对每张表最多发起 4 次独立 mysql 子进程
# （行数 / JOIN 索引 / SHOW CREATE TABLE / 主键回退），每次都要重新握手，
# 3 表 JOIN 就是 12 次进程启动、数秒开销。现在改为：
#   1. 行数：一条 SQL 批量取本批全部表；
#   2. 索引列 + 主键：一条 SQL 批量取 STATISTICS；
#   3. SHARD BY：仍需 SHOW CREATE TABLE（information_schema 无此信息），
#      但按 (schema, table) 缓存，同一进程内重复的表只查一次。

_METADATA_QUERY_TIMEOUT = 30

# {(schema_lower, table_lower): {"rows": int|None, "columns": set, "primary": str|None, "shard": str|None}}
_METADATA_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
_METADATA_CACHE_LOCK = threading.Lock()


def clear_metadata_cache() -> None:
    """清空元数据缓存（测试与配置热重载用）。"""
    with _METADATA_CACHE_LOCK:
        _METADATA_CACHE.clear()


def _or_conditions(pairs: list[tuple[str, str]]) -> str:
    """构造 ``(TABLE_SCHEMA='x' AND TABLE_NAME='y') OR (...)`` 条件串。

    不用行构造器 ``(a,b) IN ((..),(..))``：部分 MySQL 分支（含 GoldenDB）支持不佳。
    """
    return " OR ".join(
        "(TABLE_SCHEMA='{}' AND TABLE_NAME='{}')".format(
            _sql_literal_escape(schema), _sql_literal_escape(table)
        )
        for schema, table in pairs
    )


def _parse_tsv(out: str) -> list[list[str]]:
    """拆分 mysql ``-N -B`` 的 TSV 输出为二维列表。"""
    return [line.split("\t") for line in out.splitlines() if line]


def _query_rows_batch(
    task: dict[str, Any], pairs: list[tuple[str, str]]
) -> tuple[bool, dict[tuple[str, str], int]]:
    """一次查询取多张表的 TABLE_ROWS。

    Returns:
        (是否查询成功, {表: 行数})。成功但为空表示这些表在 information_schema
        中查不到（视图/权限），与查询失败必须区分——失败不进缓存（评审 P3-⑦）。
    """
    if not pairs:
        return True, {}
    sql = (
        "SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_ROWS "  # nosec B608 # pairs 来自 _resolve_table_key 白名单校验 + _sql_literal_escape 转义
        "FROM information_schema.TABLES WHERE " + _or_conditions(pairs)
    )
    ok, out, err = run_mysql_query(task, sql, timeout=_METADATA_QUERY_TIMEOUT)
    if not ok:
        safe_print(
            "[i] 表行数批量查询失败（行数按未知处理，本轮不缓存）: {}".format(
                (err or "").strip()[:120]
            )
        )
        return False, {}
    result: dict[tuple[str, str], int] = {}
    for cols in _parse_tsv(out):
        if len(cols) < 3:
            continue
        try:
            result[(cols[0].lower(), cols[1].lower())] = int(cols[2])
        except ValueError:
            continue
    return True, result


def _query_index_batch(
    task: dict[str, Any], pairs: list[tuple[str, str]]
) -> tuple[bool, dict[tuple[str, str], dict[str, Any]]]:
    """一次查询取多张表的索引列与主键首列。

    Returns:
        (是否查询成功, {(schema, table): {"columns": set, "primary": ...}})
    """
    if not pairs:
        return True, {}
    sql = (
        "SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, INDEX_NAME, SEQ_IN_INDEX "  # nosec B608 # pairs 来自 _resolve_table_key 白名单校验 + _sql_literal_escape 转义
        "FROM information_schema.STATISTICS WHERE " + _or_conditions(pairs)
    )
    ok, out, _err = run_mysql_query(task, sql, timeout=_METADATA_QUERY_TIMEOUT)
    if not ok:
        safe_print("[i] 索引批量查询失败（索引按未知处理，本轮不缓存）")
        return False, {}
    result: dict[tuple[str, str], dict[str, Any]] = {}
    for cols in _parse_tsv(out):
        if len(cols) < 4:
            continue
        # OCR 批次二十七：只把「索引前导列」（SEQ_IN_INDEX=1）计入可用索引列
        # ——STATISTICS 会返回复合索引的每一列，JOIN 列若是第 2/3 列并不是
        # 可用左前缀，按列名集合判断会误判有索引并推荐 leading+use_nl。
        # 兼容旧输出（无 SEQ_IN_INDEX 列）按 1 处理。
        try:
            seq = int(cols[4]) if len(cols) >= 5 else 1
        except ValueError:
            seq = 1
        entry = result.setdefault(
            (cols[0].lower(), cols[1].lower()), {"columns": set(), "primary": None}
        )
        column = cols[2].lower()
        if seq == 1:
            entry["columns"].add(column)
            if cols[3].upper() == "PRIMARY" and entry["primary"] is None:
                entry["primary"] = column
    return True, result


def _query_shard_by(task: dict[str, Any], schema: str, table_name: str) -> str | None:
    """查询 SHOW CREATE TABLE 中的 SHARD BY 子句。"""
    sql = "SHOW CREATE TABLE {}.{}".format(
        _sql_literal_escape(schema), _sql_literal_escape(table_name)
    )
    try:
        ok, out, _ = run_mysql_query(task, sql, timeout=_METADATA_QUERY_TIMEOUT)
    except (OSError, ValueError, TypeError, KeyError, XhmError):
        return None
    if not ok or not out:
        return None
    for line in out.split("\n"):
        line_lower = line.lower()
        if "shard" in line_lower and "by" in line_lower:
            m = re.search(r"shard\s+by\s+'?(\w+)'?", line, re.IGNORECASE)
            if m:
                return m.group(1).lower()
    return None


def _resolve_table_key(t: TableInfo, db: str) -> tuple[str, str] | None:
    """把 TableInfo 解析为 (schema, table)，表名非法时返回 None。"""
    parts = t.name.split(".")
    schema = parts[0] if len(parts) > 1 else db
    table_name = parts[-1]
    if not (_TABLE_NAME_PATTERN.match(schema) and _TABLE_NAME_PATTERN.match(table_name)):
        safe_print("[i]   跳过表元数据查询（表名含非法字符）: {}".format(t.name))
        return None
    return schema, table_name


def _ensure_cached(task: dict[str, Any], pairs: list[tuple[str, str]]) -> None:
    """把尚未缓存的表一次性批量查询并写入缓存。

    评审 P3-⑦：只有「全部查询成功」才写缓存。任一维度失败时本轮按未知
    处理但**不缓存**，下次任务会重新尝试——否则一次瞬时失败会让整个进程
    后续任务一直按「无行数/无索引」做决策。
    """
    missing = [p for p in pairs if (p[0].lower(), p[1].lower()) not in _METADATA_CACHE]
    if not missing:
        return
    rows_ok, rows_map = _query_rows_batch(task, missing)
    index_ok, index_map = _query_index_batch(task, missing)
    if not (rows_ok and index_ok):
        # OCR 批次五：改为「全部成功才缓存」。原实现只要求一条成功，
        # 失败维度会以 None 入缓存，而 missing 过滤只看键是否存在，
        # 该维度在进程生命周期内永远不会再被查询。
        safe_print("[i] 表元数据查询部分失败，本轮不写缓存（下次重试）")
        return
    for schema, table_name in missing:
        key = (schema.lower(), table_name.lower())
        index_info = index_map.get(key) or {}
        info = {
            "rows": rows_map.get(key),
            "columns": index_info.get("columns", set()),
            "primary": index_info.get("primary"),
            # OCR 批次二十七：删除「查不到 SHARD BY 时回退主键」的近似——
            # 主键不是真实分布键，规则3据其抑制 hint 会把真正的坏计划
            # 静默放行（理由还是「优化器已最优」）。SHARD BY 缺失时保持
            # shard_key=None，规则3不生效。
            "shard": _query_shard_by(task, schema, table_name),
        }
        with _METADATA_CACHE_LOCK:
            _METADATA_CACHE[key] = info


def query_table_metadata(task: dict[str, Any], tables: list[TableInfo]) -> None:
    """查询每张表的行数、JOIN 列索引、分片键（批量查询 + 缓存）。"""
    from modules.sql.execute_sql.config import DEFAULT_DATABASE_HINT

    db = task.get("database") or DEFAULT_DATABASE_HINT

    resolved: list[tuple[TableInfo, tuple[str, str]]] = []
    for t in tables:
        key = _resolve_table_key(t, db)
        if key is not None:
            resolved.append((t, key))
    if not resolved:
        return

    _ensure_cached(task, [key for _t, key in resolved])

    for t, (schema, table_name) in resolved:
        info = _METADATA_CACHE.get((schema.lower(), table_name.lower())) or {}
        if info.get("rows") is not None:
            with contextlib.suppress(TypeError, ValueError):
                t.rows = int(info["rows"])
        if t.join_column:
            # columns 为 None 表示索引查询本轮失败（部分缓存），按「无索引」保守处理
            t.has_join_index = t.join_column.lower() in (info.get("columns") or set())
        t.shard_key = info.get("shard")


# ============================================================
# 第三部分：规则决策引擎
# ============================================================

# 阈值常量集中在 framework.yaml 的 hint_analyzer 节（modules.sql.execute_sql.config）


def _rows_unknown(t: TableInfo) -> bool:
    """表行数是否未知（元数据查询失败或表不存在）。OCR 批次二十七新增。"""
    return t.rows < 0


def _estimate_join_resultset(driver: TableInfo) -> int:
    """估算 JOIN 结果集大小（粗略估算）。

    保守估算：平均每行驱动匹配 JOIN_ESTIMATION_MULTIPLIER 行被驱动表。
    行数未知（<0）时无法估算，返回 0（不会触发规则5）。
    """
    from modules.sql.execute_sql.config import JOIN_ESTIMATION_MULTIPLIER

    if driver.rows <= 0:
        return 0
    return int(driver.rows * JOIN_ESTIMATION_MULTIPLIER)


def decide_hint(tables: list[TableInfo]) -> tuple[str, str]:
    """根据表信息决策最优 hint。

    Returns:
        (hint字符串, 决策理由)
    """
    if len(tables) < 2:
        return "", "单表查询，无需 JOIN hint"

    # OCR 批次二十七：任一表行数未知（元数据缺失）时不做行数驱动的决策，
    # 与模块 docstring 规则 6「元数据缺失 → 不加 hint」保持一致——
    # 不再把未知行数当成真实的 0 行估计参与规则判断。
    unknown = [t.alias for t in tables if _rows_unknown(t)]
    if unknown:
        return "", "表行数未知（元数据缺失: {}），不加 hint，交给优化器".format(", ".join(unknown))

    if len(tables) > 2:
        # 三表及以上：取被过滤的最小表做驱动，最大的表做被驱动
        return _decide_multi_table(tables)

    return _decide_two_table(tables[0], tables[1])


def _decide_two_table(t1: TableInfo, t2: TableInfo) -> tuple[str, str]:
    """两表 JOIN 的决策（6 条规则）。"""
    from modules.sql.execute_sql.config import HASH_JOIN_THRESHOLD

    # 规则1：两表都大且无 WHERE 过滤 → Hash Join
    if not t1.in_where and not t2.in_where:
        if t1.rows > HASH_JOIN_THRESHOLD and t2.rows > HASH_JOIN_THRESHOLD:
            big = t1 if t1.rows > t2.rows else t2
            return "/*+ use_hash({}) */".format(
                big.alias
            ), "两表都很大且无过滤（{}行 vs {}行），使用 Hash Join".format(t1.rows, t2.rows)
        return "", "两表无过滤但未达 Hash Join 阈值，交给优化器"

    driver, driven = _determine_driver_driven(t1, t2)
    return _apply_join_rules(driver, driven)


def _determine_driver_driven(t1: TableInfo, t2: TableInfo) -> tuple[TableInfo, TableInfo]:
    """确定驱动表和被驱动表（被 WHERE 过滤且行数少的做驱动）。"""
    filtered = [t for t in (t1, t2) if t.in_where]
    unfiltered = [t for t in (t1, t2) if not t.in_where]

    if len(filtered) == 1 and len(unfiltered) == 1:
        return filtered[0], unfiltered[0]
    # 两表都被过滤，选行数少的做驱动
    driver = t1 if t1.rows <= t2.rows else t2
    driven = t2 if driver is t1 else t1
    return driver, driven


def _apply_join_rules(driver: TableInfo, driven: TableInfo) -> tuple[str, str]:
    """应用规则 2-6 决策 JOIN hint。"""
    from modules.sql.execute_sql.config import LARGE_RESULTSET_THRESHOLD, SMALL_DRIVER_THRESHOLD

    # 规则2：被驱动表无索引 → 不加 use_nl
    if not driven.has_join_index:
        return "", "被驱动表 {}.{} 无索引，use_nl 会全表扫描，建议先建索引".format(
            driven.name, driven.join_column
        )

    # 规则3：分片键一致且=JOIN列 → 不加 hint（JOIN 可下推数据节点，优化器已最优）
    # 注意：shard_key 可能来自 SHOW CREATE TABLE 的 SHARD BY 子句，
    #       也可能回退到主键近似（查不到 SHARD BY 时），后者可能不准
    if (
        driver.shard_key
        and driven.shard_key
        and driver.shard_key == driven.shard_key
        and driver.join_column.lower() == driver.shard_key.lower()
    ):
        return "", "两表分片键一致（{}）且=JOIN列，JOIN 可下推数据节点，优化器已最优".format(
            driver.shard_key
        )

    # 规则4：驱动表也很大 → use_hash（NL 循环次数太多）
    if driver.rows > SMALL_DRIVER_THRESHOLD:
        return "/*+ use_hash({}) */".format(
            driven.alias
        ), "驱动表 {} 也较大（{}行），使用 Hash Join".format(driver.name, driver.rows)

    # 规则5：小表驱动大表但结果集很大 → use_hash（NL 输出量大，优势不明显）
    est_result = _estimate_join_resultset(driver)
    if est_result > LARGE_RESULTSET_THRESHOLD:
        return "/*+ use_hash({}) */".format(
            driven.alias
        ), "JOIN 结果集估算 {} 行（>{}），NL 输出量大优势不明显，使用 Hash Join".format(
            est_result, LARGE_RESULTSET_THRESHOLD
        )

    # 规则6：小表驱动大表，被驱动表有索引 → leading + use_nl
    return "/*+ leading({}) use_nl({}) */".format(
        driver.alias, driven.alias
    ), "小表 {}（{}行）驱动大表 {}（{}行），被驱动表 JOIN 列 {} 有索引，使用 NL".format(
        driver.name, driver.rows, driven.name, driven.rows, driven.join_column
    )


def _decide_multi_table(tables: list[TableInfo]) -> tuple[str, str]:
    """三表及以上 JOIN 的决策"""
    # 按行数排序，最小的做驱动
    sorted_tables = sorted(tables, key=lambda t: t.rows)
    driver = sorted_tables[0]
    driven = sorted_tables[-1]  # 最大的做被驱动

    # 检查最大表是否有 JOIN 列索引
    if not driven.has_join_index:
        return "", "被驱动表 {}.{} 无索引，建议先建索引".format(driven.name, driven.join_column)

    # 构建中间表列表
    middle = list(sorted_tables[1:-1])
    leading_chain = driver.alias
    for m in middle:
        leading_chain += ", " + m.alias

    return "/*+ leading({}) use_nl({}) */".format(
        leading_chain, driven.alias
    ), "多表JOIN：驱动链 {}，最大表 {} use_nl".format(leading_chain, driven.name)


# ============================================================
# 第四部分：对外入口
# ============================================================


def auto_optimize(task: dict[str, Any], sql: str) -> tuple[str, str]:
    """自动分析 SQL 并返回优化后的 SQL 和决策理由。

    Args:
        task: 任务配置（含 login_path, database）
        sql: 已渲染参数的 SQL 语句

    Returns:
        (优化后的SQL, 决策理由)
        如果分析失败，返回原 SQL
    """
    try:
        tables = parse_sql(sql)
        if len(tables) < 2:
            return sql, "单表查询，无需优化"

        safe_print(
            "[i] 自动分析: 解析到 {} 张表: {}".format(
                len(tables), ", ".join("{} as {}".format(t.name, t.alias) for t in tables)
            )
        )

        query_table_metadata(task, tables)

        for t in tables:
            safe_print(
                "[i]   {} ({}): rows={}, join_col={}, has_idx={}, in_where={}".format(
                    t.name, t.alias, t.rows, t.join_column, t.has_join_index, t.in_where
                )
            )

        hint, reason = decide_hint(tables)

        # 先注入 hint（如有），得到 hint 后的 SQL。
        # OCR 批次五：日志必须以「实际注入成功」为准——语句以注释 / WITH /
        # 括号开头时 select 前缀匹配不中，原实现仍打印「→ hint」并让调用方
        # 把 reason 当作已生效，日志与去重判断双双失真。
        final_sql = sql
        if hint:
            pattern = re.compile(r"^(\s*select\s+)", re.IGNORECASE)
            # OCR 批次五：语句已自带 optimizer hint 时跳过注入，
            # 否则会产生 /*+ A */ /*+ B */ 这类重复/冲突 hint。
            # 检查 select 后的一小段而不是全篇，避免误伤字符串里的 "/*+"。
            already = re.search(r"/\*\+", sql[:120]) is not None
            if already:
                safe_print("[i] 自动决策: {}（SQL 已含 optimizer hint，跳过注入）".format(reason))
            elif pattern.match(sql):
                final_sql = pattern.sub(r"\1" + hint + " ", sql, count=1)
                safe_print("[i] 自动决策: {} → {}".format(reason, hint))
            else:
                safe_print(
                    "[i] 自动决策: {} → {}（语句非 SELECT 开头，未注入）".format(reason, hint)
                )
        else:
            safe_print("[i] 自动决策: {}（不加 hint）".format(reason))

        return final_sql, reason

    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OSError, XhmError) as exc:
        safe_print("[!] 自动分析失败，使用原 SQL: {}".format(exc))
        return sql, "分析异常: {}".format(exc)
