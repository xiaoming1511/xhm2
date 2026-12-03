#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""queryAndUpdate_sql 的注入防线回归用例。

这个模块直接拼 SQL 去改生产参数表（MCI_SA_SYSTEMPARAM），第一轮评审修过它的
注入漏洞（白名单 + sql_quote 先转义反斜杠），但此前**零测试覆盖** —— 也就是说
修好的防线没有回归保护，谁改一句就可能悄悄退回去。
"""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common.utils import ValidationError
from modules.sql.yuan import queryAndUpdate_sql as Q


def _fake_config(sep="|", table="MCI_SA_SYSTEMPARAM"):
    return SimpleNamespace(SEP=sep, TABLE=table)


class ParamNameTest(unittest.TestCase):
    """PARAMNAME 只允许字母数字下划线连字符。"""

    def test_accepts_normal_names(self):
        for name in ("PHOTO_OUTOCHECK_SWITCH", "abc-1_2", "A1"):
            Q.validate_paramname(name)  # 不抛即通过

    def test_rejects_injection_shapes(self):
        bad = ["a'b", "a;b", "a b", "a\\b", "a|b", "a\nb", "", "a/*b", "中文"]
        for name in bad:
            with self.assertRaises(ValidationError, msg=repr(name)):
                Q.validate_paramname(name)


class ParamValueTest(unittest.TestCase):
    """PARAMVALUE 必须在拼 SQL 前拦住能突破字面量的字符。"""

    def test_accepts_plain_values(self):
        for value in ("1", "2|3", "PHOTO_SWITCH_ON", "hello world", "中文值"):
            Q.validate_paramvalue(value)

    def test_rejects_each_forbidden_token(self):
        # 每个 token 单独验证：漏掉任何一个都能让字面量越界
        for token in ("\\", "'", '"', ";", "--", "#", "/*", "*/"):
            with self.assertRaises(ValidationError, msg=repr(token)):
                Q.validate_paramvalue("a{}b".format(token))

    def test_rejects_control_characters(self):
        for ch in ("\n", "\r", "\t", "\x00", "\x1b", "\x7f"):
            with self.assertRaises(ValidationError, msg=repr(ch)):
                Q.validate_paramvalue("a{}b".format(ch))

    def test_rejects_overlong(self):
        Q.validate_paramvalue("a" * Q._PARAMVALUE_MAX_LEN)
        with self.assertRaises(ValidationError):
            Q.validate_paramvalue("a" * (Q._PARAMVALUE_MAX_LEN + 1))

    def test_classic_payloads(self):
        for payload in (
            "1; DROP TABLE t",
            "x' OR '1'='1",
            "x\\' OR 1=1 --",
            "x' UNION SELECT 1,2,3 --",
            "/*!50000 DROP TABLE t */",
        ):
            with self.assertRaises(ValidationError, msg=repr(payload)):
                Q.validate_paramvalue(payload)


class SqlQuoteTest(unittest.TestCase):
    """sql_quote 必须先转义反斜杠再翻倍单引号。"""

    def test_backslash_first(self):
        # 顺序错了会得到 '\''' —— 收尾引号被吃掉，字面量越界
        self.assertEqual(Q.sql_quote("a\\'b"), "'a\\\\''b'")

    def test_plain(self):
        self.assertEqual(Q.sql_quote("value"), "'value'")

    def test_single_quote_doubled(self):
        self.assertEqual(Q.sql_quote("it's"), "'it''s'")

    def test_backslash_doubled(self):
        self.assertEqual(Q.sql_quote("a\\b"), "'a\\\\b'")


class NormalizeTest(unittest.TestCase):
    """类型判定：NUM 内插、CODE 大写加引号、STR 原样加引号。"""

    def test_num(self):
        self.assertEqual(Q.normalize_paramvalue("123"), ("123", "NUM"))

    def test_num_with_pipe_falls_back_to_string(self):
        self.assertEqual(Q.normalize_paramvalue("1|2"), ("1|2", "NUM"))

    def test_code_uppercased(self):
        self.assertEqual(Q.normalize_paramvalue("abc|Def"), ("ABC|DEF", "CODE"))

    def test_str(self):
        self.assertEqual(Q.normalize_paramvalue("hello world"), ("hello world", "STR"))

    def test_empty_rejected(self):
        with self.assertRaises(ValidationError):
            Q.normalize_paramvalue("   ")

    def test_injection_rejected_before_type_guess(self):
        # 先做基础校验再判类型：否则 NUM/CODE 的正则可能让长度/字符限制被绕过
        with self.assertRaises(ValidationError):
            Q.normalize_paramvalue("1'; DROP TABLE t --")


class BuildSqlTest(unittest.TestCase):
    """拼接结果本身要能看出「值被安全包裹」。"""

    def setUp(self):
        self.patcher = mock.patch.object(Q, "_config", _fake_config())
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_update_num_quoted(self):
        # OCR 批次十二：纯数字此前发裸字面量，但 PARAMVALUE 是字符串列——
        # MySQL 隐式转换会把 007 存成 7、超长数字串经 DECIMAL/DOUBLE 丢位。
        # 统一走 sql_quote（转义安全），字面忠实入库。
        sql = Q.build_update_sql("SWITCH_A", "2")
        self.assertIn("PARAMVALUE = '2'", sql)

    def test_update_leading_zeros_preserved(self):
        # 前导零不得被隐式转换吃掉
        sql = Q.build_update_sql("SWITCH_A", "007")
        self.assertIn("PARAMVALUE = '007'", sql)

    def test_update_str_quoted(self):
        sql = Q.build_update_sql("SWITCH_A", "hello world")
        self.assertIn("PARAMVALUE = 'hello world'", sql)

    def test_update_num_with_pipe_quoted(self):
        # 「1|2」是业务多值，必须当字符串写，不能内插成表达式
        sql = Q.build_update_sql("SWITCH_A", "1|2")
        self.assertIn("PARAMVALUE = '1|2'", sql)

    def test_update_rejects_injection(self):
        for payload in ("2; DROP TABLE t", "2' OR '1'='1", "2\\"):
            with self.assertRaises(ValidationError, msg=repr(payload)):
                Q.build_update_sql("SWITCH_A", payload)

    def test_query_stays_single_statement(self):
        sql = Q.build_query_sql("SWITCH_A")
        self.assertTrue(sql.rstrip().endswith(";"))
        self.assertEqual(sql.count(";"), 1)
        self.assertIn("WHERE PARAMNAME = 'SWITCH_A'", sql)

    def test_query_rejects_quoted_name(self):
        # build_query_sql 本身不做校验，但 sql_quote 必须把单引号翻倍
        sql = Q.build_query_sql("a'b")
        self.assertIn("'a''b'", sql)


class ParseRowsTest(unittest.TestCase):
    def test_parses_and_skips_blank(self):
        with mock.patch.object(Q, "_config", _fake_config()):
            rows = Q.parse_rows("A|desc|1\n\n  \nB|desc2|2\n")
        self.assertEqual(rows, [["A", "desc", "1"], ["B", "desc2", "2"]])

    def test_ignores_lines_without_sep(self):
        with mock.patch.object(Q, "_config", _fake_config()):
            self.assertEqual(Q.parse_rows("no separator here\n"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
