# -*- coding: utf-8 -*-
"""dml_runner 关键路径：命令准备、子进程执行、结果聚合与审计留痕。

mysql 子进程、字符集探测、执行器导入全部 mock；审计日志写进 tempfile
临时目录并在用例结束时清理。断言集中在返回值、对子进程的输入 SQL 与
生成的审计文件内容，不连接任何真实数据库。
"""

import os
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.sql.sql_dml import dml_runner


class _FakeExecutor:
    """mysql_client 替身：只实现 dml_runner 用到的接口。"""

    def __init__(self):
        self.charset = "utf8mb4"
        self.codec = "utf-8"
        self.start_result = None
        self.start_exc = None
        self.final_result = (0, "")
        self.final_exc = None
        self.cleanup_calls = []
        self.cmd = ["mysql", "--login-path=p"]

    def _get_task_charset(self, task):
        return self.charset

    def _mysql_charset_to_codec(self, charset):
        return self.codec

    def build_mysql_cmd(self, task, sql=None):
        return list(self.cmd)

    def _start_proc(self, cmd, timeout, stdin_data=None):
        if self.start_exc is not None:
            raise self.start_exc
        stdout = mock.Mock()
        stdout.read.return_value = b"Query OK, 3 rows affected"
        proc = mock.Mock()
        proc.stdout = stdout
        return proc, "timer", "thread", {}

    def _finalize_mysql_proc(self, proc, timer, stderr_thread, stderr_buffer):
        if self.final_exc is not None:
            raise self.final_exc
        return self.final_result

    def _cleanup_on_exception(self, proc, tmp_path):
        self.cleanup_calls.append((proc, tmp_path))


class ImportExecutorTest(unittest.TestCase):
    """执行器懒加载：成功缓存、失败缓存、失败文案。"""

    def setUp(self):
        self._saved = (dml_runner._executor_mod, dml_runner._executor_err)
        dml_runner._executor_mod = None
        dml_runner._executor_err = None
        self.addCleanup(self._restore)

    def _restore(self):
        dml_runner._executor_mod, dml_runner._executor_err = self._saved

    def test_success_returns_module_and_caches(self):
        module, err = dml_runner._import_executor()
        self.assertIsNotNone(module)
        self.assertIsNone(err)
        self.assertTrue(hasattr(module, "run_mysql_query"))

    def test_import_failure_returns_error_and_caches(self):
        with mock.patch.object(
            dml_runner, "import_from_root", side_effect=ImportError("no mysql")
        ) as importer:
            first = dml_runner._import_executor()
            second = dml_runner._import_executor()
        self.assertEqual(first, (None, "no mysql"))
        self.assertEqual(second, (None, "no mysql"))
        importer.assert_called_once()


class ParseAffectedRowsTest(unittest.TestCase):
    CASES = [
        ("Query OK, 3 rows affected", "", 3),
        ("Query OK, 1 row affected", "", 1),
        ("Records: 5  Duplicates: 0  Warnings: 0", "", 5),
        ("", "Records: 2  Duplicates: 0  Warnings: 0", 2),
        ("Query OK, 2 rows affected\nRecords: 5  Duplicates: 0", "", 7),
        ("nothing useful", "Query OK, 4 rows affected", 4),
        ("", "", 0),
    ]

    def test_matrix(self):
        for stdout, stderr, expected in self.CASES:
            with self.subTest(stdout=stdout, stderr=stderr):
                self.assertEqual(dml_runner.parse_affected_rows(stdout, stderr), expected)


