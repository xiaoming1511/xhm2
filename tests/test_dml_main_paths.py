# -*- coding: utf-8 -*-
"""sql_dml CLI 关键路径：参数解析、文件收集、校验/闸门/执行流程与退出码。

锁、审计日志、mysql 执行、终端输入全部 mock，临时 SQL 文件放在
tempfile 目录并清理；断言集中在返回值、审计调用参数、输出文案与退出码。
"""

import argparse
import contextlib
import io
import os
import runpy
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common.exceptions import ValidationError
from modules.sql.sql_dml import __main__ as cli


def _args(**overrides):
    params = {
        "paths": ["/tmp/sql"],
        "login_path": "p",
        "database": "d",
        "charset": "utf8mb4",
        "timeout": 30,
        "dry_run": False,
        "verbose": False,
        "stop_on_error": False,
        "no_transaction": False,
        "allow_ddl": False,
        "json": False,
    }
    params.update(overrides)
    return argparse.Namespace(**params)


def _context(args=None, task=None):
    return cli._ExecutionContext(
        task if task is not None else {"login_path": "p", "database": "d", "charset": "utf8mb4"},
        args if args is not None else _args(),
        "batch1",
        "/tmp/x.log",
        1,
        2,
        "a.sql",
    )


class DelegationTest(unittest.TestCase):
    """CLI 对 safety/runner/ui 的转发层（含惰性风险常量）。"""

    def test_safety_delegates(self):
        fake = mock.MagicMock()
        fake.RISK_HIGH = "HIGH"
        fake.validate_file_integrity.return_value = (True, "OK")
        fake.validate_syntax.return_value = (True, "OK")
        fake.classify_risk.return_value = ("LOW", [])
        fake.contains_ddl.return_value = False
        fake.split_statements.return_value = ["x"]
        with mock.patch.object(cli, "_get_dml_safety", return_value=fake):
            self.assertEqual(cli._get_risk_high(), "HIGH")
            self.assertEqual(cli.validate_file_integrity("s", "a.sql"), (True, "OK"))
            self.assertEqual(cli.validate_syntax({}, "s", 5), (True, "OK"))
            self.assertEqual(cli.classify_risk("s"), ("LOW", []))
            self.assertFalse(cli.contains_ddl("s"))
            self.assertEqual(cli.split_statements("s"), ["x"])

    def test_lazy_loaders_return_real_modules(self):
        self.assertTrue(hasattr(cli._get_dml_safety(), "classify_risk"))
        self.assertTrue(hasattr(cli._get_dml_runner(), "execute_sql_file"))
        self.assertTrue(hasattr(cli._get_dml_ui(), "print_header"))

    def test_runner_delegates(self):
        fake = mock.MagicMock()
        fake.ensure_audit_writable.return_value = (True, "")
        fake.execute_sql_file.return_value = (True, 1, 1, "", False)
        fake.write_audit_log.return_value = True
        with mock.patch.object(cli, "_get_dml_runner", return_value=fake):
            self.assertEqual(cli.ensure_audit_writable("x"), (True, ""))
            self.assertTrue(cli.execute_sql_file({}, "s", "a.sql", 30, True))
            self.assertTrue(
                cli.write_audit_log(
                    "x", "b", 1, 1, "a.sql", "LOW", True, 1, 1, 0.1, "", False, False, "s"
                )
            )

    def test_ui_delegates(self):
        fake = mock.MagicMock()
        with mock.patch.object(cli, "_get_dml_ui", return_value=fake):
            cli.print_header(1, "d", "p", "db", "utf8mb4", True)
            cli.print_file_start(1, 1, "a.sql")
            cli.print_step("校验", "OK")
            cli.print_verbose("x", True)
            cli.confirm_high_risk("a.sql", ["DROP"], "sql", False)
            cli.print_result(1, 1, "a.sql", True, 1, 1, 0.1)
            cli.print_summary(1, 1, 0, 0, 0.1, [], [], "log")
        self.assertEqual(fake.print_header.call_args.args[0], 1)
        self.assertEqual(fake.print_file_start.call_args.args[2], "a.sql")
        self.assertEqual(fake.print_step.call_args.args[0], "校验")
        self.assertEqual(fake.print_verbose.call_args.args[0], "x")
        self.assertEqual(fake.confirm_high_risk.call_args.args[0], "a.sql")
        self.assertEqual(fake.print_result.call_args.args[0], 1)
        self.assertEqual(fake.print_summary.call_args.args[0], 1)


class CollectSqlFilesTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_dml_files_")
        self.addCleanup(shutil.rmtree, self.work, True)
        for name in ("a.sql", "B.SQL", "c.txt"):
            with open(os.path.join(self.work, name), "w", encoding="utf-8") as handle:
                handle.write("SELECT 1;")
        os.makedirs(os.path.join(self.work, "nested"))
        with open(os.path.join(self.work, "nested", "d.sql"), "w", encoding="utf-8") as handle:
            handle.write("SELECT 1;")
        os.makedirs(os.path.join(self.work, "empty"))

    def test_directory_sorted_and_filtered(self):
        files = cli.collect_sql_files(_args(paths=[self.work]))
        self.assertEqual(
            files,
            [os.path.join(self.work, "B.SQL"), os.path.join(self.work, "a.sql")],
        )

    def test_explicit_file_accepted(self):
        files = cli.collect_sql_files(_args(paths=[os.path.join(self.work, "a.sql")]))
        self.assertEqual(files, [os.path.abspath(os.path.join(self.work, "a.sql"))])

    def test_directory_and_file_are_deduped(self):
        files = cli.collect_sql_files(_args(paths=[self.work, os.path.join(self.work, "a.sql")]))
        self.assertEqual(len(files), 2)
        self.assertEqual(len(set(files)), 2)

    def test_missing_path_raises(self):
        with self.assertRaises(ValidationError) as ctx:
            cli.collect_sql_files(_args(paths=[os.path.join(self.work, "nope.sql")]))
        self.assertIn("路径不存在", str(ctx.exception))

    def test_empty_directory_returns_empty(self):
        empty = os.path.join(self.work, "empty")
        self.assertEqual(cli.collect_sql_files(_args(paths=[empty])), [])


