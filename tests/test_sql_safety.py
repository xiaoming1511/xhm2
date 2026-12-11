# -*- coding: utf-8 -*-
"""SQL 安全校验回归测试（SELECT 白名单 / 危险模式 / 库表名）。"""

import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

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
            sql_safety.validate_sql_safety("SELECT * FROM t INTO/**/OUTFILE '/tmp/x'", "t")
        )

    def test_literal_containing_comment_marker_allowed(self):
        """字符串字面量里的 -- / # / /*! 是数据，不应误判成注释。"""
        for sql in (
            "SELECT * FROM t WHERE a = '--x'",
            "SELECT * FROM t WHERE a = '#x'",
            "SELECT * FROM t WHERE a = '/*! x */'",
        ):
            with self.subTest(sql=sql):
                self.assertTrue(sql_safety.validate_sql_safety(sql, "t"))

    def test_hint_still_allowed(self):
        """优化 hint /*+ ... */ 不是可执行注释，仍应放行。"""
        self.assertTrue(
            sql_safety.validate_sql_safety("SELECT /*+ leading(b) use_nl(a) */ * FROM t", "t")
        )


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
        self.assertTrue(
            sql_safety.validate_sql_safety("SELECT * FROM t WHERE name = 'O\\'Brien'", "test")
        )


class AnsiQuotesBypassTest(unittest.TestCase):
    """ANSI_QUOTES 下双引号是标识符，不能借引号逃过禁用关键字/函数黑名单。

    MySQL 8.0 语法 ``function_call_generic: IDENT_sys '(' ...`` 且
    ``IDENT_sys: IDENT | IDENT_QUOTED``；ANSI_QUOTES 下词法器把 ``"..."``
    产出为 IDENT_QUOTED，因此 ``SELECT "load_file"('/etc/passwd')`` 是真实
    函数调用，而不是字符串后跟括号（默认模式下那种写法是语法错误）。
    """

    BYPASSES = [
        # 双引号库名/表名：默认掩码会把 "information_schema" 当字面量藏起来
        'SELECT * FROM "information_schema".tables',
        'SELECT * FROM "mysql"."user"',
        'SELECT * FROM mysql."user"',
        'SELECT * FROM "mysql".user',
        'SELECT * FROM "information_schema"/*x*/.tables',
        # 带引号的禁用函数名
        "SELECT \"load_file\"('/etc/passwd')",
        "SELECT \"load_file\" ('/etc/passwd')",
        'SELECT "sleep"(10)',
        # 双引号标识符内含单引号：不能被单引号字面量解析吞掉后面的函数调用
        'SELECT "x\'", "load_file"(\'/etc/passwd\')',
        # 单引号边界按 NO_BACKSLASH_ESCAPES 解释时，双引号标识符会逃出字符串
        "SELECT 'x\\' , \"information_schema\".tables'",
    ]

    KNOWN_GOOD = [
        # 默认 sql_mode 下合法的双引号字符串：内容只是数据，必须保持可用
        'SELECT * FROM t WHERE name = "O\'Brien"',
        'SELECT * FROM t WHERE note = "drop table x"',
        'SELECT * FROM t WHERE a = "union"',
        'SELECT * FROM t WHERE a = "information_schema"',
        'SELECT * FROM t WHERE a = "load_file"',
        # ANSI_QUOTES 下合法的双引号标识符（普通列引用/限定列名）
        'SELECT "col" FROM t',
        'SELECT t."col" FROM t',
        'SELECT * FROM "db"."tbl"',
    ]

    @staticmethod
    def _full_validate(sql):
        """生产链路 task_preparer 同时调用两个校验器，任一拒绝即不执行。"""
        return sql_safety.validate_sql_safety(sql, "test") and sql_safety.validate_sql_functions(
            sql, "test"
        )

    def test_function_blacklist_bypass_blocked(self):
        """禁用库名/函数名在 ANSI_QUOTES 语义下必须命中黑名单。"""
        for sql in self.BYPASSES:
            with self.subTest(sql=sql):
                self.assertFalse(sql_safety.validate_sql_functions(sql, "test"))

    def test_full_validation_blocks_bypass(self):
        for sql in self.BYPASSES:
            with self.subTest(sql=sql):
                self.assertFalse(self._full_validate(sql))

    def test_default_mode_double_quoted_strings_allowed(self):
        """不能误伤默认 sql_mode 下合法的双引号字符串与普通标识符引用。"""
        for sql in self.KNOWN_GOOD:
            with self.subTest(sql=sql):
                self.assertTrue(sql_safety.validate_sql_safety(sql, "test"))
                self.assertTrue(sql_safety.validate_sql_functions(sql, "test"))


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


