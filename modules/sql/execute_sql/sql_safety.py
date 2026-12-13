#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQL 安全校验模块。

提供 SQL 脱敏、规范化、函数黑名单校验、危险模式校验和 hint 注入。
所有校验仅作用于 SELECT 语句，拒绝多语句、UNION、注释绕过和危险子句。
"""

from __future__ import annotations

import re
from typing import Sequence

from common.utils import safe_print

# 预置 SQL 脱敏正则：匹配字符串字面量（单引号与双引号两种）。
# MySQL 默认 sql_mode 下双引号同样是字符串字面量，只掩码单引号会留下绕过口：
# `SELECT "/*", load_file('/etc/passwd'), "*/"` 里的 "/*" "*/" 会被当成注释
# 边界，把中间的调用整段吃掉，规范化结果只剩 `SELECT`，校验通过但实际会执行。
_SQL_LITERAL_PATTERN = re.compile(r"'(?:[^'\\]|\\.|'')*'" r'|"(?:[^"\\]|\\.|"")*"')

# 同一段 SQL 在 NO_BACKSLASH_ESCAPES 模式下反斜杠不再转义引号，字面量边界
# 与默认模式不同。客户端无法预知服务端 sql_mode，因此两种解释必须同时校验：
# 只按默认模式遮蔽时，`SELECT 'x\' UNION SELECT 2, 'y'` 的 UNION 会被整段
# 掩进字面量（`\'` 被当成转义引号、直到 'y' 前的引号才闭合），校验放行；
# 但在 NO_BACKSLASH_ESCAPES 服务端 `'x\'` 已在反斜杠后的引号处闭合，
# UNION 逃出字面量并真正执行——这正是此前 `\\'` 检查失效的绕过口。
_SQL_LITERAL_PATTERN_NO_BACKSLASH_ESCAPES = re.compile(r"'(?:[^']|'')*'" r'|"(?:[^"]|"")*"')

#: 字符串字面量边界的两种解释（默认 / NO_BACKSLASH_ESCAPES）
_SQL_LITERAL_PATTERNS = (
    _SQL_LITERAL_PATTERN,
    _SQL_LITERAL_PATTERN_NO_BACKSLASH_ESCAPES,
)

# 表名合法字符校验：字母/数字/下划线，首字符必须为字母或下划线
_TABLE_NAME_PATTERN = re.compile(r"\A[a-zA-Z_][a-zA-Z0-9_]*\Z")

# 库名合法字符校验：MySQL 允许字母/数字/下划线/$（与 mysql_client._safe_positional 口径一致）
_DATABASE_NAME_PATTERN = re.compile(r"\A[a-zA-Z0-9_$]+\Z")


def mask_sql(sql: str) -> str:
    """对 SQL 进行脱敏，将字符串字面量替换为 '?'，用于日志输出。

    仅用于日志展示，不影响实际执行。
    """
    return _SQL_LITERAL_PATTERN.sub("?", sql)


def _normalize_sql(sql: str, literal_pattern: "re.Pattern[str]") -> str:
    """按指定的字面量边界正则遮蔽字符串，再剥离注释并折叠空白。"""
    # 1. 替换字符串字面量，避免字符串内容干扰注释剥离
    masked = literal_pattern.sub("?", sql)
    # 2. 剥离块注释 /* ... */（含 optimizer hint /*+ ... */）
    masked = re.sub(r"/\*[\s\S]*?\*/", " ", masked)
    # 3. 剥离行注释 -- ... 和 # ...（到行尾）
    masked = re.sub(r"--[^\n]*", " ", masked)
    masked = re.sub(r"#[^\n]*", " ", masked)
    # 4. 折叠多余空白便于 \b 边界匹配
    masked = re.sub(r"\s+", " ", masked)
    return masked


def _masked_variants(sql: str) -> list[str]:
    """按两种字面量边界解释分别遮蔽字符串（保留注释与关键字原文）。

    注释标记、可执行注释等"必须在剥离前检查"的规则要在这两种结果上都跑一遍。
    """
    return [pattern.sub("?", sql) for pattern in _SQL_LITERAL_PATTERNS]


def _normalized_variants(sql: str) -> list[str]:
    """按两种字面量边界解释分别规范化，供关键字/危险模式校验逐份检查。

    两种解释对应服务端的默认 sql_mode 与 NO_BACKSLASH_ESCAPES；只有两份结果
    都安全才放行，避免任何一方把危险内容掩进字符串字面量。
    """
    return [_normalize_sql(sql, pattern) for pattern in _SQL_LITERAL_PATTERNS]


# ============================================================
# ANSI_QUOTES：双引号是**标识符**而不是字符串字面量
# ============================================================
# 默认 sql_mode 下 "..." 是字符串，上面两套掩码会把它整段掩成 '?'；但
# ANSI_QUOTES 下 "..." 是标识符（反斜杠不转义、"" 表示一个字面双引号），
# 于是：
#   SELECT * FROM "information_schema".tables
#   SELECT "load_file"('/etc/passwd')
# 里的禁用库名/函数名对黑名单完全隐形。MySQL 8.0 语法
#   function_call_generic: IDENT_sys '(' ...
#   IDENT_sys: IDENT | IDENT_QUOTED
# 且词法器在 ANSI_QUOTES 下把 "..." 产出为 IDENT_QUOTED，因此带引号函数名
# （如 "load_file"(...)）是真实函数调用，不是字符串。
#
# 这里不新增「第三种全量规范化」：若把双引号内容一律当标识符展开，默认模式
# 下合法的双引号字符串（如 WHERE note = "drop table x"）会被危险模式误杀。
# 改为定向检查两类「确实作为标识符使用」的位置：
#   1) 双引号标识符后紧跟 '(' —— 函数名；
#   2) 双引号标识符参与 a.b 限定名（相邻 '.'）—— 库名/表名组件。
# 普通 SELECT "col" 与 WHERE x = "str" 不进入检查，保持默认模式可用。

_ANSI_IDENT_WORD = re.compile(r"[A-Za-z0-9_$]+")


def _skip_single_quoted(sql: str, start: int, backslash_escapes: bool) -> int:
    """跳过单引号字符串，返回闭合引号之后的下标（未闭合则返回串尾）。"""
    index = start + 1
    length = len(sql)
    while index < length:
        char = sql[index]
        if backslash_escapes and char == "\\":
            index += 2
            continue
        if char == "'":
            if index + 1 < length and sql[index + 1] == "'":
                index += 2
                continue
            return index + 1
        index += 1
    return length


def _scan_quoted_ident(sql: str, start: int, quote: str) -> tuple[str, int]:
    """扫描 ``quote`` 包裹的标识符正文，返回 (内容, 结束下标)。

    ``quote`` 连续出现两次表示一个字面量引号字符（ANSI_QUOTES 的 ``""`` /
    反引号的 ``````）。未闭合时扫描到串尾。双引号固定按 ANSI_QUOTES 解析
    （反斜杠不转义）；反引号在两种 sql_mode 下都是标识符。
    """
    index = start + 1
    length = len(sql)
    chars: list[str] = []
    while index < length:
        if sql[index] == quote:
            if index + 1 < length and sql[index + 1] == quote:
                chars.append(quote)
                index += 2
                continue
            return "".join(chars), index + 1
        chars.append(sql[index])
        index += 1
    return "".join(chars), index


def _skip_block_comment(sql: str, start: int) -> int:
    """跳过 ``/* ... */``，返回结束下标（未闭合则返回串尾）。"""
    end = sql.find("*/", start + 2)
    return len(sql) if end < 0 else end + 2


def _skip_line_comment(sql: str, start: int) -> int:
    """跳过 ``--`` / ``#`` 行注释，返回下一行起始下标（未换行则返回串尾）。"""
    end = sql.find("\n", start)
    return len(sql) if end < 0 else end + 1