class ParseArgsTest(unittest.TestCase):
    def _parse(self, argv):
        with mock.patch.object(sys, "argv", ["sql_dml", *argv]):
            return cli.parse_args()

    def test_defaults(self):
        args = self._parse(["a.sql", "--login-path", "p", "--database", "d"])
        self.assertEqual(args.paths, ["a.sql"])
        self.assertEqual(args.charset, "utf8mb4")
        self.assertEqual(args.timeout, 1800)
        for flag in ("dry_run", "verbose", "stop_on_error", "no_transaction", "allow_ddl", "json"):
            self.assertFalse(getattr(args, flag), flag)

    def test_all_flags(self):
        args = self._parse(
            [
                "a.sql",
                "b.sql",
                "--login-path",
                "p",
                "--database",
                "d",
                "--charset",
                "gbk",
                "--timeout",
                "5",
                "--dry-run",
                "--verbose",
                "--stop-on-error",
                "--no-transaction",
                "--allow-ddl",
                "--json",
            ]
        )
        self.assertEqual(args.paths, ["a.sql", "b.sql"])
        self.assertEqual(args.charset, "gbk")
        self.assertEqual(args.timeout, 5)
        self.assertTrue(args.dry_run)
        self.assertTrue(args.verbose)
        self.assertTrue(args.stop_on_error)
        self.assertTrue(args.no_transaction)
        self.assertTrue(args.allow_ddl)
        self.assertTrue(args.json)

    def test_missing_required_exits_two(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                self._parse(["a.sql"])
        self.assertEqual(ctx.exception.code, 2)

    def test_invalid_timeout_exits_two(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                self._parse(["a.sql", "--login-path", "p", "--database", "d", "--timeout", "x"])
        self.assertEqual(ctx.exception.code, 2)

    def test_help_exits_zero(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as ctx:
                self._parse(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("SQL DML", out.getvalue())


class ReadAndValidateTest(unittest.TestCase):
    def test_read_error_marks_failed_and_audits(self):
        with (
            mock.patch.object(cli, "read_text_auto", side_effect=OSError("io")),
            mock.patch.object(cli, "print_step"),
            mock.patch.object(cli, "write_audit_log") as audit,
        ):
            result, content = cli._read_and_validate("/x/a.sql", "log", "b", 1, 2, "a.sql")
        self.assertEqual(content, "")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "读取失败: io")
        audit.assert_called_once()

    def test_integrity_failure_marks_failed(self):
        with (
            mock.patch.object(cli, "read_text_auto", return_value="SELECT 1"),
            mock.patch.object(
                cli, "validate_file_integrity", return_value=(False, "未找到语句终止符 ';'")
            ),
            mock.patch.object(cli, "print_step"),
            mock.patch.object(cli, "write_audit_log") as audit,
        ):
            result, content = cli._read_and_validate("/x/a.sql", "log", "b", 1, 2, "a.sql")
        self.assertEqual(content, "")
        self.assertEqual(result["status"], "failed")
        self.assertIn("未找到语句终止符", result["error"])
        self.assertTrue(audit.call_args.args[11])  # skipped=True

    def test_valid_file_returns_content(self):
        with (
            mock.patch.object(cli, "read_text_auto", return_value="SELECT 1;"),
            mock.patch.object(cli, "validate_file_integrity", return_value=(True, "OK")),
            mock.patch.object(cli, "print_step") as step,
            mock.patch.object(cli, "write_audit_log") as audit,
        ):
            result, content = cli._read_and_validate("/x/a.sql", "log", "b", 1, 2, "a.sql")
        self.assertEqual(result, {})
        self.assertEqual(content, "SELECT 1;")
        audit.assert_not_called()
        self.assertEqual(step.call_args.args, ("校验", "OK", "OK"))


class ValidateSqlSyntaxTest(unittest.TestCase):
    def test_success(self):
        result = cli._init_result(1, 1, "a.sql")
        with (
            mock.patch.object(cli, "validate_syntax", return_value=(True, "OK")),
            mock.patch.object(cli, "print_step") as step,
        ):
            ok = cli._validate_sql_syntax("SELECT 1;", "LOW", result, _context())
        self.assertTrue(ok)
        self.assertEqual(step.call_args.args, ("语法", "OK", ""))

    def test_skip_note_is_shown(self):
        result = cli._init_result(1, 1, "a.sql")
        with (
            mock.patch.object(cli, "validate_syntax", return_value=(True, "SKIP")),
            mock.patch.object(cli, "print_step") as step,
        ):
            self.assertTrue(cli._validate_sql_syntax("SELECT 1;", "LOW", result, _context()))
        self.assertEqual(step.call_args.args, ("语法", "OK", "SKIP"))

    def test_failure_records_and_audits(self):
        result = cli._init_result(1, 1, "a.sql")
        with (
            mock.patch.object(cli, "validate_syntax", return_value=(False, "syntax near SELEC")),
            mock.patch.object(cli, "print_step"),
            mock.patch.object(cli, "write_audit_log") as audit,
        ):
            ok = cli._validate_sql_syntax("SELEC 1;", "LOW", result, _context())
        self.assertFalse(ok)
        self.assertEqual(result["error"], "语法错误: syntax near SELEC")
        audit.assert_called_once()


class HandleExecutionSkipTest(unittest.TestCase):
    def test_dry_run_skips_and_audits(self):
        result = cli._init_result(1, 1, "a.sql")
        with (
            mock.patch.object(cli, "print_step"),
            mock.patch.object(cli, "write_audit_log") as audit,
        ):
            skipped = cli._handle_execution_skip(
                "DELETE FROM t WHERE id=1;", "LOW", [], result, _context(_args(dry_run=True))
            )
        self.assertTrue(skipped)
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["error"], "dry-run")
        self.assertTrue(audit.call_args.args[11])

    def test_low_risk_continues(self):
        result = cli._init_result(1, 1, "a.sql")
        with mock.patch.object(cli, "confirm_high_risk") as confirm:
            skipped = cli._handle_execution_skip(
                "DELETE FROM t WHERE id=1;", "LOW", [], result, _context()
            )
        self.assertFalse(skipped)
        confirm.assert_not_called()

    def test_high_risk_confirmed_continues(self):
        result = cli._init_result(1, 1, "a.sql")
        with mock.patch.object(cli, "confirm_high_risk", return_value=True):
            skipped = cli._handle_execution_skip(
                "DELETE FROM t;", "HIGH", ["DELETE 无 WHERE"], result, _context()
            )
        self.assertFalse(skipped)

    def test_high_risk_rejected_cancels(self):
        result = cli._init_result(1, 1, "a.sql")
        with (
            mock.patch.object(cli, "confirm_high_risk", return_value=False),
            mock.patch.object(cli, "print_step") as step,
            mock.patch.object(cli, "write_audit_log") as audit,
        ):
            skipped = cli._handle_execution_skip(
                "DELETE FROM t;", "HIGH", ["DELETE 无 WHERE"], result, _context()
            )
        self.assertTrue(skipped)
        self.assertEqual(result["error"], "用户取消")
        self.assertEqual(step.call_args.args[:2], ("确认", "取消"))
        self.assertTrue(audit.called)


class RunSqlContentTest(unittest.TestCase):
    def test_success_aggregates_and_audits(self):
        result = cli._init_result(1, 1, "a.sql")
        with (
            mock.patch.object(
                cli, "execute_sql_file", return_value=(True, 2, 5, "", False)
            ) as execute,
            mock.patch.object(cli, "print_result") as show,
            mock.patch.object(cli, "write_audit_log") as audit,
            mock.patch.object(cli, "print_step"),
            mock.patch.object(cli.time, "time", side_effect=[10.0, 10.5]),
        ):
            out = cli._run_sql_content("UPDATE t SET a=1 WHERE id=1;", "LOW", result, _context())
        self.assertEqual(out["status"], "success")
        self.assertEqual(out["stmts"], 2)
        self.assertEqual(out["rows"], 5)
        self.assertEqual(out["elapsed"], 0.5)
        self.assertEqual(execute.call_args.args[4], True)
        self.assertTrue(audit.call_args.args[6])
        self.assertEqual(show.call_args.args[4], 2)

    def test_failure_and_no_transaction(self):
        result = cli._init_result(1, 1, "a.sql")
        with (
            mock.patch.object(
                cli, "execute_sql_file", return_value=(False, 1, 0, "boom", True)
            ) as execute,
            mock.patch.object(cli, "print_result"),
            mock.patch.object(cli, "write_audit_log") as audit,
            mock.patch.object(cli, "print_step"),
            mock.patch.object(cli.time, "time", return_value=1.0),
        ):
            out = cli._run_sql_content(
                "DELETE FROM t WHERE id=1;", "LOW", result, _context(_args(no_transaction=True))
            )
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["error"], "boom")
        self.assertEqual(execute.call_args.args[4], False)
        self.assertFalse(audit.call_args.args[6])
        self.assertTrue(audit.call_args.args[12])


class ExecuteSqlContentTest(unittest.TestCase):
    """语法校验失败时必须在执行前返回，且不再进入 dry-run/确认/执行。"""

    def test_syntax_failure_returns_without_executing(self):
        with (
            mock.patch.object(cli, "classify_risk", return_value=("LOW", [])),
            mock.patch.object(cli, "contains_ddl", return_value=False),
            mock.patch.object(cli, "print_step"),
            mock.patch.object(cli, "_validate_sql_syntax", return_value=False),
            mock.patch.object(cli, "_handle_execution_skip") as skip,
            mock.patch.object(cli, "_run_sql_content") as run,
        ):
            result = cli._execute_sql_content(
                "SELEC 1;", "a.sql", {}, _args(), "batch1", "/tmp/x.log", 1, 2
            )
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["file"], "a.sql")
        skip.assert_not_called()
        run.assert_not_called()

    def test_ddl_gate_blocks_before_syntax_check(self):
        with (
            mock.patch.object(cli, "classify_risk", return_value=("HIGH", ["DROP"])),
            mock.patch.object(cli, "contains_ddl", return_value=True),
            mock.patch.object(cli, "print_step"),
            mock.patch.object(cli, "write_audit_log") as audit,
            mock.patch.object(cli, "_validate_sql_syntax") as syntax,
            mock.patch.object(cli, "_run_sql_content") as run,
        ):
            result = cli._execute_sql_content(
                "DROP TABLE t;", "a.sql", {}, _args(), "batch1", "/tmp/x.log", 1, 1
            )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "DDL 未授权: 需要 --allow-ddl")
        syntax.assert_not_called()
        run.assert_not_called()
        audit.assert_called_once()


class ProcessOneFileTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_dml_process_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.path = os.path.join(self.work, "a.sql")
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("DELETE FROM t WHERE id=1;")

    def test_delegates_to_execute_content(self):
        sentinel = {"status": "success"}
        with (
            mock.patch.object(cli, "print_file_start"),
            mock.patch.object(cli, "read_text_auto", return_value="DELETE FROM t WHERE id=1;"),
            mock.patch.object(cli, "validate_file_integrity", return_value=(True, "OK")),
            mock.patch.object(cli, "print_step"),
            mock.patch.object(cli, "_execute_sql_content", return_value=sentinel) as execute,
        ):
            result = cli.process_one_file(1, 1, self.path, _args(), {}, "b", "log")
        self.assertIs(result, sentinel)
        self.assertEqual(execute.call_args.args[1], "a.sql")

    def test_read_failure_short_circuits(self):
        with (
            mock.patch.object(cli, "print_file_start"),
            mock.patch.object(cli, "read_text_auto", side_effect=OSError("io")),
            mock.patch.object(cli, "print_step"),
            mock.patch.object(cli, "write_audit_log"),
            mock.patch.object(cli, "_execute_sql_content") as execute,
        ):
            result = cli.process_one_file(1, 1, self.path, _args(), {}, "b", "log")
        self.assertEqual(result["status"], "failed")
        execute.assert_not_called()


