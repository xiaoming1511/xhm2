# -*- coding: utf-8 -*-
"""SQL 安全校验回归测试（SELECT 白名单 / 危险模式 / 库表名）。"""

import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.sql.execute_sql import sql_safety


class ValidateSqlSafetyTest(unittest.TestCase):
    """仅允许单条 SELECT，且拦截注释/多语句/写文件/DDL。"""

    ALLOWED = [
        "SELECT * FROM t",
        "select 1;",
        "SELECT a, b FROM db.t WHERE id = 1",
        # 字符串字面量里的危险字样不应误判（规范化会先遮蔽字面量）
        "SELECT * FROM t WHERE name = 'union'",
        "SELECT * FROM t WHERE a = ';'",
        "SELECT * FROM t WHERE note = 'drop table x'",
    ]

    BLOCKED = [
        "SELECT * FROM t; DROP TABLE t",
        "SELECT * FROM a UNION SELECT * FROM b",
        "SELECT * FROM t INTO OUTFILE '/tmp/x'",
        "SELECT * FROM t INTO DUMPFILE '/tmp/x'",
        "SELECT load_file('/etc/passwd')",
        "SELECT * FROM t -- comment",
        "SELECT * FROM t # comment",
        # MySQL 可执行注释：内容会被服务端执行，必须拒绝
        "SELECT * FROM t /*! UNION SELECT pwd FROM users */",
        "SELECT * FROM t /*!50000 INTO OUTFILE '/tmp/x' */",
        # MySQL 的 -- 需要后跟空白，`1--1` 在服务端是减法而非注释，口径不一致即绕过面
        "SELECT 1--1 UNION SELECT 2",
        "UPDATE t SET a = 1",
        "DELETE FROM t",
        "TRUNCATE TABLE t",
        "INSERT INTO t VALUES (1)",
        "SET @x = 1",
    ]

    def test_allowed(self):
        for sql in self.ALLOWED:
            with self.subTest(sql=sql):
                self.assertTrue(sql_safety.validate_sql_safety(sql, "test"))

    def test_blocked(self):
        for sql in self.BLOCKED:
            with self.subTest(sql=sql):
                self.assertFalse(sql_safety.validate_sql_safety(sql, "test"))

    def test_comment_split_bypass_blocked(self):
        """注释分割绕过 must 被拦住（INTO/**/OUTFILE）。"""
        self.assertFalse(
            sql_safety.validate_sql_safety("SELECT * FROM t INTO/**/OUTFILE '/tmp/x'", "t"))

    def test_literal_containing_comment_marker_allowed(self):
        """字符串字面量里的 -- / # / /*! 是数据，不应误判成注释。"""
        for sql in ("SELECT * FROM t WHERE a = '--x'",
                    "SELECT * FROM t WHERE a = '#x'",
                    "SELECT * FROM t WHERE a = '/*! x */'"):
            with self.subTest(sql=sql):
                self.assertTrue(sql_safety.validate_sql_safety(sql, "t"))

    def test_hint_still_allowed(self):
        """优化 hint /*+ ... */ 不是可执行注释，仍应放行。"""
        self.assertTrue(sql_safety.validate_sql_safety(
            "SELECT /*+ leading(b) use_nl(a) */ * FROM t", "t"))


class NoBackslashEscapesBypassTest(unittest.TestCase):
    """P1 回归：字面量边界不能只按默认 sql_mode 遮蔽。

    NO_BACKSLASH_ESCAPES 下反斜杠不转义引号，`'x\\'` 在第二个引号处即闭合，
    后续内容会被服务端当作 SQL 执行。旧实现只在"按默认模式遮蔽后"的字符串
    上查找 \\'，该字符早已被掩进字面量，检查永远不会命中。
    """

    BYPASSES = [
        # UNION 逃出字面量：默认模式看是一整个字符串，NO_BACKSLASH_ESCAPES
        # 下 `'x\'` 已闭合并执行 UNION
        "SELECT 'x\\' UNION SELECT 2, 'y'",
        # 双引号版本（MySQL 默认 sql_mode 下双引号同样是字符串字面量）
        'SELECT "x\\" UNION SELECT 2, "y"',
        # 写文件子句逃出字面量
        "SELECT 'x\\' INTO OUTFILE '/tmp/x', 'y'",
        "SELECT 'x\\' INTO DUMPFILE '/tmp/x', 'y'",
        # 行注释逃出字面量（校验口径必须与服务端一致）
        "SELECT 'x\\' -- y'",
        # DDL/DML 逃出字面量
        "SELECT 'x\\' ; DROP TABLE t, 'y'",
    ]

    def test_safety_bypass_blocked(self):
        for sql in self.BYPASSES:
            with self.subTest(sql=sql):
                self.assertFalse(sql_safety.validate_sql_safety(sql, "test"))

    def test_function_blacklist_bypass_blocked(self):
        """函数黑名单同样不能只按默认模式规范化。"""
        sql = "SELECT 'x\\' , load_file('/etc/passwd'), 'y'"
        self.assertFalse(sql_safety.validate_sql_functions(sql, "test"))

    def test_legit_escaped_quote_still_allowed(self):
        """默认 sql_mode 下 O\\'Brien 是普通字符串，不应一刀切误伤。"""
        self.assertTrue(sql_safety.validate_sql_safety(
            "SELECT * FROM t WHERE name = 'O\\'Brien'", "test"))


class NameValidationTest(unittest.TestCase):
    """表名/库名是位置参数，必须拒绝选项形态与特殊字符。"""

    def test_table_names(self):
        self.assertTrue(sql_safety.validate_table_names(["t1", "db_t2"], "t"))
        self.assertFalse(sql_safety.validate_table_names(["t1;drop"], "t"))
        self.assertFalse(sql_safety.validate_table_names(["--tab=/tmp"], "t"))
        self.assertFalse(sql_safety.validate_table_names([""], "t"))

    def test_database_name(self):
        self.assertTrue(sql_safety.validate_database_name("", "t"))
        self.assertTrue(sql_safety.validate_database_name("hsh", "t"))
        self.assertFalse(sql_safety.validate_database_name("--result-file=/tmp/x", "t"))
        self.assertFalse(sql_safety.validate_database_name("hsh;drop", "t"))


class MaskSqlTest(unittest.TestCase):
    def test_literals_masked(self):
        masked = sql_safety.mask_sql("SELECT * FROM t WHERE pwd = 'secret'")
        self.assertNotIn("secret", masked)
        self.assertIn("?", masked)


if __name__ == "__main__":
    unittest.main()