def _is_line_comment_start(sql: str, index: int) -> bool:
    """是否为 MySQL ``--`` 行注释起点（要求后跟空白）。"""
    # MySQL 的 -- 注释要求后跟空白；`1--1` 是减法，不能当注释吞掉
    if not sql.startswith("--", index):
        return False
    return index + 2 >= len(sql) or sql[index + 2] in " \t\r\n"


def _append_word_token(sql: str, index: int, tokens: list[tuple[str, str, bool]]) -> int:
    """追加一个普通标识符或单字符分隔 token，返回下一扫描下标。"""
    match = _ANSI_IDENT_WORD.match(sql, index)
    if match:
        tokens.append(("ident", match.group(0), False))
        return match.end()
    tokens.append(("sep", sql[index], False))
    return index + 1


def _ansi_tokens(sql: str, backslash_escapes: bool) -> list[tuple[str, str, bool]]:
    """按 ANSI_QUOTES 词法切出标识符/点号/左括号。

    字符串与注释视为分隔符（不产出标识符 token），因此
    ``'x "information_schema".tables'`` 这类字符串内容不会参与标识符检查。
    单引号边界按 ``backslash_escapes`` 决定是否把 ``\\`` 当转义符；
    双引号标识符固定按 ANSI_QUOTES 解析（反斜杠不转义、``""`` 转义）。

    Returns:
        ``(kind, value, quoted)`` 列表，kind 为 ``ident`` / ``dot`` /
        ``lparen`` / ``sep``；``quoted`` 表示标识符由双引号包裹。
    """
    tokens: list[tuple[str, str, bool]] = []
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        if char == "'":
            index = _skip_single_quoted(sql, index, backslash_escapes)
            tokens.append(("sep", "?", False))
        elif char == '"':
            value, index = _scan_quoted_ident(sql, index, '"')
            tokens.append(("ident", value, True))
        elif char == "`":
            value, index = _scan_quoted_ident(sql, index, "`")
            tokens.append(("ident", value, False))
        elif sql.startswith("/*", index):
            index = _skip_block_comment(sql, index)
        elif _is_line_comment_start(sql, index) or char == "#":
            index = _skip_line_comment(sql, index)
        elif char == ".":
            tokens.append(("dot", "", False))
            index += 1
        elif char == "(":
            tokens.append(("lparen", "", False))
            index += 1
        elif char in " \t\r\n":
            index += 1
        else:
            index = _append_word_token(sql, index, tokens)
    return tokens


