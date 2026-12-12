# -*- coding: utf-8 -*-
"""dml_ui 关键路径：头信息、步骤/结果/总结输出与确认交互。

全部走 stdout 捕获或 mock，不依赖真实 TTY；确认流程的输入一律 mock。
"""

import contextlib
import io
import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.sql.sql_dml import dml_ui


def _capture(callable_obj, *args, **kwargs):
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        result = callable_obj(*args, **kwargs)
    return result, buffer.getvalue()


class HeaderAndStepTest(unittest.TestCase):
    def test_print_header_transaction_mode(self):
        _result, out = _capture(
            dml_ui.print_header, 3, "/data/sql", "prod", "appdb", "utf8mb4", True
        )
        self.assertIn("SQL DML 批量执行", out)
        self.assertIn("文件目录: /data/sql", out)
        self.assertIn("文件数量: 3", out)
        self.assertIn("login-path=prod, database=appdb, charset=utf8mb4", out)
        self.assertIn("DML 包裹事务 (遇错自动 ROLLBACK)", out)

    def test_print_header_no_transaction(self):
        _result, out = _capture(dml_ui.print_header, 0, "/data/sql", "prod", "appdb", "gbk", False)
        self.assertIn("文件数量: 0", out)
        self.assertIn("禁用事务（逐条 autocommit）", out)

    def test_print_file_start(self):
        _result, out = _capture(dml_ui.print_file_start, 2, 5, "b.sql")
        self.assertIn("[2/5] 文件: b.sql", out)

    def test_print_step_with_and_without_detail(self):
        _result, out = _capture(dml_ui.print_step, "校验", "OK", "通过")
        self.assertIn("[校验] OK | 通过", out)
        _result, out = _capture(dml_ui.print_step, "执行", "启动")
        self.assertIn("[执行] 启动", out)
        self.assertNotIn("|", out)

    def test_print_verbose_respects_flag(self):
        _result, out = _capture(dml_ui.print_verbose, "detail", False)
        self.assertEqual(out, "")
        _result, out = _capture(dml_ui.print_verbose, "detail", True)
        self.assertIn("[verbose] detail", out)


class PrintResultTest(unittest.TestCase):
    def _render(self, *args, **kwargs):
        return _capture(dml_ui.print_result, *args, **kwargs)[1]

    def test_success_line(self):
        out = self._render(1, 2, "a.sql", True, 3, 7, 0.25)
        self.assertIn("[结果] [1/2] a.sql | OK | 3 stmts | 7 rows | 0.25s", out)

    def test_skipped_default_reason(self):
        out = self._render(1, 1, "a.sql", False, 0, 0, 0.0, skipped=True)
        self.assertIn("| SKIPPED | 跳过", out)

    def test_skipped_custom_reason(self):
        out = self._render(1, 1, "a.sql", False, 0, 0, 0.0, error="dry-run", skipped=True)
        self.assertIn("| SKIPPED | dry-run", out)

    def test_failed_with_rollback_and_error(self):
        out = self._render(2, 3, "b.sql", False, 4, 0, 1.5, error="boom", rolled_back=True)
        self.assertIn("[结果] [2/3] b.sql | FAILED | 4 stmts | 1.50s | 已回滚 | boom", out)

    def test_failed_error_truncated_to_120(self):
        out = self._render(1, 1, "a.sql", False, 1, 0, 0.0, error="x" * 200)
        self.assertIn("x" * 120, out)
        self.assertNotIn("x" * 121, out)

    def test_failed_without_error_shows_only_counts(self):
        out = self._render(1, 1, "a.sql", False, 2, 0, 0.0)
        self.assertIn("| FAILED | 2 stmts | 0.00s", out)
        self.assertNotIn("已回滚", out)


class PrintSummaryTest(unittest.TestCase):
    def test_basic_summary(self):
        _result, out = _capture(dml_ui.print_summary, 3, 2, 1, 0, 1.25, [], [], "/tmp/sql_dml.log")
        self.assertIn("执行总结", out)
        self.assertIn("总文件数: 3", out)
        self.assertIn("成功: 2", out)
        self.assertIn("失败: 1", out)
        self.assertIn("跳过: 0", out)
        self.assertIn("总耗时: 1.25s", out)
        self.assertIn("审计日志: /tmp/sql_dml.log", out)
        self.assertNotIn("失败清单", out)
        self.assertNotIn("跳过清单", out)

    def test_failed_and_skipped_lists(self):
        failed = [
            {
                "idx": 2,
                "total": 3,
                "file": "b.sql",
                "error": "boom",
                "rolled_back": True,
            }
        ]
        skipped = [{"idx": 3, "total": 3, "file": "c.sql", "reason": "dry-run"}]
        _result, out = _capture(dml_ui.print_summary, 3, 1, 1, 1, 0.5, failed, skipped, "log")
        self.assertIn("失败清单:", out)
        self.assertIn("[2/3] b.sql: boom | 已回滚", out)
        self.assertIn("跳过清单:", out)
        self.assertIn("[3/3] c.sql: dry-run", out)


class ConfirmHighRiskTest(unittest.TestCase):
    """确认交互的输入异常与取消文案（输入全部 mock）。"""

    def test_json_mode_rejects_with_message(self):
        with mock.patch.object(dml_ui, "safe_print") as printer:
            result = dml_ui.confirm_high_risk("a.sql", ["DROP"], "DROP TABLE t", True)
        self.assertFalse(result)
        messages = [call.args[0] for call in printer.call_args_list]
        self.assertTrue(any("JSON 模式跳过高风险操作" in m for m in messages))

    def test_input_oserror_rejects_as_non_interactive(self):
        with (
            mock.patch("builtins.input", side_effect=OSError("closed")),
            mock.patch.object(dml_ui, "safe_print") as printer,
        ):
            result = dml_ui.confirm_high_risk("a.sql", ["DROP"], "DROP TABLE t", False)
        self.assertFalse(result)
        self.assertTrue(
            any("非交互式终端，默认拒绝" in m for m in [c.args[0] for c in printer.call_args_list])
        )

    def test_input_runtime_error_rejects(self):
        with (
            mock.patch("builtins.input", side_effect=RuntimeError("no stdin")),
            mock.patch.object(dml_ui, "safe_print"),
        ):
            self.assertFalse(dml_ui.confirm_high_risk("a.sql", ["DROP"], "DROP TABLE t", False))

    def test_cancel_message(self):
        with (
            mock.patch("builtins.input", return_value="no"),
            mock.patch.object(dml_ui, "safe_print") as printer,
        ):
            self.assertFalse(dml_ui.confirm_high_risk("a.sql", ["DROP"], "DROP TABLE t", False))
        self.assertTrue(
            any("用户取消执行" in m for m in [c.args[0] for c in printer.call_args_list])
        )

    def test_yes_sleeps_then_accepts(self):
        with (
            mock.patch("builtins.input", return_value="YES"),
            mock.patch.object(dml_ui.time, "sleep") as sleep,
            mock.patch.object(dml_ui, "safe_print"),
        ):
            self.assertTrue(dml_ui.confirm_high_risk("a.sql", ["DROP"], "DROP TABLE t", False))
        sleep.assert_called_once_with(5)


if __name__ == "__main__":
    unittest.main()
