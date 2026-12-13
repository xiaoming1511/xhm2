#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""task_preparer 关键路径：任务校验、参数渲染、hint 注入、各类型准备与日志。

不访问数据库、不写仓库目录：所有校验器和文件写入均在用例内替换，
断言面向「返回的 prepared 结构 / 用户可见告警 / 写出的日志内容」。
"""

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

from modules.sql.execute_sql import task_preparer as preparer

TIME_PARAMS = {
    "today": "2026-11-12",
    "tomorrow": "2026-11-13",
    "month_first_day": "2026-11-01",
    "now": "2026-11-12_1650",
}


class ToIntSettingTest(unittest.TestCase):
    def test_none_and_empty_use_default(self):
        self.assertEqual(preparer.to_int_setting(None, 9, "timeout", "L"), 9)
        self.assertEqual(preparer.to_int_setting("", 9, "timeout", "L"), 9)

    def test_integer_string_converted(self):
        self.assertEqual(preparer.to_int_setting("15", 9, "timeout", "L"), 15)

    def test_invalid_value_warns_and_uses_default(self):
        with mock.patch.object(preparer, "safe_print") as printer:
            self.assertEqual(preparer.to_int_setting([], 9, "timeout", "L"), 9)
        self.assertIn("不是合法整数", printer.call_args.args[0])


class ValidateTaskTest(unittest.TestCase):
    def test_requires_output_path(self):
        with mock.patch.object(preparer, "safe_print"):
            self.assertFalse(preparer._validate_task(0, {"sql": "SELECT 1"}))

    def test_output_path_must_be_non_empty_string(self):
        for bad in ("", "   ", [], {"a": 1}, None):
            with mock.patch.object(preparer, "safe_print") as printer:
                self.assertFalse(
                    preparer._validate_task(0, {"sql": "SELECT 1", "output_path": bad}), repr(bad)
                )
            self.assertIn("output_path 必须是非空字符串", printer.call_args.args[0])

    def test_select_requires_sql_or_sqls(self):
        with mock.patch.object(preparer, "safe_print"):
            self.assertFalse(preparer._validate_task(0, {"output_path": "/tmp/a"}))

    def test_dump_does_not_require_sql(self):
        self.assertTrue(preparer._validate_task(0, {"type": "dump", "output_path": "/tmp/a"}))

    def test_valid_select(self):
        self.assertTrue(preparer._validate_task(0, {"sql": "SELECT 1", "output_path": "/tmp/a"}))


class PlaceholderTest(unittest.TestCase):
    def test_known_placeholders_replaced(self):
        text = "a={today} b={tomorrow} c={month_first_day} d={now}"
        rendered = preparer._apply_placeholders(text, TIME_PARAMS, 0, "sql")
        self.assertEqual(rendered, "a=2026-11-12 b=2026-11-13 c=2026-11-01 d=2026-11-12_1650")

    def test_unknown_placeholder_preserved_and_warned(self):
        with mock.patch.object(preparer, "safe_print") as printer:
            rendered = preparer._apply_placeholders("SELECT {unknown}", TIME_PARAMS, 2, "sql")
        self.assertEqual(rendered, "SELECT {unknown}")
        self.assertIn("未定义占位符", printer.call_args.args[0])
        self.assertIn("任务 #3", printer.call_args.args[0])

    def test_duplicate_unknown_placeholder_reported_once(self):
        """同一个未定义占位符出现多次只告警一次（去重）。"""
        with mock.patch.object(preparer, "safe_print") as printer:
            rendered = preparer._apply_placeholders("SELECT {foo}, {foo}", TIME_PARAMS, 0, "sql")
        self.assertEqual(rendered, "SELECT {foo}, {foo}")
        self.assertEqual(
            printer.call_args.args[0],
            "警告: 任务 #1 的 sql 含未定义占位符 ['foo']，已按原样执行",
        )

    def test_clickhouse_braces_untouched(self):
        text = "SELECT {a:UInt8}, '}' , '{literal}'"
        self.assertEqual(preparer._apply_placeholders(text, TIME_PARAMS, 0, "sql"), text)


class RenderStatementsTest(unittest.TestCase):
    def test_sqls_string_is_wrapped(self):
        task = {"sqls": "SELECT {today}"}
        self.assertEqual(
            preparer._render_sql_statements(0, task, TIME_PARAMS), ["SELECT 2026-11-12"]
        )

    def test_empty_sqls_does_not_fall_back_to_sql(self):
        task = {"sqls": [], "sql": "SELECT 1"}
        self.assertEqual(preparer._render_sql_statements(0, task, TIME_PARAMS), [])

    def test_blank_statements_filtered(self):
        task = {"sqls": ["SELECT 1", "   ", ""]}
        self.assertEqual(preparer._render_sql_statements(0, task, TIME_PARAMS), ["SELECT 1"])

    def test_single_sql_used_when_sqls_absent(self):
        self.assertEqual(
            preparer._render_sql_statements(0, {"sql": "SELECT 2"}, TIME_PARAMS), ["SELECT 2"]
        )

    def test_join_strips_trailing_semicolons(self):
        joined = preparer._join_statements(["SELECT 1;", " SELECT 2 ; "])
        self.assertEqual(joined, "SELECT 1;\nSELECT 2")


class OutputPathTest(unittest.TestCase):
    def test_absolute_path_kept(self):
        task = {"output_path": "/tmp/{today}/a.txt"}
        self.assertEqual(
            preparer._render_output_path(0, task, TIME_PARAMS), "/tmp/2026-11-12/a.txt"
        )

    def test_relative_path_expands_under_repo_root(self):
        task = {"output_path": "temp/{today}.txt"}
        with mock.patch("common.paths.get_repo_root", return_value="/repo"):
            rendered = preparer._render_output_path(0, task, TIME_PARAMS)
        self.assertEqual(rendered, os.path.join("/repo", "temp/2026-11-12.txt"))


class LabelAndEnabledTest(unittest.TestCase):
    def test_label_includes_comment(self):
        self.assertEqual(preparer._build_task_label(0, {"_comment": "夜间"}), "任务 #1 (夜间)")
        self.assertEqual(preparer._build_task_label(1, {}), "任务 #2")

    def test_disabled_task_reports_and_returns_true(self):
        with mock.patch.object(preparer, "safe_print") as printer:
            self.assertTrue(preparer._check_task_enabled(0, {"enabled": False}))
        self.assertIn("已禁用", printer.call_args.args[0])

    def test_enabled_by_default(self):
        self.assertFalse(preparer._check_task_enabled(0, {}))


class OptimizerHintDetectTest(unittest.TestCase):
    def test_detects_hint_near_select(self):
        self.assertTrue(preparer._sql_has_optimizer_hint("SELECT /*+ leading(a) */ 1"))
        self.assertFalse(preparer._sql_has_optimizer_hint("SELECT 1"))


class InjectHintTest(unittest.TestCase):
    def test_plain_hint_injected(self):
        with mock.patch.object(preparer, "apply_hint", return_value="SELECT /*+ H */ 1") as apply:
            result = preparer._inject_hint("SELECT 1", {}, False, "H", "L")
        self.assertEqual(result, "SELECT /*+ H */ 1")
        apply.assert_called_once_with("SELECT 1", "H")

    def test_existing_hint_is_not_duplicated(self):
        sql = "SELECT /*+ leading(a) */ 1"
        with (
            mock.patch.object(preparer, "apply_hint") as apply,
            mock.patch.object(preparer, "safe_print") as printer,
        ):
            result = preparer._inject_hint(sql, {}, False, "H", "L")
        self.assertEqual(result, sql)
        apply.assert_not_called()
        self.assertIn("SQL 已含 optimizer hint", printer.call_args.args[0])

    def test_hint_not_applicable_for_non_select(self):
        with (
            mock.patch.object(preparer, "apply_hint", return_value="UPDATE t SET a=1"),
            mock.patch.object(preparer, "safe_print") as printer,
        ):
            self.assertEqual(
                preparer._inject_hint("UPDATE t SET a=1", {}, False, "H", "L"), "UPDATE t SET a=1"
            )
        self.assertIn("未注入", printer.call_args.args[0])

    def test_auto_hint_uses_analyzer(self):
        analyzer = mock.Mock()
        analyzer.auto_optimize.return_value = ("SELECT /*+ AUTO */ 1", "reason")
        with mock.patch.object(preparer, "_get_hint_analyzer", return_value=analyzer):
            result = preparer._inject_hint("SELECT 1", {}, True, "", "L")
        self.assertEqual(result, "SELECT /*+ AUTO */ 1")
        analyzer.auto_optimize.assert_called_once()

    def test_auto_hint_then_config_hint(self):
        analyzer = mock.Mock()
        analyzer.auto_optimize.return_value = ("SELECT 1", "reason")
        with (
            mock.patch.object(preparer, "_get_hint_analyzer", return_value=analyzer),
            mock.patch.object(preparer, "apply_hint", return_value="SELECT /*+ CFG */ 1"),
        ):
            result = preparer._inject_hint("SELECT 1", {}, True, "CFG", "L")
        self.assertEqual(result, "SELECT /*+ CFG */ 1")

    def test_auto_hint_unchanged_sql_does_not_claim_injection(self):
        """auto hint 后文本未变时不再打印「已注入配置 hint」。"""
        analyzer = mock.Mock()
        analyzer.auto_optimize.return_value = ("SELECT 1", "reason")
        with (
            mock.patch.object(preparer, "_get_hint_analyzer", return_value=analyzer),
            mock.patch.object(preparer, "apply_hint", return_value="SELECT 1"),
            mock.patch.object(preparer, "safe_print") as printer,
        ):
            result = preparer._inject_hint("SELECT 1", {}, True, "CFG", "L")
        self.assertEqual(result, "SELECT 1")
        messages = [call.args[0] for call in printer.call_args_list]
        self.assertFalse(any("已注入" in msg for msg in messages))


class ReportResultTest(unittest.TestCase):
    def test_failure_message(self):
        with mock.patch.object(preparer, "safe_print") as printer:
            preparer._report_task_result(False, 0, "boom", "L", "s", "e", 1.0, "/o")
        self.assertIn("执行错误", printer.call_args.args[0])

    def test_zero_rows_warning(self):
        with mock.patch.object(preparer, "safe_print") as printer:
            preparer._report_task_result(True, 0, "", "L", "s", "e", 1.0, "/o")
        messages = [call.args[0] for call in printer.call_args_list]
        self.assertTrue(any("返回 0 行" in msg for msg in messages))
        self.assertTrue(any("结果保存至 /o" in msg for msg in messages))

    def test_nonzero_rows_no_zero_warning(self):
        with mock.patch.object(preparer, "safe_print") as printer:
            preparer._report_task_result(True, 7, "", "L", "s", "e", 1.0, "/o")
        messages = [call.args[0] for call in printer.call_args_list]
        self.assertFalse(any("返回 0 行" in msg for msg in messages))
        self.assertTrue(any("写入: 7 行" in msg for msg in messages))
        self.assertTrue(any("结果保存至 /o" in msg for msg in messages))


class FinishSelectPrepareTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_finish_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.out = os.path.join(self.work, "sub", "out.txt")

    def test_returns_prepared_dict(self):
        with mock.patch.object(preparer, "validate_path_whitelist", return_value=True):
            prepared = preparer._finish_select_prepare("SELECT a FROM t", self.out, "|", 10, "L")
        self.assertEqual(prepared["output_path"], os.path.realpath(self.out))
        self.assertEqual(prepared["separator"], "|")
        self.assertEqual(prepared["timeout"], 10)
        self.assertIn("SELECT", prepared["sql_masked"])

    def test_whitelist_rejection_returns_none(self):
        with mock.patch.object(preparer, "validate_path_whitelist", return_value=False):
            self.assertIsNone(preparer._finish_select_prepare("SELECT 1", self.out, "|", 10, "L"))

    def test_limit_hint_for_unbounded_select(self):
        with (
            mock.patch.object(preparer, "validate_path_whitelist", return_value=True),
            mock.patch.object(preparer, "safe_print") as printer,
        ):
            preparer._finish_select_prepare("SELECT * FROM huge", self.out, "|", 10, "L")
        messages = [call.args[0] for call in printer.call_args_list]
        self.assertTrue(any("未使用 LIMIT" in msg for msg in messages))

    def test_bare_resolved_path_skips_ensure_dir(self):
        """realpath 无目录部分时不调用 ensure_dir。"""
        with (
            mock.patch.object(preparer, "validate_path_whitelist", return_value=True),
            mock.patch.object(preparer.os.path, "realpath", return_value="bare.txt"),
            mock.patch.object(preparer, "ensure_dir") as ensure,
        ):
            prepared = preparer._finish_select_prepare("SELECT 1", "/tmp/ignored.txt", "|", 10, "L")
        self.assertEqual(prepared["output_path"], "bare.txt")
        ensure.assert_not_called()


class PrepareSelectTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_select_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.out = os.path.join(self.work, "out.txt")

    def _prepare(self, task, safety=True, functions=True):
        with (
            mock.patch.object(preparer, "validate_path_whitelist", return_value=True),
            mock.patch.object(preparer, "validate_sql_safety", return_value=safety),
            mock.patch.object(preparer, "validate_sql_functions", return_value=functions),
        ):
            return preparer._prepare_select(0, task, TIME_PARAMS, "L", False)

    def test_single_statement(self):
        prepared = self._prepare({"sql": "SELECT {today}", "output_path": self.out})
        self.assertIsNotNone(prepared)
        self.assertEqual(prepared["statements"], ["SELECT 2026-11-12"])
        from modules.sql.execute_sql.config import DEFAULT_TIMEOUT

        self.assertEqual(prepared["timeout"], int(DEFAULT_TIMEOUT))

    def test_multi_statements_kept_in_order(self):
        prepared = self._prepare(
            {"sqls": ["SELECT 1", "SELECT 2"], "output_path": self.out, "timeout": 5}
        )
        self.assertEqual(prepared["statements"], ["SELECT 1", "SELECT 2"])
        self.assertEqual(prepared["timeout"], 5)

    def test_empty_statements_rejected(self):
        with mock.patch.object(preparer, "safe_print") as printer:
            prepared = self._prepare({"sqls": [], "output_path": self.out})
        self.assertIsNone(prepared)
        self.assertIn("未解析到任何有效 SQL 语句", printer.call_args.args[0])

    def test_safety_rejection(self):
        self.assertIsNone(
            self._prepare({"sql": "DELETE FROM t", "output_path": self.out}, safety=False)
        )

    def test_function_blacklist_rejection(self):
        self.assertIsNone(
            self._prepare(
                {"sql": "SELECT load_file('x')", "output_path": self.out}, functions=False
            )
        )


class PrepareDumpTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_dump_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.out = os.path.join(self.work, "dump.sql")

    def _prepare(self, task, tables_ok=True, db_ok=True, path_ok=True):
        with (
            mock.patch.object(preparer, "validate_table_names", return_value=tables_ok),
            mock.patch.object(preparer, "validate_database_name", return_value=db_ok),
            mock.patch.object(preparer, "validate_path_whitelist", return_value=path_ok),
        ):
            return preparer._prepare_dump(0, task, TIME_PARAMS, "L")

    def test_success_with_table_list(self):
        prepared = self._prepare(
            {"tables": ["t1", "t2"], "database": "db", "output_path": self.out}
        )
        self.assertEqual(prepared["type"], "dump")
        self.assertEqual(prepared["output_path"], os.path.realpath(self.out))
        self.assertIn("mysqldump db: t1, t2", prepared["sql_masked"])

    def test_bare_string_tables_normalized(self):
        prepared = self._prepare({"tables": "t1", "database": "db", "output_path": self.out})
        self.assertIn("t1", prepared["sql_masked"])

    def test_empty_tables_means_all(self):
        prepared = self._prepare({"tables": [], "database": "db", "output_path": self.out})
        self.assertIn("ALL TABLES", prepared["sql_masked"])

    def test_non_string_table_rejected(self):
        with mock.patch.object(preparer, "safe_print") as printer:
            prepared = self._prepare({"tables": [1], "output_path": self.out})
        self.assertIsNone(prepared)
        self.assertIn("tables 必须是字符串数组", printer.call_args.args[0])

    def test_invalid_table_name(self):
        self.assertIsNone(
            self._prepare({"tables": ["t1"], "output_path": self.out}, tables_ok=False)
        )

    def test_invalid_database(self):
        self.assertIsNone(
            self._prepare(
                {"tables": ["t1"], "database": "bad", "output_path": self.out}, db_ok=False
            )
        )

    def test_path_rejected(self):
        self.assertIsNone(self._prepare({"tables": [], "output_path": self.out}, path_ok=False))

    def test_bare_resolved_path_skips_ensure_dir(self):
        """realpath 无目录部分时不调用 ensure_dir。"""
        with (
            mock.patch.object(preparer, "validate_table_names", return_value=True),
            mock.patch.object(preparer, "validate_database_name", return_value=True),
            mock.patch.object(preparer, "validate_path_whitelist", return_value=True),
            mock.patch.object(preparer.os.path, "realpath", return_value="bare.sql"),
            mock.patch.object(preparer, "ensure_dir") as ensure,
        ):
            prepared = preparer._prepare_dump(
                0,
                {"tables": ["t1"], "database": "db", "output_path": self.out},
                TIME_PARAMS,
                "L",
            )
        self.assertEqual(prepared["output_path"], "bare.sql")
        self.assertEqual(prepared["type"], "dump")
        ensure.assert_not_called()


class PrepareClickhouseTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_ch_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.out = os.path.join(self.work, "out.tsv")

    def _prepare(self, task, safety=True):
        with (
            mock.patch.object(preparer, "validate_path_whitelist", return_value=True),
            mock.patch.object(preparer, "validate_sql_safety", return_value=safety),
            mock.patch.object(preparer, "validate_ch_functions", return_value=True),
        ):
            return preparer._prepare_clickhouse(0, task, TIME_PARAMS, "L")

    def test_single_statement(self):
        prepared = self._prepare({"sql": "SELECT 1 LIMIT 10", "output_path": self.out})
        self.assertIsNotNone(prepared)
        self.assertEqual(prepared["final_sql"], "SELECT 1 LIMIT 10")
        from modules.sql.execute_sql.config import CLICKHOUSE_DEFAULT_TIMEOUT

        self.assertEqual(prepared["timeout"], int(CLICKHOUSE_DEFAULT_TIMEOUT))

    def test_multi_statement_joined(self):
        prepared = self._prepare({"sqls": ["SELECT 1", "SELECT 2"], "output_path": self.out})
        self.assertEqual(prepared["final_sql"], "SELECT 1;\nSELECT 2")

    def test_empty_statements_rejected(self):
        self.assertIsNone(self._prepare({"sqls": [], "output_path": self.out}))

    def test_safety_rejection(self):
        self.assertIsNone(
            self._prepare({"sql": "DROP TABLE t", "output_path": self.out}, safety=False)
        )


class PrepareTaskDispatchTest(unittest.TestCase):
    def test_disabled_returns_skipped(self):
        result = preparer._prepare_task(0, {"enabled": False}, TIME_PARAMS, False)
        self.assertTrue(result["skipped"])

    def test_invalid_returns_none(self):
        with mock.patch.object(preparer, "safe_print"):
            self.assertIsNone(preparer._prepare_task(0, {"sql": "SELECT 1"}, TIME_PARAMS, False))

    def test_select_dispatches(self):
        with mock.patch.object(preparer, "_prepare_select", return_value={"ok": 1}) as select:
            result = preparer._prepare_task(
                0, {"sql": "SELECT 1", "output_path": "/tmp/a"}, TIME_PARAMS, False
            )
        self.assertEqual(result, {"ok": 1})
        select.assert_called_once()


class LogTaskToFileTest(unittest.TestCase):
    def test_writes_header_and_result(self):
        with (
            mock.patch.object(preparer.os.path, "exists", return_value=False),
            mock.patch.object(preparer, "write_text") as write,
        ):
            preparer._log_task_to_file("任务 #1", "s", "e", 1.5, True, 5, "SELECT 1", "/tmp/o", "")
        path, content = write.call_args.args
        self.assertTrue(path.endswith("running.txt"))
        self.assertIn("执行日志", content)
        self.assertIn("状态: 成功", content)
        self.assertIn("行数: 5", content)
        self.assertIn("SELECT 1", content)
        self.assertTrue(write.call_args.kwargs["append"])

    def test_failure_includes_stderr(self):
        with (
            mock.patch.object(preparer.os.path, "exists", return_value=False),
            mock.patch.object(preparer, "write_text") as write,
        ):
            preparer._log_task_to_file("L", "s", "e", 0.1, False, 0, "S", "/tmp/o", "boom")
        content = write.call_args.args[1]
        self.assertIn("状态: 失败", content)
        self.assertIn("错误: boom", content)

    def test_unreadable_existing_log_still_writes_header(self):
        with (
            mock.patch.object(preparer.os.path, "exists", return_value=True),
            mock.patch("builtins.open", side_effect=OSError("denied")),
            mock.patch.object(preparer, "write_text") as write,
        ):
            preparer._log_task_to_file("L", "s", "e", 0.1, True, 1, "S", "/tmp/o", "")
        self.assertIn("执行日志", write.call_args.args[1])

    def test_existing_header_not_duplicated(self):
        """当天日志已有表头时不再重复写入表头。"""
        work = tempfile.mkdtemp(prefix="xhm_test_log_")
        self.addCleanup(shutil.rmtree, work, True)
        log_path = os.path.join(work, "running.txt")
        today = datetime.now().strftime("%Y-%m-%d")
        with open(log_path, "w", encoding="utf-8") as handle:
            handle.write("========\n{} 执行日志\n========\n".format(today))
        with (
            mock.patch.object(preparer, "__file__", os.path.join(work, "task_preparer.py")),
            mock.patch.object(preparer, "write_text") as write,
        ):
            preparer._log_task_to_file("L", "s", "e", 0.1, True, 1, "S", "/tmp/o", "")
        content = write.call_args.args[1]
        self.assertNotIn("执行日志", content)
        self.assertIn("状态: 成功", content)


class RenderTaskValuesTest(unittest.TestCase):
    def test_returns_joined_sql_and_path(self):
        task = {"sqls": ["SELECT '{today}'", "SELECT '{today}'"], "output_path": "/tmp/{today}.txt"}
        sql, path = preparer._render_task_values(0, task, TIME_PARAMS)
        self.assertEqual(sql, "SELECT '2026-11-12';\nSELECT '2026-11-12'")
        self.assertEqual(path, "/tmp/2026-11-12.txt")


if __name__ == "__main__":
    unittest.main()
