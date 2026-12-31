#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQL 完整性校验与分级风险识别。

职责:
  1. 文件完整性校验: 编码、BOM、空文件、语句终止符
  2. SQL 语法校验: 通过 EXPLAIN 检查首条语句
  3. 高风险识别: DROP / TRUNCATE / DELETE 无 WHERE / UPDATE 无 WHERE / ALTER TABLE
  4. DDL 识别: DDL 在 MySQL 中隐式提交，事务不可回滚
"""

from __future__ import annotations

import re
import subprocess
from typing import Any

from common.exceptions import XhmError
from common.importer import import_sibling
from common.utils import safe_print

# ============================================================
# 风险级别常量
# ============================================================
RISK_LOW = "LOW"
RISK_MEDIUM = "MEDIUM"
RISK_HIGH = "HIGH"

# DDL 语句正则（隐式提交，事务不可回滚）
# 评审 P1-3：TRUNCATE 后的 TABLE 在 MySQL 中可省略（`TRUNCATE t;` 合法），
# 且 DROP 还可作用于 TRIGGER/PROCEDURE/FUNCTION/EVENT/USER，一并纳入。
# 评审 M6：GRANT/REVOKE/SET PASSWORD 等权限语句在 MySQL 中同样隐式提交，
# 且属于提权面，必须与 DDL 同档处理。
# OCR 批次四：动词与对象之间允许修饰符，否则 `CREATE TEMPORARY TABLE`、
# `CREATE UNIQUE INDEX`、`CREATE OR REPLACE VIEW`、`DROP TEMPORARY TABLE`
# 识别不到，会绕过 --allow-ddl 闸门，也逃过隐式提交检测。
# 评审 F3：按 MySQL 手册「Data Definition Statements」补齐全部对象族与真实
# 修饰符组合。原实现 CREATE 只认 TABLE/DATABASE/INDEX/VIEW/USER/ROLE、ALTER
# 只认 TABLE/DATABASE/USER，导致 `CREATE PROCEDURE/FUNCTION/TRIGGER/EVENT`、
# `ALTER VIEW`、`CREATE SERVER/TABLESPACE/...` 等 contains_ddl=False，直接
# 绕过 sql_dml 的 --allow-ddl 硬闸门，且失败时谎报「事务已回滚」。
#
# 修饰符顺序按手册可为任意组合：
#   CREATE [OR REPLACE] [ALGORITHM = ...] [DEFINER = user] [SQL SECURITY ...]
#          [TEMPORARY] [AGGREGATE] [UNIQUE | FULLTEXT | SPATIAL] [UNDO] <对象>
#   ALTER 同样允许 [ALGORITHM = ...] [DEFINER = user] [SQL SECURITY ...]
#          [ONLINE | OFFLINE | IGNORE] [UNDO] <对象>
# DEFINER 的取值可能是 'u'@'h'、`u`@`h`、u@h 或 CURRENT_USER / CURRENT_USER()；
# 字符串字面量在 _prepare_for_scan 里已被遮蔽成 ''（如 'u'@'h' -> ''@''），
# 所以这里同时接受 ''/`...`/裸 token，且允许 @ 两侧有空白。
_DEFINER_CLAUSE = r"DEFINER\s*=\s*(?:CURRENT_USER(?:\s*\(\s*\))?|[^\s;]+(?:\s*@\s*[^\s;]+)?)"

_DDL_MODIFIERS = (
    r"(?:(?:OR\s+REPLACE|TEMPORARY|AGGREGATE|UNIQUE|FULLTEXT|SPATIAL|UNDO|"
    r"ONLINE|OFFLINE|IGNORE|"
    r"SQL\s+SECURITY\s+(?:DEFINER|INVOKER)|"
    r"ALGORITHM\s*=\s*[A-Za-z_]+|" + _DEFINER_CLAUSE + r")\s+)*"
)

# 手册 CREATE/ALTER/DROP 的对象族（DATABASE/SCHEMA 为同义词；UNDO 为
# TABLESPACE 修饰符；LOGFILE GROUP / RESOURCE GROUP / SPATIAL REFERENCE
# SYSTEM 为多词对象）。
_DDL_OBJECT_NAMES = (
    r"TABLE|DATABASE|SCHEMA|INDEX|VIEW|USER|ROLE|TRIGGER|PROCEDURE|FUNCTION|EVENT|"
    r"SERVER|TABLESPACE|LOGFILE\s+GROUP|RESOURCE\s+GROUP|SPATIAL\s+REFERENCE\s+SYSTEM"
)
_DDL_OBJECTS = r"(?:" + _DDL_OBJECT_NAMES + r")"

_DDL_PATTERN = re.compile(
    r"\b(?:"
    r"CREATE\s+" + _DDL_MODIFIERS + _DDL_OBJECTS + r"|"
    # ALTER INSTANCE（轮换 InnoDB 密钥/redo log 等）同属手册 DDL 章节
    r"ALTER\s+" + _DDL_MODIFIERS + r"(?:" + _DDL_OBJECT_NAMES + r"|INSTANCE)|"
    r"DROP\s+(?:(?:TEMPORARY|UNDO)\s+)*" + _DDL_OBJECTS + r"|"
    r"TRUNCATE(?:\s+TABLE)?|"
    r"RENAME\s+(?:TABLE|USER)|"
    r"(?:UN)?INSTALL\s+(?:PLUGIN|COMPONENT)|"
    r"GRANT\b|REVOKE\b|SET\s+PASSWORD)\b",
    re.IGNORECASE,
)

# 高风险操作正则
# 原有：DROP / TRUNCATE / ALTER TABLE（评审 M6 前即如此，行为保持不变）。
# 评审 F3 新增：
#   - CREATE [OR REPLACE] [DEFINER=...] PROCEDURE/FUNCTION/TRIGGER/EVENT 与
#     ALTER ... 同对象：会在服务端持久化可执行代码/触发器/定时事件（FUNCTION
#     还可用 SONAME 加载原生库），后续 DML 或应用调用可间接触发，远超普通
#     DDL 的「改结构」风险，故按 HIGH 处理。
#   - ALTER VIEW：改写既有视图定义会让依赖该视图的生产查询结果被静默篡改，
#     且同样隐式提交，与 ALTER TABLE / DROP VIEW 同档 HIGH（CREATE VIEW 仍按
#     普通 DDL 判 MEDIUM，保持既有行为）。
#   - DROP SERVER/TABLESPACE/LOGFILE GROUP/RESOURCE GROUP/SPATIAL REFERENCE
#     SYSTEM：删除服务端级资源、不可回滚，按 HIGH。
#   - INSTALL/UNINSTALL PLUGIN/COMPONENT：向服务端装载/卸载原生代码，HIGH。
_HIGH_RISK_DDL_PATTERN = re.compile(
    r"\b(?:"
    r"DROP\s+(?:(?:TEMPORARY|UNDO)\s+)*"
    r"(?:TABLE|DATABASE|SCHEMA|INDEX|VIEW|TRIGGER|PROCEDURE|FUNCTION|EVENT|USER|ROLE|"
    r"SERVER|TABLESPACE|LOGFILE\s+GROUP|RESOURCE\s+GROUP|SPATIAL\s+REFERENCE\s+SYSTEM)|"
    r"TRUNCATE(?:\s+TABLE)?|"
    r"ALTER\s+"
    + _DDL_MODIFIERS
    + r"(?:TABLE|VIEW|PROCEDURE|FUNCTION|TRIGGER|EVENT|SERVER|TABLESPACE|"
    r"LOGFILE\s+GROUP|RESOURCE\s+GROUP|SPATIAL\s+REFERENCE\s+SYSTEM)|"
    r"CREATE\s+" + _DDL_MODIFIERS + r"(?:PROCEDURE|FUNCTION|TRIGGER|EVENT)|"
    r"(?:UN)?INSTALL\s+(?:PLUGIN|COMPONENT))\b",
    re.IGNORECASE,
)

# 评审 M6：权限/账号类语句单独识别为高风险。
# 原实现只覆盖 DROP/TRUNCATE/ALTER TABLE，`GRANT ALL ON *.* TO ...`、
# `CREATE USER`、`SET PASSWORD` 会被判成 LOW，绕过 --allow-ddl 与人工确认。
_PRIVILEGE_PATTERN = re.compile(
    r"\b(?:GRANT\b|REVOKE\b|SET\s+PASSWORD|CREATE\s+USER|ALTER\s+USER|"
    r"DROP\s+USER|RENAME\s+USER|CREATE\s+ROLE|DROP\s+ROLE)\b",
    re.IGNORECASE,
)

# 评审 M6：CALL 可能执行存储过程里的任意 DDL/DML，文本级检查看不到内部逻辑
_CALL_STMT_PATTERN = re.compile(r"^\s*CALL\b", re.IGNORECASE)

# MySQL「隐式提交」语句（手册 Statements That Cause an Implicit Commit）。
# 它们执行时会把**当前事务先提交掉**，之后的语句再失败也无法整体回滚。
# 原实现只认 DDL，于是 `LOCK TABLES ...; DELETE ...; <出错>` 这类脚本仍被
# 事务包裹，失败后报告「事务已回滚，数据库状态 = 执行前」—— 而 LOCK 那一步
# 之后的删除可能已经落库。删数据的工具给出错误的安全承诺，比不承诺更危险。
#
# 评审 F3 按手册核对补齐：ANALYZE/OPTIMIZE/REPAIR 之外，CHECK TABLE、
# CACHE INDEX、LOAD INDEX INTO CACHE 同列于手册的隐式提交清单（都会先提交
# 当前事务），一并纳入；LOAD DATA 仅对 NDB 表隐式提交（手册明确限定），
# 对默认的 InnoDB 不成立，故不纳入，避免误伤正常批量导入。
# 另：手册规定 CREATE/DROP TEMPORARY TABLE 不隐式提交，但现有已测行为把它们
# 视为 DDL（contains_ddl=True、隐式提交 True），本次沿用既有语义不改动。
_IMPLICIT_COMMIT_PATTERN = re.compile(
    r"\b(?:LOCK\s+TABLES|UNLOCK\s+TABLES|"
    r"SET\s+AUTOCOMMIT\s*=\s*(?:1|ON|TRUE)|"
    r"(?:ANALYZE|CHECK|OPTIMIZE|REPAIR)\s+TABLE|"
    r"CACHE\s+INDEX|LOAD\s+INDEX\s+INTO\s+CACHE|"
    r"FLUSH\b|RESET\b|"
    r"START\s+TRANSACTION|BEGIN)\b",
    re.IGNORECASE,
)

# DELETE / UPDATE 语句识别（按语句切分后逐条判断 WHERE，不再依赖结尾分号）
# OCR 批次四：只认 `DELETE FROM` 会漏掉多表删除 `DELETE t1 FROM t1 JOIN t2`，
# 这类语句会抹掉 t1 全部行却被判成 LOW（连 WHERE 检查都进不去）。改为匹配动词本身。
_DELETE_STMT_PATTERN = re.compile(r"^\s*DELETE\b", re.IGNORECASE)
_UPDATE_STMT_PATTERN = re.compile(r"^\s*UPDATE\b", re.IGNORECASE)

# 字符串字面量（用于 WHERE 检测前遮蔽，避免 'where' 出现在字符串里造成漏判）
_STRING_LITERAL_PATTERN = re.compile(r"'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.)*\"")


def _has_top_level_where(stmt: str) -> bool:
    """判断语句在**最外层**是否含 WHERE 关键字。

    括号内的 WHERE 属于子查询，不能作为「已限定范围」的依据
    （如 ``UPDATE t SET a=(SELECT 1 FROM x WHERE id=1)`` 仍是全表更新）；
    字符串字面量会先被遮蔽，避免 ``SET name='where'`` 误判。

    Args:
        stmt: 单条 SQL 语句

    Returns:
        True 表示存在最外层 WHERE
    """
    masked = _STRING_LITERAL_PATTERN.sub("''", stmt).lower()
    depth = 0
    for index, ch in enumerate(masked):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and masked.startswith("where", index):
            before = masked[index - 1] if index > 0 else " "
            after = masked[index + 5 : index + 6] or " "
            if not (before.isalnum() or before == "_") and not (after.isalnum() or after == "_"):
                return True
    return False


# [EXTENSION]: 新增文件完整性检查规则时，在 validate_file_integrity 中添加检查项
# 使用方式: 添加新的 if 检查，返回 (False, "原因")
def validate_file_integrity(content: str, file_name: str) -> tuple[bool, str]:
    """校验 SQL 文件完整性。

    Returns:
        (是否通过, 失败原因或"OK")
    """
    # BOM 检测（read_text_auto 已处理，但防御性检查）
    if content.startswith("\ufeff"):
        return False, "文件包含 UTF-8 BOM"

    # 去除注释和空白后检查
    stripped = _strip_comments(content).strip()
    if not stripped:
        return False, "文件内容为空（仅含注释或空白）"

    # 语句终止符检查：SQL 内容应至少含一个分号
    # 例外：单条 DDL 如 CREATE TABLE 可能跨行但应有分号
    if ";" not in stripped:
        return False, "未找到语句终止符 ';'"

    return True, "OK"


def _strip_comments(sql: str) -> str:
    """剥离 SQL 注释（行注释 -- 和 #，块注释 /* */）。

    OCR：MySQL 只把后随空白/控制符的 ``--`` 当注释（``a--1`` 是减法），
    原实现无条件按注释切分会改写合法表达式。
    """
    # 块注释
    s = re.sub(r"/\*[\s\S]*?\*/", " ", sql)
    # 行注释：MySQL 只把后随空白/控制符的 -- 当注释（a--1 是减法）；
    # 确认是注释后剥到行尾（不能只替换 -- 本身，否则注释内容残留）
    s = re.sub(r"--[ \t][^\n]*|--$", " ", s, flags=re.MULTILINE)
    s = re.sub(r"#[^\n]*", " ", s)
    return s


_MYSQL_EXEC_COMMENT = re.compile(r"/\*![0-9]{0,5}([\s\S]*?)\*/")


def _prepare_for_scan(sql_content: str) -> str:
    """风险扫描前的预处理：遮蔽字符串字面量 + 剥离注释。

    字符串里出现的 ``drop table`` / ``where`` 不会被执行，参与匹配只会造成
    误判（把普通 SELECT 判成 HIGH，或把全表 UPDATE 判成已限定）。保留标识符
    与关键字本身不变。

    顺序必须先掩码再剥注释：反过来的话，字面量里的 ``--`` / ``#`` / ``/*``
    会被当成注释起点，把该行后面的内容整段吃掉。
    ``UPDATE t SET note='a -- b'; DROP TABLE x;`` 会退化成 ``UPDATE t SET note='a``，
    尾部 DROP 消失，DDL 闸门随之被绕过。

    OCR：``/*!50000 DROP TABLE t */`` 是 MySQL **真正执行**的可执行注释，
    直接剥掉会让其中的语句对 DDL/黑名单检查隐形。这里把注释体提取出来
    拼回扫描文本，使其同样进入风险匹配。
    """
    masked = _STRING_LITERAL_PATTERN.sub("''", sql_content)
    if "/*!" in masked:
        extracted = " ".join(_MYSQL_EXEC_COMMENT.findall(masked))
        masked = _MYSQL_EXEC_COMMENT.sub(" ", masked)
        if extracted.strip():
            masked = masked + " " + extracted
    return _strip_comments(masked)


# [EXTENSION]: 新增风险识别规则时，在 classify_risk 中添加检测模式
# 使用方式: 添加新的正则模式和 hits.append() 调用，返回 RISK_HIGH
def classify_risk(sql_content: str) -> tuple[str, list[str]]:
    """识别 SQL 内容的风险级别。

    Returns:
        (风险级别, 命中的风险描述列表)
    """
    hits: list[str] = []
    medium_hits: list[str] = []
    stripped = _prepare_for_scan(sql_content)

    # 高风险：DROP / TRUNCATE / ALTER TABLE
    for m in _HIGH_RISK_DDL_PATTERN.finditer(stripped):
        hits.append("{}".format(m.group(0)))

    # 评审 M6：权限/账号语句（提权面）按高风险处理
    for m in _PRIVILEGE_PATTERN.finditer(stripped):
        hits.append("权限/账号语句: {}".format(re.sub(r"\s+", " ", m.group(0)).upper()))

    # 高风险：DELETE / UPDATE 无 WHERE
    # 按语句切分后逐条判断，末句不带分号也能命中（评审 P1-3）
    for stmt in split_statements(sql_content):
        if _DELETE_STMT_PATTERN.match(stmt):
            if not _has_top_level_where(stmt):
                hits.append("DELETE 无 WHERE")
        elif _UPDATE_STMT_PATTERN.match(stmt):
            if not _has_top_level_where(stmt):
                hits.append("UPDATE 无 WHERE")
        elif _CALL_STMT_PATTERN.match(stmt):
            # 评审 M6：存储过程内部逻辑不可见，至少按中风险处理
            medium_hits.append("CALL 存储过程（内部语句不可见）")

    if hits:
        return RISK_HIGH, hits
    if medium_hits:
        return RISK_MEDIUM, medium_hits
    if _DDL_PATTERN.search(stripped):
        return RISK_MEDIUM, ["DDL 语句"]
    return RISK_LOW, []


# [EXTENSION]: 新增 DDL 类型时，更新 _DDL_PATTERN 正则
# 使用方式: 在 _DDL_PATTERN 中添加新的 DDL 关键字
def contains_ddl(sql_content: str) -> bool:
    """检测 SQL 是否包含 DDL 语句（隐式提交，事务不可回滚）。"""
    return bool(_DDL_PATTERN.search(_prepare_for_scan(sql_content)))


def has_implicit_commit(sql_content: str) -> bool:
    """检测是否含**任何**会提前提交事务的语句（DDL + 隐式提交类）。

    与 :func:`contains_ddl` 的区别：后者用于「必须显式 --allow-ddl」的硬拦截，
    这里用于「还能不能承诺回滚」的判定。锁表、改 autocommit、ANALYZE/FLUSH
    这类语句不会改表结构，不该被 DDL 闸门拦住，但一旦出现就必须放弃事务包裹，
    否则失败时会谎报「已回滚」。

    Args:
        sql_content: SQL 文本

    Returns:
        True 表示存在隐式提交语句，调用方不应再承诺整体回滚
    """
    scanned = _prepare_for_scan(sql_content)
    return bool(_DDL_PATTERN.search(scanned) or _IMPLICIT_COMMIT_PATTERN.search(scanned))


def split_statements(sql_content: str) -> list[str]:
    """粗略切分 SQL 语句（按分号）。

    用于计数和语法校验。切分前先遮蔽字符串字面量，否则
    ``UPDATE t SET a='x;y' WHERE id=1`` 会被切成两半，前半段缺 WHERE 被误判
    HIGH、后半段又被送去 EXPLAIN 报出并不存在的语法错误。
    """
    masked = _STRING_LITERAL_PATTERN.sub("''", sql_content)
    stripped = _strip_comments(masked)
    stmts = [s.strip() for s in stripped.split(";") if s.strip()]
    return stmts


def _is_infra_error(message: str) -> bool:
    """判断 EXPLAIN 失败是否为连接/环境类基础设施异常（OCR 批次二十七）。

    这类失败不代表 SQL 语法有问题，不应像真实语法错误一样阻断整个脚本。
    """
    markers = (
        "can't connect",
        "connection refused",
        "lost connection",
        "access denied",
        "unknown mysql server host",
        "timed out",
        "timeout",
        "command not found",
        "no such file",
        "error 2003",
        "error 1045",
        "error 1049",
    )
    text = str(message or "").lower()
    return any(marker in text for marker in markers)


def validate_syntax(task: dict[str, Any], sql_content: str, timeout: int = 30) -> tuple[bool, str]:
    """通过 EXPLAIN 校验 SQL 语法（仅校验首条语句）。

    Args:
        task: 含 login_path/database/charset
        sql_content: SQL 文本
        timeout: EXPLAIN 超时秒数

    Returns:
        (是否通过, 错误信息或"OK")
    """
    stmts = split_statements(sql_content)
    if not stmts:
        return False, "无可执行语句"

    first = stmts[0]
    # DDL 语句 EXPLAIN 不可用，跳过语法校验（依赖执行阶段反馈）
    if _DDL_PATTERN.search(first):
        return True, "DDL 语句跳过 EXPLAIN 校验"

    # EXPLAIN 仅对 SELECT/INSERT/UPDATE/DELETE/REPLACE 有效
    # OCR 批次二十七：白名单原先按「首词」取关键字——CTE 前缀（WITH cte AS
    # (...) DELETE ...）取到 WITH、括号开头的语句取到 (，都被当成「非 DML」
    # 跳过 EXPLAIN 校验且不做任何语法检查。改用正则识别（允许前导括号），
    # 命中仍把整条语句送 EXPLAIN。
    if not re.match(
        r"^\s*\(?\s*(WITH|SELECT|INSERT|UPDATE|DELETE|REPLACE)\b", first, re.IGNORECASE
    ):
        return True, "非 DML 语句跳过 EXPLAIN 校验"

    try:
        # 动态导入 dml_runner（避免循环依赖，评审 P2-8 样板收敛）
        _dml_runner = import_sibling("dml_runner")
        executor, import_err = _dml_runner._import_executor()
        if executor is None:
            safe_print("[i] 未集成 execute_sql 模块（{}），跳过语法校验".format(import_err))
            return True, "SKIP"
        # 复用 execute_sql 模块的 mysql 查询能力
        explain_sql = "EXPLAIN {}".format(first)
        ok, _, stderr = executor.run_mysql_query(task, explain_sql, timeout=timeout)
        if not ok:
            # OCR 批次二十七：区分基础设施异常与真实语法错误——连不上主机、
            # 认证失败、超时等瞬时问题不再判定为「语法校验失败」硬阻断，
            # 改为「无法校验」放行并留下说明（fail-open 但有日志）。
            if _is_infra_error(stderr):
                safe_print(
                    "[i] EXPLAIN 无法执行（基础设施异常，跳过校验）: {}".format(
                        str(stderr or "")[:150]
                    )
                )
                return True, "无法校验（连接/环境异常）: {}".format(str(stderr or "")[:120])
            return False, stderr or "EXPLAIN 失败"
        return True, "OK"
    except ImportError:
        # 独立运行（不在 xhm 包内）时跳过
        safe_print("[i] 未集成 execute_sql 模块，跳过语法校验")
        return True, "SKIP"
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        LookupError,
        subprocess.SubprocessError,
        XhmError,
    ) as exc:
        return False, "校验异常: {}".format(exc)
