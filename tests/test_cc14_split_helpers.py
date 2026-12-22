#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CC14 拆分出的私有 helper 边界测试：输出文案、分支返回值与调用顺序。

覆盖 4 个被拆函数各自抽出的 helper：
- manage_service._abort_unresolved_target / _report_batch_outcome
- run_ansible._resolve_interactive_target / _print_interactive_result
- task_preparer._validate_dump_tables / _validate_dump_output_path
- xhm.__main__._print_command_detail / _print_grouped_commands
"""

import contextlib
import io
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from modules.deploy.run_ansible import run_ansible as ra
from modules.sql.execute_sql import task_preparer as preparer
from modules.tools import manage_service as ms
from xhm import __main__ as m


class ManageBatchHelperTest(unittest.TestCase):
    def _args(self, target="bad", cluster=None):
        return SimpleNamespace(service="nginx", action="status", target=target, cluster=cluster)

    def test_abort_unresolved_target_text_mode_writes_stderr(self):
        formatter = mock.MagicMock()
        formatter.json_mode = False
        formatter.output_result.return_value = 0
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            ms._abort_unresolved_target(self._args(), formatter)
        message = "目标 [bad] 解析结果为空，已中止（不允许把显式指定的目标悄悄放大到整个清单）"
        self.assertEqual(stderr.getvalue(), "[-] {}\n".format(message))
        formatter.add_error.assert_called_once_with(message)

    def test_abort_unresolved_target_json_mode_skips_stderr_and_exits(self):
        formatter = mock.MagicMock()
        formatter.json_mode = True
        formatter.output_result.return_value = 3
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                ms._abort_unresolved_target(self._args(), formatter)
        self.assertEqual(ctx.exception.code, 3)
        self.assertEqual(stderr.getvalue(), "")
        formatter.add_error.assert_called_once()

    def test_report_success_payload_fallbacks_and_truncation(self):
        formatter = mock.MagicMock()
        formatter.json_mode = False
        args = self._args(target=None, cluster=None)
        ms._report_batch_outcome(args, formatter, None, True, "")
        payload = formatter.success.call_args.kwargs["data"]
        self.assertEqual(
            payload,
            {
                "service": "nginx",
                "action": "status",
                "target": "all",
                "success": True,
                "output": "",
            },
        )
        self.assertFalse(formatter.add_error.called)
        formatter.reset_mock()
        ms._report_batch_outcome(args, formatter, "a", True, "x" * 600)
        payload = formatter.success.call_args.kwargs["data"]
        self.assertEqual(payload["target"], "a")
        self.assertEqual(len(payload["output"]), 500)

    def test_report_failure_text_mode_with_output(self):
        formatter = mock.MagicMock()
        formatter.json_mode = False
        args = self._args(target="a", cluster="b")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            ms._report_batch_outcome(args, formatter, "a", False, "line1\nline2")
        self.assertEqual(stderr.getvalue(), "[-] nginx status 执行失败\nline1\nline2\n")
        formatter.add_error.assert_called_once_with("nginx status 执行失败")
        formatter.set_data.assert_not_called()
        formatter.success.assert_not_called()

    def test_report_failure_json_mode_sets_data(self):
        formatter = mock.MagicMock()
        formatter.json_mode = True
        args = self._args(target="a", cluster="b")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            ms._report_batch_outcome(args, formatter, "a", False, "")
        self.assertEqual(stderr.getvalue(), "")
        payload = formatter.set_data.call_args.args[0]
        self.assertEqual(payload["target"], "a")
        self.assertFalse(payload["success"])
        formatter.success.assert_not_called()


class RunAnsibleHelperTest(unittest.TestCase):
    def test_resolve_target_success(self):
        with (
            mock.patch.object(ra, "parse_ip_input", return_value="cluster_a"),
            mock.patch.object(ra, "safe_print") as printer,
        ):
            self.assertEqual(ra._resolve_interactive_target("a", {}), "cluster_a")
        printer.assert_called_once_with("目标解析为: cluster_a")

    def test_resolve_target_failure_prints_rejection(self):
        with (
            mock.patch.object(ra, "parse_ip_input", return_value=""),
            mock.patch.object(ra, "safe_print") as printer,
        ):
            self.assertIsNone(ra._resolve_interactive_target("bad", {}))
        printer.assert_called_once_with("\n[错误] 解析失败，已拦截。")

    def test_print_result_variants(self):
        cases = [
            (True, "hello", "hello"),
            (True, "", "[i] 执行完成（无输出）"),
            (False, "  boom  \n", "[!] 执行失败: boom"),
            (False, "   ", "[!] 执行失败: 无输出"),
            (False, "", "[!] 执行失败: 无输出"),
        ]
        for ok, output, expected in cases:
            with mock.patch.object(ra, "safe_print") as printer:
                ra._print_interactive_result(ok, output)
            printer.assert_called_once_with(expected)


class PrepareDumpHelperTest(unittest.TestCase):
    def test_tables_bare_string_normalized(self):
        with mock.patch.object(preparer, "validate_table_names", return_value=True) as validate:
            self.assertEqual(preparer._validate_dump_tables({"tables": "t1"}, "L"), ["t1"])
        validate.assert_called_once_with(["t1"], "L")

    def test_tables_tuple_preserved(self):
        tables = ("t1", "t2")
        with mock.patch.object(preparer, "validate_table_names", return_value=True) as validate:
            result = preparer._validate_dump_tables({"tables": tables}, "L")
        self.assertIs(result, tables)
        validate.assert_called_once_with(tables, "L")

    def test_tables_missing_or_falsy_becomes_empty_list(self):
        for task in ({}, {"tables": []}, {"tables": ""}):
            with mock.patch.object(preparer, "validate_table_names", return_value=True) as validate:
                result = preparer._validate_dump_tables(task, "L")
            self.assertEqual(result, [])
            validate.assert_called_once_with([], "L")

    def test_tables_non_string_or_non_sequence_rejected(self):
        for bad in ([1], [None], {"a": 1}, 3, ("t1", 2)):
            task = {"tables": bad}
            with (
                mock.patch.object(preparer, "validate_table_names") as validate,
                mock.patch.object(preparer, "safe_print") as printer,
            ):
                self.assertIsNone(preparer._validate_dump_tables(task, "L"), repr(bad))
            validate.assert_not_called()
            self.assertIn("tables 必须是字符串数组", printer.call_args.args[0])
            self.assertIn(repr(bad), printer.call_args.args[0])

    def test_tables_validation_failure_returns_none(self):
        with mock.patch.object(preparer, "validate_table_names", return_value=False):
            self.assertIsNone(preparer._validate_dump_tables({"tables": ["t1"]}, "L"))

    def test_output_path_whitelist_failure_returns_none(self):
        with (
            mock.patch.object(preparer, "validate_path_whitelist", return_value=False),
            mock.patch.object(preparer.os.path, "realpath") as realpath,
        ):
            self.assertIsNone(preparer._validate_dump_output_path("/tmp/x.sql", "L"))
        realpath.assert_not_called()

    def test_output_path_success_returns_realpath(self):
        with (
            mock.patch("modules.sql.execute_sql.config.ALLOWED_OUTPUT_DIRS", ["/allowed"]),
            mock.patch.object(preparer, "validate_path_whitelist", return_value=True) as validate,
            mock.patch.object(preparer.os.path, "realpath", return_value="/resolved/x.sql"),
        ):
            result = preparer._validate_dump_output_path("/raw/x.sql", "L")
        self.assertEqual(result, "/resolved/x.sql")
        validate.assert_called_once_with("/raw/x.sql", ["/allowed"], "L")

    def test_output_path_none_allowed_dirs_becomes_empty_list(self):
        with (
            mock.patch("modules.sql.execute_sql.config.ALLOWED_OUTPUT_DIRS", None),
            mock.patch.object(preparer, "validate_path_whitelist", return_value=True) as validate,
            mock.patch.object(preparer.os.path, "realpath", return_value="/x.sql"),
        ):
            self.assertEqual(preparer._validate_dump_output_path("/x.sql", "L"), "/x.sql")
        validate.assert_called_once_with("/x.sql", [], "L")


class HelpHelperTest(unittest.TestCase):
    def _run(self, fn, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fn(*args)
        return code, out.getvalue(), err.getvalue()

    def test_unknown_command_writes_stderr_returns_2(self):
        with mock.patch.object(m, "get_command_spec", return_value=None):
            code, out, err = self._run(m._print_command_detail, "no-such")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertEqual(err, "[!] 未知命令: no-such\n")

    def test_command_detail_with_alias_and_module(self):
        spec = SimpleNamespace(name="cmd", help_text="帮助", aliases=("c1", "c2"), module="pkg.mod")
        with mock.patch.object(m, "get_command_spec", return_value=spec) as get:
            code, out, _ = self._run(m._print_command_detail, "c1")
        self.assertEqual(code, 0)
        self.assertEqual(
            out,
            "cmd — 帮助\n别名: c1, c2\n模块: pkg.mod\n\n详细参数请执行: xhm cmd --help\n",
        )
        get.assert_called_once_with("c1")

    def test_command_detail_without_alias_and_module(self):
        spec = SimpleNamespace(name="cmd", help_text="帮助", aliases=(), module=None)
        with mock.patch.object(m, "get_command_spec", return_value=spec):
            code, out, _ = self._run(m._print_command_detail, "cmd")
        self.assertEqual(code, 0)
        self.assertEqual(out, "cmd — 帮助\n\n详细参数请执行: xhm cmd --help\n")

    def test_grouped_commands_skip_empty_and_format_rows(self):
        row_alias = SimpleNamespace(name="a", aliases=("a1",), help_text="h1")
        row_plain = SimpleNamespace(name="b", aliases=(), help_text="h2")

        def rows_for(group):
            return {"G1": [row_alias], "G2": [], "G3": [row_plain]}[group]

        with (
            mock.patch.object(m, "_GROUP_ORDER", ("G1", "G2", "G3")),
            mock.patch.object(m, "commands_in_group", side_effect=rows_for),
        ):
            code, out, _ = self._run(m._print_grouped_commands)
        self.assertIsNone(code)
        expected = "G1\n  {} {}\n\nG3\n  {} {}\n\n".format(
            m._pad("a, a1", 30), "h1", m._pad("b", 30), "h2"
        )
        self.assertEqual(out, expected)


if __name__ == "__main__":
    unittest.main()
