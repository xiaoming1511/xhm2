#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""param_core 关键路径：SQL 拼装/转义、参数校验、命令执行与 ParamOps 编排。"""

import contextlib
import io
import json
import os
import sys
import unittest
from unittest import mock

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from common.exceptions import MySQLQueryError, ValidationError
from modules.sql import param_core as pc


class SqlQuoteTest(unittest.TestCase):
    def test_backslash_before_quote(self):
        self.assertEqual(pc.sql_quote("a\\'b"), "'a\\\\''b'")

    def test_plain_and_quote_doubling(self):
        self.assertEqual(pc.sql_quote("value"), "'value'")
        self.assertEqual(pc.sql_quote("it's"), "'it''s'")

    def test_non_string_converted(self):
        self.assertEqual(pc.sql_quote(123), "'123'")


class ValidateParamNameTest(unittest.TestCase):
    def test_accepts_allowed_shapes(self):
        for name in ("A1", "abc-1_2", "_leading"):
            pc.validate_paramname(name)

    def test_rejects_trailing_newline(self):
        with self.assertRaises(ValidationError):
            pc.validate_paramname("users\n")

    def test_rejects_empty_space_and_unicode(self):
        for name in ("", "a b", "中文", "a'b", "a;b"):
            with self.assertRaises(ValidationError, msg=repr(name)):
                pc.validate_paramname(name)


class ValidateParamValueTest(unittest.TestCase):
    def test_accepts_plain_and_custom_length(self):
        pc.validate_paramvalue("plain value")
        pc.validate_paramvalue("x" * 5, max_len=5)

    def test_rejects_over_custom_length(self):
        with self.assertRaises(ValidationError) as ctx:
            pc.validate_paramvalue("x" * 6, max_len=5)
        self.assertIn("超长", str(ctx.exception))

    def test_rejects_control_characters(self):
        for ch in ("\n", "\x00", "\x7f"):
            with self.assertRaises(ValidationError, msg=repr(ch)):
                pc.validate_paramvalue("a" + ch + "b")

    def test_rejects_forbidden_tokens(self):
        for token in pc.PARAMVALUE_FORBIDDEN:
            with self.assertRaises(ValidationError, msg=repr(token)):
                pc.validate_paramvalue("a" + token + "b")


class NormalizeTest(unittest.TestCase):
    def test_types_and_case_policy(self):
        self.assertEqual(pc.normalize_paramvalue("123"), ("123", "NUM"))
        self.assertEqual(pc.normalize_paramvalue("abc|Def"), ("abc|Def", "CODE"))
        self.assertEqual(
            pc.normalize_paramvalue("abc|Def", uppercase_codes=True), ("ABC|DEF", "CODE")
        )
        self.assertEqual(pc.normalize_paramvalue("hello world"), ("hello world", "STR"))

    def test_empty_rejected(self):
        with self.assertRaises(ValidationError):
            pc.normalize_paramvalue("   ")


class BuildSqlTest(unittest.TestCase):
    def test_query_sql_is_single_statement(self):
        sql = pc.build_query_sql("SWITCH", table="T", sep="|")
        self.assertTrue(sql.endswith(";"))
        self.assertEqual(sql.count(";"), 1)
        self.assertIn("WHERE PARAMNAME = 'SWITCH'", sql)
        self.assertIn("FROM T", sql)

    def test_query_sql_escapes_quotes_in_separator(self):
        sql = pc.build_query_sql("SWITCH", table="T", sep="|'")
        self.assertIn("'|'''", sql)

    def test_update_sql_quotes_value_and_semicolons(self):
        sql = pc.build_update_sql("S", "007", table="T", sep="|")
        self.assertIn("SET PARAMVALUE = '007'", sql)
        self.assertIn("COMMIT;", sql)
        self.assertEqual(sql.count(";"), 3)

    def test_update_sql_uppercase_codes(self):
        sql = pc.build_update_sql("S", "abc", table="T", sep="|", uppercase_codes=True)
        self.assertIn("SET PARAMVALUE = 'ABC'", sql)

    def test_sanitize_col_wraps_replace(self):
        self.assertEqual(pc.sanitize_col("COL", "'|'"), "REPLACE(COL, '|', ' ')")


class ParseAndFormatTest(unittest.TestCase):
    def test_parse_rows_strips_and_drops_blank(self):
        rows = pc.parse_rows("A | desc | 1\n\nno-sep\nB|d|2\n", "|")
        self.assertEqual(rows, [["A", "desc", "1"], ["B", "d", "2"]])

    def test_format_switch_empty(self):
        self.assertEqual(pc.format_switch([]), "(无数据)")

    def test_format_switch_pads_short_rows(self):
        text = pc.format_switch([["名称", "内容"]])
        self.assertIn("开关名称：名称", text)
        self.assertIn("当前值：", text)

    def test_format_switch_blocks_separated(self):
        text = pc.format_switch([["A", "a", "1"], ["B", "b", "2"]])
        self.assertIn("A", text)
        self.assertIn("B", text)
        self.assertEqual(text.count("开关名称："), 2)