class PrepareSqlAndCmdTest(unittest.TestCase):
    def test_executor_missing_returns_reason(self):
        with mock.patch.object(dml_runner, "_import_executor", return_value=(None, "boom")):
            result, err = dml_runner._prepare_sql_and_cmd({}, "SELECT 1;", True, False)
        self.assertEqual(result, None)
        self.assertEqual(err, "无法加载 mysql_client: boom")

    def test_transaction_wraps_and_adds_terminator(self):
        executor = _FakeExecutor()
        with mock.patch.object(dml_runner, "_import_executor", return_value=(executor, None)):
            result, err = dml_runner._prepare_sql_and_cmd({}, "DELETE FROM t", True, False)
        self.assertIsNone(err)
        _exec, cmd, final_sql, codec = result
        self.assertEqual(cmd, executor.cmd)
        self.assertEqual(codec, "utf-8")
        self.assertEqual(final_sql, "START TRANSACTION;\nDELETE FROM t;\nCOMMIT;\n")

    def test_existing_terminator_not_doubled(self):
        executor = _FakeExecutor()
        with (
            mock.patch.object(dml_runner, "_import_executor", return_value=(executor, None)),
            mock.patch.object(dml_runner, "safe_print"),
        ):
            result, _err = dml_runner._prepare_sql_and_cmd({}, "DELETE FROM t;  \n", True, False)
        final_sql = result[2]
        self.assertEqual(final_sql.count(";"), 3)
        self.assertIn("DELETE FROM t;\nCOMMIT;", final_sql)

    def test_no_transaction_keeps_content(self):
        executor = _FakeExecutor()
        with mock.patch.object(dml_runner, "_import_executor", return_value=(executor, None)):
            result, _err = dml_runner._prepare_sql_and_cmd({}, "DELETE FROM t", False, False)
        self.assertEqual(result[2], "DELETE FROM t")

    def test_verbose_prints_preview_and_command(self):
        executor = _FakeExecutor()
        long_sql = "UPDATE t SET a=1 WHERE id=1; " + ("x" * 400)
        with (
            mock.patch.object(dml_runner, "_import_executor", return_value=(executor, None)),
            mock.patch.object(dml_runner, "safe_print") as printer,
        ):
            dml_runner._prepare_sql_and_cmd({}, long_sql, False, True)
        messages = [call.args[0] for call in printer.call_args_list]
        self.assertTrue(any("[verbose] SQL 预览" in m for m in messages))
        self.assertTrue(any(m.endswith("...") for m in messages))
        self.assertTrue(any("stdin=SQL" in m for m in messages))


class RunMysqlSubprocessTest(unittest.TestCase):
    def test_success_returns_stdout_and_elapsed(self):
        executor = _FakeExecutor()
        with mock.patch.object(dml_runner.time, "time", side_effect=[10.0, 12.5]):
            ok, stdout, stderr, elapsed = dml_runner._run_mysql_subprocess(
                executor, ["mysql"], b"SELECT 1;", 30
            )
        self.assertTrue(ok)
        self.assertEqual(stdout, "Query OK, 3 rows affected")
        self.assertEqual(stderr, "")
        self.assertAlmostEqual(elapsed, 2.5)

    def test_nonzero_exit_is_failure(self):
        executor = _FakeExecutor()
        executor.final_result = (2, "boom")
        with mock.patch.object(dml_runner.time, "time", return_value=1.0):
            ok, _stdout, stderr, elapsed = dml_runner._run_mysql_subprocess(
                executor, ["mysql"], b"SELECT 1;", 30
            )
        self.assertFalse(ok)
        self.assertEqual(stderr, "boom")
        self.assertEqual(elapsed, 0.0)

    def test_start_error_returns_failure(self):
        executor = _FakeExecutor()
        executor.start_exc = ValueError("spawn failed")
        ok, stdout, stderr, elapsed = dml_runner._run_mysql_subprocess(
            executor, ["mysql"], b"SELECT 1;", 30
        )
        self.assertFalse(ok)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "spawn failed")
        self.assertEqual(elapsed, 0.0)

    def test_stdout_read_error_cleans_up(self):
        executor = _FakeExecutor()

        def _start(cmd, timeout, stdin_data=None):
            stdout = mock.Mock()
            stdout.read.side_effect = OSError("read failed")
            proc = mock.Mock()
            proc.stdout = stdout
            return proc, None, None, {}

        executor._start_proc = _start
        ok, stdout, stderr, elapsed = dml_runner._run_mysql_subprocess(
            executor, ["mysql"], b"SELECT 1;", 30
        )
        self.assertFalse(ok)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "read failed")
        self.assertEqual(elapsed, 0.0)
        self.assertEqual(len(executor.cleanup_calls), 1)

    def test_finalize_error_cleans_up(self):
        executor = _FakeExecutor()
        executor.final_exc = KeyError("missing")
        ok, _stdout, stderr, _elapsed = dml_runner._run_mysql_subprocess(
            executor, ["mysql"], b"SELECT 1;", 30
        )
        self.assertFalse(ok)
        self.assertIn("missing", stderr)
        self.assertEqual(len(executor.cleanup_calls), 1)