class AnsiTokenizationTest(unittest.TestCase):
    """ANSI_QUOTES 词法辅助函数（_ansi_tokens 拆分后的针对性回归）。"""

    def test_tokens_cover_identifiers_comments_and_separators(self):
        tokens = sql_safety._ansi_tokens('a."b".c(1) /*x*/ "d"', True)
        self.assertEqual(
            tokens,
            [
                ("ident", "a", False),
                ("dot", "", False),
                ("ident", "b", True),
                ("dot", "", False),
                ("ident", "c", False),
                ("lparen", "", False),
                ("ident", "1", False),
                ("sep", ")", False),
                ("ident", "d", True),
            ],
        )

    def test_doubled_quotes_in_identifiers(self):
        # ANSI_QUOTES："" 表示字面双引号；反引号同理用 `` 转义
        self.assertEqual(sql_safety._scan_quoted_ident('"a""b"', 0, '"'), ('a"b', 6))
        self.assertEqual(sql_safety._scan_quoted_ident("`a``b`", 0, "`"), ("a`b", 6))
        self.assertEqual(
            sql_safety._scan_quoted_ident('"unterminated', 0, '"'), ("unterminated", 13)
        )

    def test_single_quoted_literal_is_separator_for_both_modes(self):
        for backslash_escapes in (True, False):
            tokens = sql_safety._ansi_tokens('\'x"y\' "z"', backslash_escapes)
            self.assertEqual(tokens, [("sep", "?", False), ("ident", "z", True)])

    def test_line_comment_requires_whitespace(self):
        # `--` 后无空白是减法；`#` 任意位置开始注释
        self.assertEqual(
            sql_safety._ansi_tokens("a--1", True)[1:],
            [("sep", "-", False), ("sep", "-", False), ("ident", "1", False)],
        )
        self.assertEqual(
            sql_safety._ansi_tokens("a -- c\nb", True),
            [("ident", "a", False), ("ident", "b", False)],
        )
        self.assertEqual(
            sql_safety._ansi_tokens("a # c\nb", True),
            [("ident", "a", False), ("ident", "b", False)],
        )

    def test_block_comment_and_unterminated_comment(self):
        self.assertEqual(
            sql_safety._ansi_tokens("a/*x*/b", True), [("ident", "a", False), ("ident", "b", False)]
        )
        self.assertEqual(sql_safety._ansi_tokens("a/*x", True), [("ident", "a", False)])

    def test_helper_reference_collection_still_matches_blacklist(self):
        refs = sql_safety._ansi_quoted_references("SELECT \"load_file\"('/etc/passwd')")
        self.assertIn("load_file(", refs)
        refs = sql_safety._ansi_quoted_references('SELECT * FROM "information_schema".tables')
        self.assertIn("information_schema.tables", refs)

    def test_skip_single_quoted_boundaries(self):
        # 默认模式：反斜杠转义引号；NO_BACKSLASH_ESCAPES：引号在此闭合
        self.assertEqual(sql_safety._skip_single_quoted("'x\\'y'", 0, True), 6)
        self.assertEqual(sql_safety._skip_single_quoted("'x\\'y'", 0, False), 4)
        self.assertEqual(sql_safety._skip_single_quoted("'unterminated", 0, True), 13)


def _run_with_captured_output(func, sql, label="test"):
    """执行校验函数并捕获 safe_print 输出，返回 (结果, 用户可见文案)。"""
    output = io.StringIO()
    with redirect_stdout(output):
        allowed = func(sql, label)
    return allowed, output.getvalue()