class ProcessFilesTest(unittest.TestCase):
    def test_releases_lock_and_collects(self):
        results = [{"status": "success"}, {"status": "failed"}]
        with (
            mock.patch.object(cli, "process_one_file", side_effect=results) as process,
            mock.patch.object(cli, "release_lock") as release,
        ):
            got, elapsed = cli._process_files(["a", "b"], _args(), {}, "b", "log", "/tmp/lock")
        self.assertEqual(got, results)
        self.assertEqual(process.call_count, 2)
        release.assert_called_once_with("/tmp/lock")
        self.assertGreaterEqual(elapsed, 0)

    def test_stop_on_error_breaks_after_failure(self):
        with (
            mock.patch.object(
                cli, "process_one_file", return_value={"status": "failed"}
            ) as process,
            mock.patch.object(cli, "release_lock"),
            mock.patch.object(cli, "safe_print") as printer,
        ):
            got, _elapsed = cli._process_files(
                ["a", "b", "c"], _args(stop_on_error=True), {}, "b", "log", "/tmp/lock"
            )
        self.assertEqual(len(got), 1)
        process.assert_called_once()
        self.assertTrue(any("--stop-on-error" in c.args[0] for c in printer.call_args_list))

    def test_lock_released_on_unexpected_exception(self):
        with (
            mock.patch.object(cli, "process_one_file", side_effect=RuntimeError("boom")),
            mock.patch.object(cli, "release_lock") as release,
        ):
            with self.assertRaises(RuntimeError):
                cli._process_files(["a"], _args(), {}, "b", "log", "/tmp/lock")
        release.assert_called_once_with("/tmp/lock")


class OutputSummaryTest(unittest.TestCase):
    RESULTS = [
        {"status": "success", "idx": 1, "total": 3, "file": "a.sql"},
        {"status": "failed", "idx": 2, "total": 3, "file": "b.sql", "error": "boom"},
        {"status": "skipped", "idx": 3, "total": 3, "file": "c.sql", "error": "dry-run"},
    ]

    def test_text_mode_success_does_not_exit(self):
        fmt = mock.MagicMock()
        with mock.patch.object(cli, "print_summary") as summary:
            cli._output_summary(self.RESULTS[:1], 1.0, "log", "b", _args(json=False), fmt)
        self.assertFalse(fmt.add_error.called)
        summary.assert_called_once()
        self.assertEqual(summary.call_args.args[:4], (1, 1, 0, 0))

    def test_text_mode_failure_exits_nonzero(self):
        fmt = mock.MagicMock()
        with mock.patch.object(cli, "print_summary") as summary:
            with self.assertRaises(SystemExit) as ctx:
                cli._output_summary(self.RESULTS, 1.0, "log", "b", _args(json=False), fmt)
        self.assertEqual(ctx.exception.code, 1)
        fmt.add_error.assert_called_once_with("1 个 SQL 文件执行失败")
        self.assertEqual(summary.call_args.args[:4], (3, 1, 1, 1))
        skipped = summary.call_args.args[6]
        self.assertEqual(skipped[0]["reason"], "dry-run")

    def test_json_mode_uses_formatter_exit_code(self):
        fmt = mock.MagicMock()
        fmt.output_result.return_value = 3
        with mock.patch.object(cli, "print_summary"):
            with self.assertRaises(SystemExit) as ctx:
                cli._output_summary(self.RESULTS, 1.0, "log", "b", _args(json=True), fmt)
        self.assertEqual(ctx.exception.code, 3)
        fmt.success.assert_called_once()
        payload = fmt.success.call_args.kwargs["data"]
        self.assertEqual(payload["total"], 3)
        self.assertEqual(payload["failed"], 1)

    def test_json_mode_success_no_exit(self):
        fmt = mock.MagicMock()
        fmt.output_result.return_value = 0
        with mock.patch.object(cli, "print_summary"):
            cli._output_summary(self.RESULTS[:1], 0.5, "log", "b", _args(json=True), fmt)
        self.assertFalse(fmt.add_error.called)