class RunSqlCommandTest(unittest.TestCase):
    def test_success_returns_stdout(self):
        with mock.patch.object(pc, "run_command", return_value=(True, "out", "")):
            self.assertEqual(pc.run_sql_command(["mysql"]), "out")

    def test_failure_raises_with_streams(self):
        with mock.patch.object(pc, "run_command", return_value=(False, "partial", "boom")):
            with self.assertRaises(MySQLQueryError) as ctx:
                pc.run_sql_command(["mysql"])
        self.assertEqual(ctx.exception.context["stdout"], "partial")
        self.assertEqual(ctx.exception.context["stderr"], "boom")

    def test_forwards_timeout_env_and_stdin(self):
        with mock.patch.object(pc, "run_command", return_value=(True, "", "")) as run:
            pc.run_sql_command(["mysql"], timeout=3, env={"A": "1"}, stdin_data="SQL")
        run.assert_called_once_with(["mysql"], timeout=3, env={"A": "1"}, stdin_data="SQL")


class _FakeOps:
    """构造 ParamOps 的公共夹具：收集渲染结果。"""

    def __init__(self, run_sql=None, uppercase_codes=False):
        self.rendered = []
        self.run_sql = run_sql or (lambda sql: "A|desc|1\n")
        self.usage_called = 0
        self.ops = pc.ParamOps(
            run_sql=self.run_sql,
            render=self._render,
            table="T",
            sep="|",
            command="query",
            uppercase_codes=uppercase_codes,
            usage=self._usage,
        )

    def _render(self, rows, headers):
        self.rendered.append((rows, headers))

    def _usage(self):
        self.usage_called += 1


class ParamOpsTest(unittest.TestCase):
    def test_build_query_delegates_to_table_and_sep(self):
        ops = _FakeOps().ops
        sql = ops.build_query_sql("S")
        self.assertIn("FROM T", sql)
        self.assertIn("PARAMNAME = 'S'", sql)

    def test_build_update_delegates_uppercase_policy(self):
        ops = _FakeOps(uppercase_codes=True).ops
        self.assertIn("PARAMVALUE = 'ABC'", ops.build_update_sql("S", "abc"))

    def test_query_validates_paramname(self):
        with self.assertRaises(ValidationError):
            _FakeOps().ops.query("bad name")

    def test_query_returns_parsed_rows(self):
        self.assertEqual(_FakeOps().ops.query("S"), [["A", "desc", "1"]])

    def test_update_empty_readback_raises(self):
        with self.assertRaises(ValidationError) as ctx:
            _FakeOps(run_sql=lambda sql: "").ops.update("S", "1")
        self.assertIn("不存在", str(ctx.exception))

    def test_update_returns_readback(self):
        self.assertEqual(_FakeOps().ops.update("S", "1"), [["A", "desc", "1"]])


class ParamOpsRunTest(unittest.TestCase):
    def _run(self, argv, fake=None):
        fake = fake or _FakeOps()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            fake.ops.run(argv)
        return fake, buffer.getvalue()

    def test_query_action_renders_rows(self):
        fake, _ = self._run(["query", "S"])
        self.assertEqual(len(fake.rendered), 1)
        self.assertEqual(fake.rendered[0][0], [["A", "desc", "1"]])
        self.assertEqual(fake.rendered[0][1], pc.PARAM_COLUMNS)

    def test_json_query_emits_structured_output(self):
        _, out = self._run(["q", "S", "--json"])
        payload = json.loads(out)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["data"]["rows"], [["A", "desc", "1"]])
        self.assertEqual(payload["command"], "query")

    def test_update_action_renders(self):
        fake, _ = self._run(["update", "S", "1"])
        self.assertEqual(fake.rendered[0][0], [["A", "desc", "1"]])

    def test_json_update(self):
        _, out = self._run(["u", "S", "1", "--json"])
        payload = json.loads(out)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["data"]["headers"], pc.PARAM_COLUMNS)

    def test_missing_arguments_prints_usage(self):
        with self.assertRaises(ValidationError) as ctx:
            self._run(["query"])
        self.assertIn("参数不足", str(ctx.exception))

    def test_update_requires_three_arguments(self):
        with self.assertRaises(ValidationError) as ctx:
            self._run(["update", "S"])
        self.assertIn("需要 3 个参数", str(ctx.exception))

    def test_unknown_action(self):
        with self.assertRaises(ValidationError) as ctx:
            self._run(["delete", "S"])
        self.assertIn("未知操作", str(ctx.exception))


class BuildUsageTest(unittest.TestCase):
    def test_usage_lines(self):
        lines = pc.build_usage("q.py", json_flag=True)
        text = "\n".join(lines)
        self.assertIn("python3 q.py query", text)
        self.assertIn("python3 q.py update", text)
        self.assertIn("[--json]", text)

    def test_usage_without_json_flag(self):
        text = "\n".join(pc.build_usage("q.py"))
        self.assertNotIn("[--json]", text)


if __name__ == "__main__":
    unittest.main()