class FunctionCheckerPathsTest(unittest.TestCase):
    """函数黑名单校验器本身的边界路径（生产链路会直接调用这两条分支）。"""

    def test_executable_comment_rejected_before_normalization(self):
        """独立扩展点也必须先拦截可执行注释，否则内容会被规范化藏起来。"""
        allowed, output = _run_with_captured_output(
            sql_safety.validate_sql_functions,
            "SELECT /*!50000 load_file('/etc/passwd') */ 1",
        )
        self.assertFalse(allowed)
        self.assertIn("安全拒绝", output)
        self.assertIn("含 MySQL 可执行注释", output)
        self.assertIn("test", output)  # label 出现在用户可见告警里

    def test_empty_blacklist_is_a_noop(self):
        """配置未给出禁用项时直接放行，不应误杀任何 SQL。"""
        with mock.patch("modules.sql.execute_sql.config.disallow_functions", return_value=[]):
            allowed, output = _run_with_captured_output(
                sql_safety.validate_sql_functions, "DROP TABLE t"
            )
        self.assertTrue(allowed)
        self.assertEqual(output, "")

    def test_clickhouse_blacklist_rejects_dangerous_function(self):
        """ClickHouse 黑名单走同一实现，报错文案要指出命中的函数名。"""
        allowed, output = _run_with_captured_output(
            sql_safety.validate_ch_functions, "SELECT * FROM url('http://example.com')", "ch"
        )
        self.assertFalse(allowed)
        self.assertIn("安全拒绝", output)
        self.assertIn("禁止函数 'url'", output)

    def test_clickhouse_blacklist_allows_normal_sql(self):
        allowed, output = _run_with_captured_output(
            sql_safety.validate_ch_functions, "SELECT count() FROM t", "ch"
        )
        self.assertTrue(allowed)
        self.assertEqual(output, "")

    def test_doubled_single_quote_inside_literal_is_data(self):
        """SQL 标准 `''` 表示字面量内的单引号，不能让后续内容逃出字符串。"""
        allowed, output = _run_with_captured_output(
            sql_safety.validate_sql_functions, "SELECT * FROM t WHERE a = 'it''s'"
        )
        self.assertTrue(allowed)
        self.assertEqual(output, "")

    def test_backtick_quoted_function_name_still_matches_blacklist(self):
        """反引号在 MySQL 中是标识符，`` `load_file`(...) `` 是真实函数调用。"""
        allowed, output = _run_with_captured_output(
            sql_safety.validate_sql_functions, "SELECT `load_file`('/etc/passwd')"
        )
        self.assertFalse(allowed)
        # 规范化不剥离反引号，函数调用形式下退化为标识符命中；
        # 关键是必须拒绝且在文案里点名 load_file。
        self.assertIn("安全拒绝", output)
        self.assertIn("'load_file'", output)

    def test_backtick_identifier_is_tokenized(self):
        tokens = sql_safety._ansi_tokens("`a``b`", True)
        self.assertEqual(tokens, [("ident", "a`b", False)])


class ApplyHintTest(unittest.TestCase):
    """hint 注入是纯字符串变换，覆盖空 hint / SELECT / 非 SELECT 三条路径。"""

    def test_empty_hint_returns_sql_unchanged(self):
        sql = "SELECT * FROM t"
        self.assertEqual(sql_safety.apply_hint(sql, ""), sql)

    def test_hint_inserted_after_select_keyword(self):
        hint = "/*+ MAX_EXECUTION_TIME(1000) */"
        self.assertEqual(
            sql_safety.apply_hint("SELECT * FROM t", hint),
            "SELECT /*+ MAX_EXECUTION_TIME(1000) */ * FROM t",
        )
        # 小写与带前导空白的 SELECT 同样注入，且保留原有空白
        self.assertEqual(
            sql_safety.apply_hint("  select 1", hint),
            "  select /*+ MAX_EXECUTION_TIME(1000) */ 1",
        )

    def test_non_select_sql_returned_unchanged(self):
        sql = "UPDATE t SET a = 1"
        self.assertEqual(sql_safety.apply_hint(sql, "/*+ H */"), sql)


if __name__ == "__main__":
    unittest.main()
