#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""menus/ch_query 入口与执行链：参数分发、dry-run、结果渲染、交互菜单 handler。

ClickHouse 客户端与终端输入全部 mock；断言面向退出码、stdout 文案与
QueryResult 字段，不连接真实数据库。
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from common.exceptions import XhmError
from menus.ch_query import ch_query, ch_runner
from menus.ch_query.ch_commands import parse_command

FIXED_NOW = datetime(2026, 11, 23, 15, 0, 0)


def _request():
    return parse_command(["nycx", "5min"], now=FIXED_NOW)


def _capture(callable_obj, *args, **kwargs):
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        result = callable_obj(*args, **kwargs)
    return result, buffer.getvalue()


class BuildMenusTest(unittest.TestCase):
    def test_six_items_with_handlers(self):
        items = ch_query.build_menus()
        self.assertEqual(len(items), 6)
        for item in items:
            self.assertIsNotNone(item.handler, item.title)
            self.assertTrue(item.key)


class ExecuteArgvTest(unittest.TestCase):
    def test_invalid_command_returns_two(self):
        with mock.patch.object(ch_query, "safe_print"):
            self.assertEqual(ch_query.execute_argv(["nope"]), 2)

    def test_dry_run_text(self):
        with mock.patch.object(ch_query, "render_sql", return_value="SELECT 1"):
            code, out = _capture(ch_query.execute_argv, ["nycx", "5min"], dry_run=True)
        self.assertEqual(code, 0)
        self.assertIn("[dry-run]", out)
        self.assertIn("SELECT 1", out)

    def test_dry_run_json(self):
        with mock.patch.object(ch_query, "render_sql", return_value="SELECT 1"):
            code, out = _capture(
                ch_query.execute_argv, ["nycx", "5min"], dry_run=True, json_mode=True
            )
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["variant"], "nycx_5min")
        self.assertEqual(payload["sql"], "SELECT 1")

    def test_dry_run_render_error_returns_two(self):
        with mock.patch.object(ch_query, "render_sql", side_effect=XhmError("template pending")):
            code, out = _capture(ch_query.execute_argv, ["nycx", "5min"], dry_run=True)
        self.assertEqual(code, 2)
        self.assertIn("template pending", out)

    def test_render_error_returns_two(self):
        with mock.patch.object(ch_query, "render_sql", side_effect=XhmError("bad template")):
            code, _ = _capture(ch_query.execute_argv, ["nycx", "5min"], dry_run=True)
        self.assertEqual(code, 2)

    def test_run_error_returns_one(self):
        with mock.patch.object(ch_query, "run_query", side_effect=XhmError("connect failed")):
            code, out = _capture(ch_query.execute_argv, ["nycx", "5min"])
        self.assertEqual(code, 1)
        self.assertIn("connect failed", out)

    def test_run_success_text_delegates_to_printer(self):
        result = ch_runner.QueryResult(request=_request(), sql="SELECT 1")
        with (
            mock.patch.object(ch_query, "run_query", return_value=result),
            mock.patch.object(ch_query, "print_result") as printer,
        ):
            code, _ = _capture(ch_query.execute_argv, ["nycx", "5min"], verbose=True, vertical=True)
        self.assertEqual(code, 0)
        self.assertTrue(printer.call_args.kwargs["show_sql"])
        self.assertTrue(printer.call_args.kwargs["vertical"])

    def test_run_success_json(self):
        result = ch_runner.QueryResult(request=_request(), sql="SELECT 1", rows=[["1"]])
        with mock.patch.object(ch_query, "run_query", return_value=result):
            code, out = _capture(ch_query.execute_argv, ["nycx", "5min"], json_mode=True)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["variant"], "nycx_5min")


class AskRangeTest(unittest.TestCase):
    def test_collects_three_values(self):
        with mock.patch.object(ch_query.tui, "ask_str", side_effect=["/iface", "s", "e"]):
            self.assertEqual(ch_query._ask_range(), ["/iface", "s", "e"])

    def test_empty_interface_cancels(self):
        with mock.patch.object(ch_query.tui, "ask_str", return_value=""):
            self.assertIsNone(ch_query._ask_range())