class MainTest(unittest.TestCase):
    def _run_main(self, args, files, lock="/tmp/lock", audit=(True, "")):
        with (
            mock.patch.object(cli, "parse_args", return_value=args),
            mock.patch.object(cli, "collect_sql_files", return_value=files),
            mock.patch.object(cli, "acquire_lock", return_value=lock) as acquire,
            mock.patch.object(cli, "ensure_audit_writable", return_value=audit) as ensure,
            mock.patch.object(cli, "print_header") as header,
            mock.patch.object(cli, "safe_print"),
            mock.patch.object(
                cli, "_process_files", return_value=([{"status": "success"}], 0.5)
            ) as process,
            mock.patch.object(cli, "_output_summary") as summary,
        ):
            cli.main()
        return acquire, ensure, header, process, summary

    def test_happy_path_wires_task_and_log(self):
        args = _args(paths=["/data/sql"])
        acquire, ensure, header, process, summary = self._run_main(args, ["/data/sql/a.sql"])
        acquire.assert_called_once_with("/data/sql", lock_prefix="sql_dml_")
        ensure.assert_called_once_with(os.path.join("/data/sql", "sql_dml.log"))
        header.assert_called_once_with(1, "/data/sql", "p", "d", "utf8mb4", True)
        task = process.call_args.args[2]
        self.assertEqual(task, {"login_path": "p", "database": "d", "charset": "utf8mb4"})
        self.assertEqual(len(process.call_args.args[3]), 12)
        self.assertEqual(process.call_args.args[4], "/data/sql/sql_dml.log")
        summary.assert_called_once()

    def test_no_files_exits_two(self):
        with (
            mock.patch.object(cli, "parse_args", return_value=_args()),
            mock.patch.object(cli, "collect_sql_files", return_value=[]),
            mock.patch("common.utils.safe_print") as printer,
        ):
            with self.assertRaises(SystemExit) as ctx:
                cli.main()
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("未找到 SQL 文件", printer.call_args.args[0])

    def test_lock_failure_exits_two(self):
        with (
            mock.patch.object(cli, "parse_args", return_value=_args()),
            mock.patch.object(cli, "collect_sql_files", return_value=["/data/sql/a.sql"]),
            mock.patch.object(cli, "acquire_lock", return_value=None),
            mock.patch("common.utils.safe_print") as printer,
        ):
            with self.assertRaises(SystemExit) as ctx:
                cli.main()
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("无法获取进程锁", printer.call_args.args[0])

    def test_audit_unavailable_exits_two_without_executing(self):
        with (
            mock.patch.object(cli, "parse_args", return_value=_args()),
            mock.patch.object(cli, "collect_sql_files", return_value=["/data/sql/a.sql"]),
            mock.patch.object(cli, "acquire_lock", return_value="/tmp/lock"),
            mock.patch.object(cli, "ensure_audit_writable", return_value=(False, "目录只读")),
            mock.patch("common.utils.safe_print") as printer,
            mock.patch.object(cli, "_process_files") as process,
        ):
            with self.assertRaises(SystemExit) as ctx:
                cli.main()
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("审计日志不可用", printer.call_args.args[0])
        process.assert_not_called()

    def test_module_entrypoint_help(self):
        with (
            mock.patch.object(sys, "argv", ["sql_dml", "--help"]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as ctx:
                runpy.run_module("modules.sql.sql_dml", run_name="__main__", alter_sys=True)
        self.assertEqual(ctx.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
