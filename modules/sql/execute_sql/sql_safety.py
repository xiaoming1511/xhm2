#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQL 安全校验模块。

提供 SQL 脱敏、规范化、函数黑名单校验、危险模式校验和 hint 注入。
所有校验仅作用于 SELECT 语句，拒绝多语句、UNION、注释绕过和危险子句。
"""

import re
from typing import List

from common.utils import safe_print

# 预置 SQL 脱敏正则：匹配字符串字面量（单引号与双引号两种）。
# MySQL 默认 sql_mode 下双引号同样是字符串字面量，只掩码单引号会留下绕过口：
# `SELECT "/*", load_file('/etc/passwd'), "*/"` 里的 "/*" "*/" 会被当成注释
# 边界，把中间的调用整段吃掉，规范化结果只剩 `SELECT`，校验通过但实际会执行。
_SQL_LITERAL_PATTERN = re.compile(
    r"'(?:[^'\\]|\\.|'')*'" r'|"(?:[^"\\]|\\.|"")*"'
)

# 同一段 SQL 在 NO_BACKSLASH_ESCAPES 模式下反斜杠不再转义引号，字面量边界
# 与默认模式不同。客户端无法预知服务端 sql_mode，因此两种解释必须同时校验：
# 只按默认模式遮蔽时，`SELECT 'x\' UNION SELECT 2, 'y'` 的 UNION 会被整段
# 掩进字面量（`\'` 被当成转义引号、直到 'y' 前的引号才闭合），校验放行；
# 但在 NO_BACKSLASH_ESCAPES 服务端 `'x\'` 已在反斜杠后的引号处闭合，
# UNION 逃出字面量并真正执行——这正是此前 `\\'` 检查失效的绕过口。
_SQL_LITERAL_PATTERN_NO_BACKSLASH_ESCAPES = re.compile(
    r"'(?:[^']|'')*'" r'|"(?:[^"]|"")*"'
)

#: 字符串字面量边界的两种解释（默认 / NO_BACKSLASH_ESCAPES）
_SQL_LITERAL_PATTERNS = (
    _SQL_LITERAL_PATTERN,
    _SQL_LITERAL_PATTERN_NO_BACKSLASH_ESCAPES,
)

# 表名合法字符校验：字母/数字/下划线，首字符必须为字母或下划线
_TABLE_NAME_PATTERN = re.compile(r'\A[a-zA-Z_][a-zA-Z0-9_]*\Z')

# 库名合法字符校验：MySQL 允许字母/数字/下划线/$（与 mysql_client._safe_positional 口径一致）
_DATABASE_NAME_PATTERN = re.compile(r'\A[a-zA-Z0-9_$]+\Z')


def mask_sql(sql: str) -> str:
    """对 SQL 进行脱敏，将字符串字面量替换为 '?'，用于日志输出。

    仅用于日志展示，不影响实际执行。
    """
    return _SQL_LITERAL_PATTERN.sub("?", sql)


def normalize_sql_for_validation(sql: str) -> str:
    """规范化 SQL 用于安全校验：剥离字符串字面量和所有注释。

    校验专用，不影响实际执行。通过先替换字符串字面量再剥离注释，
    避免字符串中的 /* */ 或 -- 被误判为注释边界，同时防止注释绕过攻击
    （如 INTO/**/OUTFILE、load_/**/file() 等）。

    字面量按 MySQL 默认 sql_mode 的边界遮蔽；需要同时兼容
    NO_BACKSLASH_ESCAPES 的调用方应使用 :func:`_normalized_variants`
    对两种解释分别校验。

    处理顺序：
    1. 替换字符串字面量为 '?'（复用 _SQL_LITERAL_PATTERN）
    2. 剥离块注释 /* ... */（含 optimizer hint /*+ ... */）
    3. 剥离行注释 -- ... 和 # ...（到行尾）
    4. 折叠多余空白，便于 \\b 边界匹配
    """
    return _normalize_sql(sql, _SQL_LITERAL_PATTERN)


def _normalize_sql(sql: str, literal_pattern: "re.Pattern[str]") -> str:
    """按指定的字面量边界正则遮蔽字符串，再剥离注释并折叠空白。"""
    # 1. 替换字符串字面量，避免字符串内容干扰注释剥离
    masked = literal_pattern.sub("?", sql)
    # 2. 剥离块注释 /* ... */（含 optimizer hint /*+ ... */）
    masked = re.sub(r'/\*[\s\S]*?\*/', ' ', masked)
    # 3. 剥离行注释 -- ... 和 # ...（到行尾）
    masked = re.sub(r'--[^\n]*', ' ', masked)
    masked = re.sub(r'#[^\n]*', ' ', masked)
    # 4. 折叠多余空白便于 \b 边界匹配
    masked = re.sub(r'\s+', ' ', masked)
    return masked


def _masked_variants(sql: str) -> List[str]:
    """按两种字面量边界解释分别遮蔽字符串（保留注释与关键字原文）。

    注释标记、可执行注释等"必须在剥离前检查"的规则要在这两种结果上都跑一遍。
    """
    return [pattern.sub("?", sql) for pattern in _SQL_LITERAL_PATTERNS]


def _normalized_variants(sql: str) -> List[str]:
    """按两种字面量边界解释分别规范化，供关键字/危险模式校验逐份检查。

    两种解释对应服务端的默认 sql_mode 与 NO_BACKSLASH_ESCAPES；只有两份结果
    都安全才放行，避免任何一方把危险内容掩进字符串字面量。
    """
    return [_normalize_sql(sql, pattern) for pattern in _SQL_LITERAL_PATTERNS]


# 扩展点 [EXTENSION]: 新增数据源类型时，只需在 framework.yaml 添加对应配置节
# 并在 task_preparer 中调用 _validate_functions_by_config(sql, label, "新数据源") 即可。
def _validate_functions_by_config(sql: str, label: str, config_section: str) -> bool:
    """通用函数黑名单校验，防止危险函数调用。

    从 framework.yaml 的 <config_section>.disallow_functions 读取黑名单，
    使用正则匹配函数调用，命中则拒绝执行。

    Args:
        sql: 待校验的 SQL 语句
        label: 日志标签
        config_section: 配置节名称，如 "sql"、"clickhouse"

    扩展方式：在 framework.yaml 中添加新数据源的 disallow_functions 配置即可。

    Returns:
        True 表示通过校验，False 表示拒绝执行。
    """
    from modules.sql.execute_sql.config import disallow_functions
    disallowed = disallow_functions(config_section)
    if not disallowed:
        return True

    # OCR：normalize 会剥离注释——`/*!50000 load_file(...) */` 是 MySQL
    # 真正执行的可执行注释，剥离后内容对黑名单隐形。本函数是文档声明的
    # 独立扩展点（新数据源可能只走这里、不经 validate_sql_safety），
    # 必须在规范化**之前**拒绝可执行注释与行注释。
    if _MYSQL_EXECUTABLE_COMMENT.search(sql):
        safe_print("[!] {} 安全拒绝: 含 MySQL 可执行注释 '/*! ... */'".format(label))
        return False

    # 规范化：剥离字符串和注释，防止 load_/**/file() 等注释分割绕过。
    # 字面量边界按两种 sql_mode 解释分别校验：NO_BACKSLASH_ESCAPES 下
    # `SELECT 'x\' , load_file(...)` 的函数调用会逃出字面量，只按默认模式
    # 遮蔽会把它当成字符串内容而漏检。
    for normalized in _normalized_variants(sql):
        sql_lower = normalized.lower()
        for func in disallowed:
            func_lower = func.lower()
            # 匹配 func_name( 函数调用形式
            pattern = re.compile(r'\b' + re.escape(func_lower) + r'\s*\(')
            if pattern.search(sql_lower):
                safe_print("[!] {} 安全拒绝: SQL 包含禁止函数 '{}'".format(label, func))
                return False
            # 匹配标识符（含带点号的，如 information_schema、mysql.user）
            ident_pattern = re.compile(r'\b' + re.escape(func_lower) + r'\b')
            if ident_pattern.search(sql_lower):
                safe_print("[!] {} 安全拒绝: SQL 包含禁止关键字 '{}'".format(label, func))
                return False

    return True


def validate_sql_functions(sql: str, label: str) -> bool:
    """MySQL SQL 函数黑名单校验，防止危险函数调用。

    从 framework.yaml 的 sql.disallow_functions 读取黑名单。

    Returns:
        True 表示通过校验，False 表示拒绝执行。
    """
    return _validate_functions_by_config(sql, label, "sql")


def validate_ch_functions(sql: str, label: str) -> bool:
    """ClickHouse SQL 函数黑名单校验，防止危险函数调用。

    从 framework.yaml 的 clickhouse.disallow_functions 读取黑名单。

    Returns:
        True 表示通过校验，False 表示拒绝执行。
    """
    return _validate_functions_by_config(sql, label, "clickhouse")


# SQL 安全检查：仅允许单条 SELECT 语句，禁止多语句、UNION 和写文件子句
_SQL_DANGEROUS_PATTERNS = [
    re.compile(r";\s*\S", re.IGNORECASE),                         # 多语句注入：分号后仍有非空白字符
    re.compile(r"\bunion\b", re.IGNORECASE),                     # UNION 查询（防止 hint 注入绕过）
    re.compile(r"\binto\s+outfile\b", re.IGNORECASE),            # 写文件漏洞
    re.compile(r"\binto\s+dumpfile\b", re.IGNORECASE),          # 写文件漏洞
    re.compile(r"\bload_file\s*\(", re.IGNORECASE),             # 读文件函数
    re.compile(r"\bload\s+data\b", re.IGNORECASE),              # 批量导入
    re.compile(r"\bcreate\s+(table|database|index|view)\b", re.IGNORECASE),
    re.compile(r"\bdrop\s+(table|database|index|view)\b", re.IGNORECASE),
    re.compile(r"\binsert\s+into\b", re.IGNORECASE),
    re.compile(r"\bupdate\s+\w+\s+set\b", re.IGNORECASE),
    re.compile(r"\bdelete\s+from\b", re.IGNORECASE),
    re.compile(r"\balter\s+(table|database)\b", re.IGNORECASE),
    re.compile(r"\btruncate\b", re.IGNORECASE),
    re.compile(r"\bgrant\b", re.IGNORECASE),
    re.compile(r"\brevoke\b", re.IGNORECASE),
    re.compile(r"\bset\b\s+@", re.IGNORECASE),                  # 变量赋值
]

# 注释类绕过（在"遮蔽字符串字面量后"的 SQL 上检查，早于注释剥离）：
#   /*! ... */  MySQL **可执行注释**，内容会被服务端执行，但规范化会把它当注释
#               剥掉 —— 不拦则可直接绕过 UNION / INTO OUTFILE 等全部规则；
#   -- / #      行注释。剥离后校验会"看不见"注释里的内容，而 MySQL 的 -- 需要
#               后跟空白，`1--1 UNION SELECT 2` 在服务端是减法而不是注释，
#               两边解析口径不一致本身即绕过面，故一律拒绝。
_MYSQL_EXECUTABLE_COMMENT = re.compile(r"/\*!")
_SQL_COMMENT_MARKERS = re.compile(r"--|#")


def _mask_literals(sql: str) -> str:
    """把字符串字面量替换为 ``?``（保留注释与关键字原文）。"""
    return _SQL_LITERAL_PATTERN.sub("?", sql)


def _strip_trailing_semicolon(sql: str) -> str:
    """去除 SQL 末尾的分号和尾部空白，避免合法终止分号触发多语句检测。

    mysql -e 执行单条语句时分号可有可无，去除末尾分号不影响执行语义。
    """
    return sql.rstrip().rstrip(";").rstrip()


def validate_sql_safety(sql: str, label: str) -> bool:
    """SQL 安全校验：仅允许单条 SELECT 语句。

    校验规则：
    1. 拒绝 MySQL 可执行注释 ``/*! ... */`` 与行注释 ``--`` / ``#``
       （必须早于注释剥离，否则会被"看不见"）；字符串字面量内的同形内容不计
    2. 规范化（剥离字符串字面量和所有注释）后必须以 select 开头
    3. 禁止多语句（分号后紧跟非空白内容）；末尾单个分号自动剥离
    4. 禁止 UNION（防止 hint 注入拼接恶意查询）
    5. 禁止 INTO OUTFILE / INTO DUMPFILE / LOAD_FILE / LOAD DATA 等危险子句
    6. 禁止 DDL/DML 语句（CREATE/DROP/INSERT/UPDATE/DELETE/ALTER/TRUNCATE/GRANT/REVOKE）

    注意：服务端 sql_mode 未知（可能启用 NO_BACKSLASH_ESCAPES），字符串
    字面量边界存在两种解释。以上规则会在两种解释下各校验一遍，只有都
    安全才放行；这样 `'x\' UNION SELECT ...` 一类"默认模式看是字符串、
    NO_BACKSLASH_ESCAPES 看是闭引号"的载荷不会因遮蔽口径不一致被漏检。

    Returns:
        True 表示通过校验，False 表示拒绝执行。
    """
    # 先去末尾合法分号，再做字面量遮蔽——注释检查必须在剥离之前（见上方说明）。
    # 两种 sql_mode 解释各遮蔽一遍：任一解释下出现可执行注释/注释标记都拒绝。
    stripped_sql = _strip_trailing_semicolon(sql)
    for prepared in _masked_variants(stripped_sql):
        if _MYSQL_EXECUTABLE_COMMENT.search(prepared):
            safe_print("[!] {} 安全拒绝: 含 MySQL 可执行注释 '/*! ... */'".format(label))
            return False
        comment = _SQL_COMMENT_MARKERS.search(prepared)
        if comment:
            safe_print("[!] {} 安全拒绝: SQL 含注释标记 '{}'".format(label, comment.group(0)))
            return False

    # 规范化：剥离字符串字面量和注释，防止注释绕过；两种解释都要通过
    for normalized in _normalized_variants(stripped_sql):
        stripped = normalized.lstrip()

        # 必须以 select 开头（注释已剥离，无需再处理 hint）
        if not stripped.lower().startswith("select"):
            safe_print("[!] {} 安全拒绝: 仅允许 SELECT 语句，检测到非 SELECT 起始".format(label))
            return False

        # 危险模式检查（基于规范化后的 SQL，注释绕过已消除）
        for pattern in _SQL_DANGEROUS_PATTERNS:
            match = pattern.search(normalized)
            if match:
                safe_print("[!] {} 安全拒绝: SQL 包含危险片段 '{}'".format(label, match.group(0)))
                return False

    return True


def validate_table_names(tables: List[str], label: str) -> bool:
    """验证表名只包含合法字符，防止命令注入。

    表名必须匹配 ^[a-zA-Z_][a-zA-Z0-9_]*$ 模式。

    Returns:
        True 表示通过校验，False 表示拒绝执行。
    """
    for table in tables:
        if not _TABLE_NAME_PATTERN.match(table):
            safe_print("[!] {} 安全拒绝: 表名 '{}' 包含非法字符".format(label, table))
            return False
    return True


def validate_database_name(database: str, label: str) -> bool:
    """验证库名合法，防止 mysqldump 位置参数被解析成命令行选项。

    库名会作为位置参数直接传给 mysql/mysqldump，以 '-' 开头的值会被客户端
    当作选项（如 --result-file）解析，因此除了字符集校验外额外拒绝前导 '-'。

    Returns:
        True 表示通过校验，False 表示拒绝执行。
    """
    if not database:
        return True
    if str(database).startswith("-") or not _DATABASE_NAME_PATTERN.match(str(database)):
        safe_print("[!] {} 安全拒绝: 库名 '{}' 非法（不允许 '-' 开头或特殊字符）".format(
            label, database))
        return False
    return True


def apply_hint(sql: str, hint: str) -> str:
    """将优化 hint 注入到 SQL 中（紧跟 SELECT 关键字后）。"""
    if not hint:
        return sql
    pattern = re.compile(r'^(\s*select\s+)', re.IGNORECASE)
    if pattern.match(sql):
        return pattern.sub(r'\1' + hint + ' ', sql, count=1)
    return sql