class MenuHandlerTest(unittest.TestCase):
    def test_nycx_5min(self):
        with mock.patch.object(ch_query, "execute_argv") as execute:
            ch_query._menu_nycx_5min()
        execute.assert_called_once_with(["nycx", "5min"])

    def test_nycx_range(self):
        with (
            mock.patch.object(ch_query, "_ask_range", return_value=["/a", "s", "e"]),
            mock.patch.object(ch_query, "execute_argv") as execute,
        ):
            ch_query._menu_nycx_range()
        execute.assert_called_once_with(["nycx", "/a", "s", "e"])

    def test_nycx_range_cancel(self):
        with (
            mock.patch.object(ch_query, "_ask_range", return_value=None),
            mock.patch.object(ch_query, "execute_argv") as execute,
        ):
            ch_query._menu_nycx_range()
        execute.assert_not_called()

    def test_error_range(self):
        with (
            mock.patch.object(ch_query, "_ask_range", return_value=["/a", "s", "e"]),
            mock.patch.object(ch_query, "execute_argv") as execute,
        ):
            ch_query._menu_error_range()
        execute.assert_called_once_with(["nyshowerror", "/a", "s", "e"])

    def test_command_line_parses_shlex(self):
        with (
            mock.patch.object(
                ch_query.tui, "ask_str", return_value="nycx /a 202611231000 202611231100"
            ),
            mock.patch.object(ch_query, "execute_argv") as execute,
        ):
            ch_query._menu_command_line()
        self.assertEqual(execute.call_args.args[0][0], "nycx")
        self.assertEqual(len(execute.call_args.args[0]), 4)

    def test_command_line_empty_does_nothing(self):
        with (
            mock.patch.object(ch_query.tui, "ask_str", return_value=""),
            mock.patch.object(ch_query, "execute_argv") as execute,
        ):
            ch_query._menu_command_line()
        execute.assert_not_called()

    def test_command_line_unbalanced_quote_reports(self):
        with (
            mock.patch.object(ch_query.tui, "ask_str", return_value="nycx 'unclosed"),
            mock.patch.object(ch_query, "execute_argv") as execute,
        ):
            _, out = _capture(ch_query._menu_command_line)
        execute.assert_not_called()
        self.assertIn("命令无法解析", out)

    def test_help_prints_usage(self):
        _, out = _capture(ch_query._menu_help)
        self.assertIn("用法", out)
        self.assertIn("nycx", out)

    def test_templates_lists_status(self):
        _, out = _capture(ch_query._menu_templates)
        self.assertIn("SQL 模板目录", out)
        self.assertIn("待接入", out)


class ListTemplatesTest(unittest.TestCase):
    def test_text(self):
        _, out = _capture(ch_query._list_templates, False)
        self.assertIn("nycx", out)
        self.assertIn("待接入", out)

    def test_json(self):
        _, out = _capture(ch_query._list_templates, True)
        payload = json.loads(out)
        self.assertTrue(payload["templates"])
        self.assertIn("ready", payload["templates"][0])


class MainTest(unittest.TestCase):
    def _main(self, argv):
        with mock.patch.object(ch_query.sys, "argv", argv):
            return ch_query.main()

    def test_list_uses_formatter(self):
        fmt = mock.MagicMock()
        fmt.output_result.return_value = 0
        with (
            mock.patch("common.output.create_formatter", return_value=fmt),
            mock.patch.object(ch_query, "build_menus", return_value=[]),
            mock.patch("menus.menu_tools.list_menu_json", return_value=[]),
        ):
            with self.assertRaises(SystemExit) as ctx:
                self._main(["ch_query.py", "--list"])
        self.assertEqual(ctx.exception.code, 0)
        fmt.success.assert_called_once()

    def test_list_templates_exits_zero(self):
        with mock.patch.object(ch_query, "_list_templates") as listing:
            with self.assertRaises(SystemExit) as ctx:
                self._main(["ch_query.py", "--list-templates"])
        self.assertEqual(ctx.exception.code, 0)
        listing.assert_called_once_with(False)

    def test_command_forwards_flags_and_exit_code(self):
        with mock.patch.object(ch_query, "execute_argv", return_value=5) as execute:
            with self.assertRaises(SystemExit) as ctx:
                self._main(["ch_query.py", "nycx", "5min", "--json", "--dry-run"])
        self.assertEqual(ctx.exception.code, 5)
        self.assertTrue(execute.call_args.kwargs["json_mode"])
        self.assertTrue(execute.call_args.kwargs["dry_run"])

    def test_interactive_runs_menu_loop(self):
        with (
            mock.patch.object(ch_query, "build_menus", return_value=["ITEM"]),
            mock.patch("menus.menu_tools.main_loop") as loop,
        ):
            self.assertIsNone(self._main(["ch_query.py"]))
        loop.assert_called_once()
        self.assertEqual(loop.call_args.args[0], ["ITEM"])


class IntConfigTest(unittest.TestCase):
    def test_invalid_and_below_minimum_fall_back(self):
        with mock.patch.object(ch_runner, "get_config", return_value="abc"):
            self.assertEqual(ch_runner._int_config("k", 7), 7)
        with mock.patch.object(ch_runner, "get_config", return_value=-1):
            self.assertEqual(ch_runner._int_config("k", 7, minimum=1), 7)

    def test_valid_value(self):
        with mock.patch.object(ch_runner, "get_config", return_value="12"):
            self.assertEqual(ch_runner._int_config("k", 7), 12)


class TargetConfigTest(unittest.TestCase):
    def test_database_prefers_ch_query_section(self):
        def fake_get(section, key, default=None):
            return {"ch_query": "chdb", "clickhouse": "ckdb"}[section]

        with mock.patch.object(ch_runner, "get_config", side_effect=fake_get):
            self.assertEqual(ch_runner.target_database(), "chdb")

    def test_database_falls_back_to_clickhouse(self):
        def fake_get(section, key, default=None):
            return "" if section == "ch_query" else "ckdb"

        with mock.patch.object(ch_runner, "get_config", side_effect=fake_get):
            self.assertEqual(ch_runner.target_database(), "ckdb")

    def test_host(self):
        with mock.patch.object(ch_runner, "get_config", return_value="10.0.0.1"):
            self.assertEqual(ch_runner.target_host(), "10.0.0.1")