def _is_quoted_identifier(kind: str, quoted: bool) -> bool:
    """判断一个 token 是否为双引号包裹的标识符。"""
    return kind == "ident" and quoted


def _next_token_is(tokens: Sequence[tuple[str, str, bool]], index: int, kind: str) -> bool:
    """``tokens[index]`` 的下一个 token 是否存在且为指定类型。"""
    return index + 1 < len(tokens) and tokens[index + 1][0] == kind


def _previous_token_is(tokens: Sequence[tuple[str, str, bool]], index: int, kind: str) -> bool:
    """``tokens[index]`` 的上一个 token 是否存在且为指定类型。"""
    return index - 1 >= 0 and tokens[index - 1][0] == kind


def _is_qualified_component(tokens: Sequence[tuple[str, str, bool]], index: int) -> bool:
    """标识符是否与 ``.`` 相邻，即是否为限定名的一部分。"""
    return _next_token_is(tokens, index, "dot") or _previous_token_is(tokens, index, "dot")


def _qualified_chain_start(tokens: Sequence[tuple[str, str, bool]], index: int) -> int:
    """向前扩展 ``a.b`` 链，返回链首标识符的下标。"""
    start = index
    while start - 2 >= 0 and tokens[start - 1][0] == "dot" and tokens[start - 2][0] == "ident":
        start -= 2
    return start


def _qualified_chain_end(tokens: Sequence[tuple[str, str, bool]], index: int) -> int:
    """向后扩展 ``a.b(.c)`` 链，返回链尾标识符的下标。"""
    end = index
    while end + 2 < len(tokens) and tokens[end + 1][0] == "dot" and tokens[end + 2][0] == "ident":
        end += 2
    return end


def _qualified_reference(tokens: Sequence[tuple[str, str, bool]], index: int) -> str:
    """把 ``index`` 所在标识符前后扩展成点号连接的完整限定名。"""
    start = _qualified_chain_start(tokens, index)
    end = _qualified_chain_end(tokens, index)
    return ".".join(tokens[pos][1] for pos in range(start, end + 1, 2))


def _ansi_references_for_mode(sql: str, backslash_escapes: bool) -> list[str]:
    """单种单引号解释下，收集双引号标识符的函数名/限定名引用。"""
    tokens = _ansi_tokens(sql, backslash_escapes)
    references: list[str] = []
    for index, (kind, value, quoted) in enumerate(tokens):
        if not _is_quoted_identifier(kind, quoted):
            continue
        # 函数名：后面紧跟 '('（注释/空白已被 token 化跳过）
        if _next_token_is(tokens, index, "lparen"):
            references.append(value + "(")
        # 限定名组件：与 '.' 相邻，向前后各自扩展成 a.b(.c) 链
        if not _is_qualified_component(tokens, index):
            continue
        references.append(_qualified_reference(tokens, index))
    return references


def _ansi_quoted_references(sql: str) -> list[str]:
    """收集 ANSI_QUOTES 语义下「双引号标识符作为函数名/限定名组件」的引用。

    单引号字符串边界同样有默认 / NO_BACKSLASH_ESCAPES 两种解释，两种都要
    扫描：服务端 sql_mode 未知，任何一种解释下暴露出的标识符都必须过黑名单。
    """
    references: list[str] = []
    for backslash_escapes in (True, False):
        references.extend(_ansi_references_for_mode(sql, backslash_escapes))
    return references