class ExecuteSqlFileTest(unittest.TestCase):
    """执行主流程：准备失败、成功聚合、失败分支、编码兜底。"""

    def _run(self, sql, prepared, subprocess_result, use_transaction=True, verbose=False):
        with (
            mock.patch.object(dml_runner, "_prepare_sql_and_cmd", return_value=(prepared, None)),
            mock.patch.object(
                dml_runner, "_run_mysql_subprocess", return_value=subprocess_result
            ) as runner,
            mock.patch.object(dml_runner, "safe_print") as printer,
        ):
            result = dml_runner.execute_sql_file({}, sql, "a.sql", 30, use_transaction, verbose)
        return result, runner, printer

    def test_prepare_error_returns_failure(self):
        with (
            mock.patch.object(
                dml_runner, "_prepare_sql_and_cmd", return_value=(None, "load failed")
            ),
            mock.patch.object(dml_runner, "_run_mysql_subprocess") as runner,
            mock.patch.object(dml_runner, "safe_print"),
        ):
            result = dml_runner.execute_sql_file({}, "DELETE FROM t WHERE id=1;", "a.sql", 30, True)
        self.assertEqual(result, (False, 1, 0, "load failed", False))
        runner.assert_not_called()

    def test_success_aggregates_rows(self):
        executor = _FakeExecutor()
        result, _runner, printer = self._run(
            "UPDATE t SET a=1 WHERE id=1;",
            (executor, ["mysql"], "UPDATE t SET a=1 WHERE id=1;", "utf-8"),
            (True, "Query OK, 3 rows affected", "", 0.5),
            use_transaction=False,
            verbose=True,
        )
        self.assertEqual(result, (True, 1, 3, "", False))
        self.assertTrue(any("[verbose] stdout" in call.args[0] for call in printer.call_args_list))

    def test_failure_reports_rolled_back_in_transaction(self):
        executor = _FakeExecutor()
        result, _runner, _printer = self._run(
            "DELETE FROM t WHERE id=1;",
            (executor, ["mysql"], "DELETE FROM t WHERE id=1;", "utf-8"),
            (False, "", "boom", 0.5),
            use_transaction=True,
        )
        self.assertEqual(result[0], False)
        self.assertEqual(result[1], 1)
        self.assertEqual(result[2], 0)
        self.assertEqual(result[3], "boom")
        self.assertTrue(result[4])

    def test_failure_without_transaction_is_not_rolled_back(self):
        executor = _FakeExecutor()
        result, _runner, _printer = self._run(
            "DELETE FROM t WHERE id=1;",
            (executor, ["mysql"], "DELETE FROM t WHERE id=1;", "utf-8"),
            (False, "", "", 0.5),
            use_transaction=False,
        )
        self.assertFalse(result[4])
        self.assertEqual(result[3], "mysql 退出码")

    def test_implicit_commit_disables_transaction(self):
        executor = _FakeExecutor()
        sql = "LOCK TABLES t WRITE; DELETE FROM t WHERE id=1;"
        with (
            mock.patch.object(
                dml_runner,
                "_prepare_sql_and_cmd",
                return_value=((executor, ["mysql"], sql, "utf-8"), None),
            ) as prepare,
            mock.patch.object(
                dml_runner, "_run_mysql_subprocess", return_value=(True, "", "", 0.1)
            ),
            mock.patch.object(dml_runner, "safe_print") as printer,
        ):
            result = dml_runner.execute_sql_file({}, sql, "a.sql", 30, True)
        self.assertTrue(result[0])
        # 第三个位置参数是 use_transaction，必须已被降级为 False
        self.assertFalse(prepare.call_args.args[2])
        self.assertIn("禁用事务包裹", printer.call_args.args[0])

    def test_ddl_message_names_ddl(self):
        executor = _FakeExecutor()
        sql = "DROP TABLE t;"
        with (
            mock.patch.object(
                dml_runner,
                "_prepare_sql_and_cmd",
                return_value=((executor, ["mysql"], sql, "utf-8"), None),
            ),
            mock.patch.object(
                dml_runner, "_run_mysql_subprocess", return_value=(True, "", "", 0.1)
            ),
            mock.patch.object(dml_runner, "safe_print") as printer,
        ):
            dml_runner.execute_sql_file({}, sql, "a.sql", 30, True)
        self.assertIn("检测到DDL 语句", printer.call_args.args[0])

    def test_unencodable_sql_returns_contract(self):
        executor = _FakeExecutor()
        prepared = (executor, ["mysql"], "SELECT '中文';", "ascii")
        result, _runner, _printer = self._run(
            "SELECT '中文';", prepared, (True, "", "", 0.1), use_transaction=False
        )
        self.assertFalse(result[0])
        self.assertEqual(result[1], 1)
        self.assertIn("无法用 ascii 编码", result[3])


class WriteAuditLogTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_dml_audit_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.path = os.path.join(self.work, "sql_dml.log")

    def _write(self, **overrides):
        params = {
            "log_path": self.path,
            "batch_id": "b1",
            "idx": 1,
            "total": 1,
            "file_name": "a.sql",
            "risk_level": "LOW",
            "ok": True,
            "stmt_count": 1,
            "affected_rows": 2,
            "elapsed": 0.1,
            "error": "",
            "skipped": False,
            "rolled_back": False,
            "sql_preview": "DELETE FROM t WHERE id=1;",
        }
        params.update(overrides)
        return dml_runner.write_audit_log(**params)

    def _read(self):
        with open(self.path, encoding="utf-8") as handle:
            return handle.read()

    def test_writes_header_record_and_permissions(self):
        self.assertTrue(self._write())
        text = self._read()
        self.assertIn("SQL DML 审计日志", text)
        self.assertIn("batch=b1 [1/1] a.sql | LOW | SUCCESS | stmts=1 rows=2", text)
        self.assertIn("sql: DELETE FROM t WHERE id=1;", text)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_header_not_duplicated_on_append(self):
        self.assertTrue(self._write())
        self.assertTrue(self._write(idx=2, total=2))
        text = self._read()
        self.assertEqual(text.count("SQL DML 审计日志"), 1)

    def test_existing_file_without_header_gets_header(self):
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("旧内容，没有当天表头\n")
        self.assertTrue(self._write())
        text = self._read()
        self.assertIn("SQL DML 审计日志", text)
        self.assertIn("旧内容", text)

    def test_failure_rolled_back_and_skipped_status(self):
        self.assertTrue(
            self._write(ok=False, error="line1\nline2", rolled_back=True, skipped=False)
        )
        text = self._read()
        self.assertIn("| FAILED |", text)
        self.assertIn("error: line1 line2", text)
        self.assertIn("事务已回滚，数据库状态 = 执行前", text)

        self.assertTrue(self._write(ok=False, error="dry-run", skipped=True))
        text = self._read()
        self.assertIn("| SKIPPED |", text)

    def test_write_failure_returns_false_and_warns(self):
        with (
            mock.patch("builtins.open", side_effect=OSError("disk full")),
            mock.patch.object(dml_runner, "safe_print") as printer,
        ):
            ok = self._write()
        self.assertFalse(ok)
        self.assertIn("审计日志写入失败", printer.call_args.args[0])

    def test_header_read_failure_still_writes(self):
        self.assertTrue(self._write())
        real_open = open
        calls = {"count": 0}

        def _flaky_open(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise OSError("read failed")
            return real_open(*args, **kwargs)

        with mock.patch("builtins.open", side_effect=_flaky_open):
            self.assertTrue(self._write(idx=2, total=2))
        text = self._read()
        self.assertIn("SQL DML 审计日志", text)


class EnsureAuditWritableTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_dml_precheck_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def test_writable_directory_passes(self):
        ok, err = dml_runner.ensure_audit_writable(os.path.join(self.work, "x.log"))
        self.assertTrue(ok, err)

    def test_directory_as_log_path_rejected(self):
        ok, err = dml_runner.ensure_audit_writable(self.work)
        self.assertFalse(ok)
        self.assertIn("不是可写普通文件", err)

    def test_existing_unreadable_file_rejected(self):
        path = os.path.join(self.work, "x.log")
        with open(path, "w", encoding="utf-8"):
            pass
        with (
            mock.patch.object(dml_runner.os.path, "isfile", return_value=True),
            mock.patch.object(dml_runner.os, "access", return_value=False),
        ):
            ok, err = dml_runner.ensure_audit_writable(path)
        self.assertFalse(ok)
        self.assertIn("不是可写普通文件", err)

    def test_unwritable_parent_rejected(self):
        path = os.path.join(self.work, "missing", "x.log")
        with (
            mock.patch.object(dml_runner.os.path, "exists", return_value=False),
            mock.patch.object(dml_runner.os, "access", return_value=False),
            mock.patch.object(dml_runner.os, "makedirs"),
        ):
            ok, err = dml_runner.ensure_audit_writable(path)
        self.assertFalse(ok)
        self.assertIn("审计目录不可写", err)

    def test_makedirs_failure_rejected(self):
        with mock.patch.object(dml_runner.os, "makedirs", side_effect=PermissionError("denied")):
            ok, err = dml_runner.ensure_audit_writable("/blocked/x.log")
        self.assertFalse(ok)
        self.assertIn("审计目录不可创建", err)

    def test_probe_failure_rejected(self):
        path = os.path.join(self.work, "x.log")
        with mock.patch("builtins.open", side_effect=OSError("readonly")):
            ok, err = dml_runner.ensure_audit_writable(path)
        self.assertFalse(ok)
        self.assertIn("审计日志试写失败", err)


if __name__ == "__main__":
    unittest.main()