class OutputPathTest(unittest.TestCase):
    def test_creates_under_repo_temp(self):
        work = tempfile.mkdtemp(prefix="xhm_test_chout_")
        self.addCleanup(shutil.rmtree, work, True)
        with mock.patch.object(ch_runner, "get_repo_root", return_value=work):
            path = ch_runner._output_path(_request())
        self.assertTrue(os.path.isdir(os.path.dirname(path)))
        self.assertIn("ch_query_nycx_5min_", os.path.basename(path))
        self.assertTrue(path.endswith(".tsv"))


class RunQueryTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.mkdtemp(prefix="xhm_test_chrun_")
        self.work = work
        self.addCleanup(shutil.rmtree, work, True)
        self.out = os.path.join(work, "out.tsv")

    def _run(self, content, stream_result=(True, 2, ""), display=10):
        def fake_stream(task, sql, out_path, separator, timeout, label, verbose=True):
            with open(out_path, "w", encoding="utf-8") as handle:
                handle.write(content)
            return stream_result

        with (
            mock.patch.object(ch_runner, "render_sql", return_value="SELECT 1"),
            mock.patch.object(ch_runner, "_output_path", return_value=self.out),
            mock.patch.object(ch_runner, "run_ch_streaming", side_effect=fake_stream),
            mock.patch.object(ch_runner, "target_database", return_value="db"),
            mock.patch.object(ch_runner, "target_host", return_value="host"),
            mock.patch.object(ch_runner, "query_timeout", return_value=7),
            mock.patch.object(ch_runner, "max_display_rows", return_value=display),
        ):
            return ch_runner.run_query(_request())

    def test_success_parses_and_removes_file(self):
        result = self._run("h1\th2\n1\t2\n3\t4\n")
        self.assertEqual(result.headers, ["h1", "h2"])
        self.assertEqual(result.rows, [["1", "2"], ["3", "4"]])
        self.assertEqual(result.total_rows, 2)
        self.assertFalse(result.truncated)
        self.assertEqual(result.database, "db")
        self.assertEqual(result.host, "host")
        self.assertFalse(os.path.exists(self.out))

    def test_truncation_counts_total(self):
        result = self._run("h\n1\n2\n3\n", display=1)
        self.assertEqual(len(result.rows), 1)
        self.assertEqual(result.total_rows, 3)
        self.assertTrue(result.truncated)

    def test_failure_raises_query_error(self):
        with self.assertRaises(ch_runner.QueryError) as ctx:
            self._run("", stream_result=(False, 0, " boom "))
        self.assertIn("boom", str(ctx.exception))
        self.assertFalse(os.path.exists(self.out))


class PrintResultTest(unittest.TestCase):
    def _result(self, **overrides):
        result = ch_runner.QueryResult(
            request=_request(),
            sql="SELECT 1",
            headers=["a"],
            rows=[["1"]],
            total_rows=1,
            host="h",
            database="db",
        )
        for key, value in overrides.items():
            setattr(result, key, value)
        return result

    def test_text_output_has_summary(self):
        _, out = _capture(ch_runner.print_result, self._result())
        self.assertIn("查询：", out)
        self.assertIn("库：db", out)
        self.assertIn("地址：h", out)
        self.assertIn("返回：1 行", out)

    def test_show_sql(self):
        _, out = _capture(ch_runner.print_result, self._result(), show_sql=True)
        self.assertIn("SQL", out)
        self.assertIn("SELECT 1", out)

    def test_vertical(self):
        _, out = _capture(ch_runner.print_result, self._result(), vertical=True)
        self.assertIn("第 1 条", out)

    def test_truncated_hint(self):
        _, out = _capture(ch_runner.print_result, self._result(truncated=True, total_rows=9))
        self.assertIn("只展示前", out)

    def test_warnings_printed(self):
        request = _request()
        request.warnings.append("未来时段不会产生数据")
        result = self._result(request=request)
        _, out = _capture(ch_runner.print_result, result)
        self.assertIn("未来时段", out)

    def test_result_as_dict(self):
        data = ch_runner.result_as_dict(self._result())
        self.assertEqual(data["variant"], "nycx_5min")
        self.assertEqual(data["rows"], [["1"]])
        self.assertEqual(data["displayed_rows"], 1)
        self.assertIn("sql", data)


class ReadOnlyExtraTest(unittest.TestCase):
    def test_parenthesized_select_allowed(self):
        ch_runner.ensure_read_only("(SELECT 1)")

    def test_empty_sql_rejected(self):
        with self.assertRaises(ch_runner.TemplateError):
            ch_runner.ensure_read_only("  ")


if __name__ == "__main__":
    unittest.main()
