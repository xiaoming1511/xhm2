#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生产入口 ``modules/sql/queryAndUpdate_sql.py`` 的关键路径测试。

与 ``tests/test_query_update_yuan_entry.py`` 的差分分工：

- 演练副本入口（``modules/sql/yuan/``）已由那份用例锁定 argv / 输出文案；
- 本文件只钉**生产入口独有的连接与编排**：``--login-path`` + stdin 执行、
  ASCII 表格渲染、配置来源（``modules.sql.config``）、``usage()`` 文案、
  以及 ``python3 queryAndUpdate_sql.py`` 脚本模式（``__main__``）的退出码。

外部边界一律 mock：子进程走 ``modules.sql.param_core.run_command``，
配置走 ``modules.sql.config.__getattr__``，不连接任何 mysql 实例。
"""

import contextlib
import io
import json
import os
import runpy
import sys
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import modules.sql.config as sql_config
from modules.sql import param_core
from modules.sql import queryAndUpdate_sql as prod

PROG = "queryAndUpdate_sql.py"
ROW = "SW|~|desc|~|1\n"
_CONFIG = {"SEP": "|~|", "TABLE": "HSH.MCI_SA_SYSTEMPARAM", "LOGIN_PATH": "hsh"}


def _config_getattr(name):
    """替代 ``modules.sql.config.__getattr__`` 的确定性配置。"""
    if name in _CONFIG:
        return _CONFIG[name]
    raise AttributeError(name)


def _patches():
    """生产入口用例共用的外部边界替身。"""
    return mock.patch.object(sql_config, "__getattr__", _config_getattr)


class _EntryHarness(unittest.TestCase):
    """驱动 ``main()`` 并捕获 stdout / 退出码 / 子进程调用。"""

    def run_main(self, argv, result=(True, ROW, "")):
        out = io.StringIO()
        with _patches():
            with mock.patch("modules.sql.param_core.run_command", return_value=result) as run:
                with mock.patch.object(sys, "argv", [PROG, *argv]):
                    with contextlib.redirect_stdout(out):
                        code = 0
                        try:
                            prod.main()
                        except SystemExit as exc:
                            code = exc.code
        return code, out.getvalue(), run

    def assert_no_subprocess(self, run):
        self.assertFalse(run.called, "参数校验失败时不得启动 mysql 子进程")


class UsageTest(unittest.TestCase):
    def test_usage_mentions_json_flag_and_real_prog_name(self):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["/some/path/{}.py".format("queryAndUpdate_sql")]):
            with contextlib.redirect_stdout(out):
                prod.usage()
        text = out.getvalue()
        self.assertIn("用法:", text)
        self.assertIn("python3 queryAndUpdate_sql.py query  <PARAMNAME> [--json]", text)
        self.assertIn(
            "python3 queryAndUpdate_sql.py update <PARAMNAME> <PARAMVALUE> [--json]", text
        )
        self.assertIn("示例:", text)


class SqlBuildingTest(unittest.TestCase):
    """四个薄包装必须从 ``modules.sql.config`` 取表名/分隔符。"""

    def test_build_query_sql_uses_configured_table_and_sep(self):
        with _patches():
            sql = prod.build_query_sql("SW")
        self.assertIn("FROM HSH.MCI_SA_SYSTEMPARAM", sql)
        self.assertIn("WHERE PARAMNAME = 'SW'", sql)
        self.assertIn("REPLACE(IFNULL(PARAMNAME, ''), '|~|', ' ')", sql)
        self.assertEqual(sql.count(";"), 1)

    def test_build_update_sql_keeps_value_case_in_production(self):
        with _patches():
            sql = prod.build_update_sql("SW", "abc")
        # 生产入口不做 CODE 大写化：写入值必须与用户输入一致
        self.assertIn("SET PARAMVALUE = 'abc'", sql)
        self.assertIn("COMMIT;", sql)
        self.assertEqual(sql.count(";"), 3)

    def test_parse_rows_splits_on_configured_sep(self):
        with _patches():
            rows = prod.parse_rows("A|~|a|~|1\n\nno-sep\nB|~|b|~|2\n")
        self.assertEqual(rows, [["A", "a", "1"], ["B", "b", "2"]])

    def test_ops_wires_table_sep_and_command(self):
        with _patches():
            ops = prod._ops()
        sql = ops.build_query_sql("SW")
        self.assertIn("FROM HSH.MCI_SA_SYSTEMPARAM", sql)
        self.assertIn("'|~|'", sql)
        self.assertEqual(ops._command, "query")


class QueryEntryTest(_EntryHarness):
    def test_query_renders_ascii_table_from_stdin_result(self):
        code, out, run = self.run_main(["query", "SW"])
        self.assertEqual(code, 0)
        self.assertIn("| PARAMNAME", out)
        self.assertIn("| PARAMDESC", out)
        self.assertIn("| PARAMVALUE", out)
        self.assertIn("| SW", out)
        self.assertIn("| desc", out)
        self.assertIn("+--", out)
        # 生产入口固定 --login-path，SQL 走 stdin，不进 argv
        self.assertEqual(
            run.call_args.args[0],
            ["mysql", "--login-path=hsh", "-N", "-s"],
        )
        stdin_sql = run.call_args.kwargs["stdin_data"]
        self.assertIn("FROM HSH.MCI_SA_SYSTEMPARAM", stdin_sql)
        self.assertIn("WHERE PARAMNAME = 'SW'", stdin_sql)
        self.assertEqual(run.call_args.kwargs["timeout"], 60)

    def test_query_without_rows_prints_no_data_table(self):
        code, out, _ = self.run_main(["query", "SW"], result=(True, "", ""))
        self.assertEqual(code, 0)
        self.assertIn("(无数据)", out)

    def test_query_json_mode(self):
        code, out, _ = self.run_main(["--json", "query", "SW"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["data"]["rows"], [["SW", "desc", "1"]])
        self.assertEqual(payload["data"]["headers"], param_core.PARAM_COLUMNS)
        self.assertEqual(payload["command"], "query")


class UpdateEntryTest(_EntryHarness):
    def test_update_renders_readback_and_keeps_case(self):
        code, out, run = self.run_main(["update", "SW", "abc"], result=(True, ROW, ""))
        self.assertEqual(code, 0)
        self.assertIn("| SW", out)
        sql = run.call_args.kwargs["stdin_data"]
        self.assertIn("SET PARAMVALUE = 'abc'", sql)
        self.assertIn("COMMIT;", sql)

    def test_update_alias_u(self):
        code, _, run = self.run_main(["u", "SW", "2"])
        self.assertEqual(code, 0)
        self.assertIn("SET PARAMVALUE = '2'", run.call_args.kwargs["stdin_data"])

    def test_update_empty_readback_is_business_error(self):
        code, out, _ = self.run_main(["update", "SW", "abc"], result=(True, "", ""))
        self.assertEqual(code, 2)
        self.assertIn("更新失败", out)
        self.assertIn("PARAMNAME [SW] 不存在", out)

    def test_update_json_mode(self):
        code, out, _ = self.run_main(["--json", "update", "SW", "abc"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["data"]["rows"], [["SW", "desc", "1"]])


class ErrorEntryTest(_EntryHarness):
    def test_mysql_failure_exits_config_error_with_reason(self):
        code, out, _ = self.run_main(["query", "SW"], result=(False, "", "ERROR 1146"))
        self.assertEqual(code, 2)
        self.assertIn("业务错误", out)
        self.assertIn("MySQL 执行失败", out)
        self.assertIn("ERROR 1146", out)

    def test_missing_arguments_prints_usage_and_fails(self):
        code, out, run = self.run_main(["query"])
        self.assertEqual(code, 2)
        self.assertIn("用法:", out)
        self.assertIn("python3 queryAndUpdate_sql.py query", out)
        self.assertIn("参数不足", out)
        self.assert_no_subprocess(run)

    def test_update_requires_three_arguments(self):
        code, out, run = self.run_main(["update", "SW"])
        self.assertEqual(code, 2)
        self.assertIn("update 操作需要 3 个参数", out)
        self.assert_no_subprocess(run)

    def test_unknown_action(self):
        code, out, run = self.run_main(["drop", "SW"])
        self.assertEqual(code, 2)
        self.assertIn("未知操作: drop", out)
        self.assert_no_subprocess(run)

    def test_bad_paramname_rejected_before_subprocess(self):
        code, out, run = self.run_main(["query", "a'b"])
        self.assertEqual(code, 2)
        self.assertIn("无效的 PARAMNAME", out)
        self.assert_no_subprocess(run)


class ScriptModeTest(unittest.TestCase):
    """``python3 queryAndUpdate_sql.py``（``__main__`` 分支）的退出码与文案。"""

    def test_script_mode_without_args_prints_usage_and_exits_2(self):
        script = os.path.join(REPO_ROOT, "modules", "sql", "queryAndUpdate_sql.py")
        out = io.StringIO()
        with _patches():
            with mock.patch.object(sys, "argv", [script]):
                with contextlib.redirect_stdout(out):
                    with self.assertRaises(SystemExit) as ctx:
                        runpy.run_path(script, run_name="__main__")
        self.assertEqual(ctx.exception.code, 2)
        text = out.getvalue()
        self.assertIn("用法:", text)
        self.assertIn("python3 queryAndUpdate_sql.py query", text)
        self.assertIn("参数不足", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