def _find_disallowed(sql_lower: str, disallowed: list[str]) -> tuple[str, bool] | None:
    """在文本中查找禁用函数/关键字，返回 (命中项, 是否为函数调用)。"""
    for func in disallowed:
        func_lower = func.lower()
        # 匹配 func_name( 函数调用形式
        if re.search(r"\b" + re.escape(func_lower) + r"\s*\(", sql_lower):
            return func, True
        # 匹配标识符（含带点号的，如 information_schema、mysql.user）
        if re.search(r"\b" + re.escape(func_lower) + r"\b", sql_lower):
            return func, False
    return None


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
        hit = _find_disallowed(normalized.lower(), disallowed)
        if hit:
            func, is_function = hit
            safe_print(
                "[!] {} 安全拒绝: SQL 包含禁止{} '{}'".format(
                    label, "函数" if is_function else "关键字", func
                )
            )
            return False

    # ANSI_QUOTES：上面的规范化把 "..." 当字符串字面量整段掩掉，但该模式下
    # 双引号是标识符。只对「双引号函数名」和「双引号限定名组件」补查黑名单
    # （见 _ansi_quoted_references 的说明）；普通双引号字符串不受影响。
    # ClickHouse 也把双引号当标识符，同一条定向检查对它同样成立。
    for reference in _ansi_quoted_references(sql):
        hit = _find_disallowed(reference.lower(), disallowed)
        if hit:
            func, is_function = hit
            safe_print(
                "[!] {} 安全拒绝: ANSI_QUOTES 下双引号标识符包含禁止{} '{}'".format(
                    label, "函数" if is_function else "关键字", func
                )
            )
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
    re.compile(r";\s*\S", re.IGNORECASE),  # 多语句注入：分号后仍有非空白字符
    re.compile(r"\bunion\b", re.IGNORECASE),  # UNION 查询（防止 hint 注入绕过）
    re.compile(r"\binto\s+outfile\b", re.IGNORECASE),  # 写文件漏洞
    re.compile(r"\binto\s+dumpfile\b", re.IGNORECASE),  # 写文件漏洞
    re.compile(r"\bload_file\s*\(", re.IGNORECASE),  # 读文件函数
    re.compile(r"\bload\s+data\b", re.IGNORECASE),  # 批量导入
    re.compile(r"\bcreate\s+(table|database|index|view)\b", re.IGNORECASE),
    re.compile(r"\bdrop\s+(table|database|index|view)\b", re.IGNORECASE),
    re.compile(r"\binsert\s+into\b", re.IGNORECASE),
    re.compile(r"\bupdate\s+\w+\s+set\b", re.IGNORECASE),
    re.compile(r"\bdelete\s+from\b", re.IGNORECASE),
    re.compile(r"\balter\s+(table|database)\b", re.IGNORECASE),
    re.compile(r"\btruncate\b", re.IGNORECASE),
    re.compile(r"\bgrant\b", re.IGNORECASE),
    re.compile(r"\brevoke\b", re.IGNORECASE),
    re.compile(r"\bset\b\s+@", re.IGNORECASE),  # 变量赋值
]

# 注释类绕过（在"遮蔽字符串字面量后"的 SQL 上检查，早于注释剥离）：
#   /*! ... */  MySQL **可执行注释**，内容会被服务端执行，但规范化会把它当注释
#               剥掉 —— 不拦则可直接绕过 UNION / INTO OUTFILE 等全部规则；
#   -- / #      行注释。剥离后校验会"看不见"注释里的内容，而 MySQL 的 -- 需要
#               后跟空白，`1--1 UNION SELECT 2` 在服务端是减法而不是注释，
#               两边解析口径不一致本身即绕过面，故一律拒绝。
_MYSQL_EXECUTABLE_COMMENT = re.compile(r"/\*!")
_SQL_COMMENT_MARKERS = re.compile(r"--|#")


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

    ANSI_QUOTES 下双引号标识符内的禁用关键字/函数名不在本函数处理：
    本函数的危险模式都是语法级规则，标识符内容不会变回语法；黑名单侧
    由 :func:`validate_sql_functions` 的 ANSI_QUOTES 定向检查覆盖，
    生产链路 task_preparer 两个校验器都会调用。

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


def validate_table_names(tables: list[str], label: str) -> bool:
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
        safe_print(
            "[!] {} 安全拒绝: 库名 '{}' 非法（不允许 '-' 开头或特殊字符）".format(label, database)
        )
        return False
    return True


def apply_hint(sql: str, hint: str) -> str:
    """将优化 hint 注入到 SQL 中（紧跟 SELECT 关键字后）。"""
    if not hint:
        return sql
    pattern = re.compile(r"^(\s*select\s+)", re.IGNORECASE)
    if pattern.match(sql):
        return pattern.sub(r"\1" + hint + " ", sql, count=1)
    return sql
