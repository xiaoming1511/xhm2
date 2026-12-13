#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""common.mysql_client 关键路径：命令拼装、查询、流式写文件与收尾。

子进程一律 mock（`_start_proc` / `_finalize_mysql_proc`），临时输出目录用
tempfile 并在用例结束清理，不依赖本机 mysql 客户端。
"""

import io
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from common import mysql_client as mc
from common.exceptions import ValidationError


class _Proc:
    """最小子进程替身：stdout 可读、wait/close/poll/kill 可观测。"""

    def __init__(self, data=b"", returncode=0, stdout=None):
        self.stdout = stdout if stdout is not None else io.BytesIO(data)
        self.stderr = io.BytesIO(b"")
        self.stdin = None
        self.returncode = returncode
        self.closed = False
        self.killed = False
        self.wait_calls = []

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        return self.returncode

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def kill(self):
        self.killed = True
        self.returncode = -9

    def close_stdout(self):
        self.closed = True


class _ChunkProc(_Proc):
    """按预设块返回 stdout 的替身（用于无换行/分块场景）。"""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.stdout = self
        self.stderr = io.BytesIO(b"")
        self.stdin = None
        self.returncode = 0
        self._index = 0

    def read(self, size=-1):
        if self._index >= len(self._chunks):
            return b""
        chunk = self._chunks[self._index]
        self._index += 1
        return chunk

    def close(self):
        return None


def _tmp_out(testcase, name="out.txt"):
    workdir = tempfile.mkdtemp(prefix="xhm_test_mysql_")
    testcase.addCleanup(shutil.rmtree, workdir, True)
    return os.path.join(workdir, name)


class SafePositionalTest(unittest.TestCase):
    def test_accepts_identifier(self):
        self.assertEqual(mc._safe_positional("db_1$", "库名"), "db_1$")

    def test_rejects_option_shape(self):
        with self.assertRaises(ValidationError):
            mc._safe_positional("--tab=/tmp", "库名")

    def test_rejects_newline_and_spaces(self):
        for bad in ("db\n", "db name", "db;drop"):
            with self.assertRaises(ValidationError, msg=repr(bad)):
                mc._safe_positional(bad, "库名")


class BuildMysqlCmdTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(mc, "get_mysql_cmd", return_value="mysql")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_full_layout(self):
        cmd = mc.build_mysql_cmd({"charset": "utf8mb4", "login_path": "lp", "database": "db"})
        self.assertEqual(
            cmd, ["mysql", "--login-path=lp", "--default-character-set=utf8mb4", "-N", "-B", "db"]
        )

    def test_sql_uses_e_before_database(self):
        cmd = mc.build_mysql_cmd({"charset": "utf8mb4", "database": "db"}, sql="SELECT 1")
        self.assertEqual(cmd[-3:], ["-e", "SELECT 1", "db"])

    def test_defaults_from_config(self):
        def fake_get(section, key, default=None):
            return {"default_login_path": "cfg_lp", "default_database": "cfg_db"}.get(key, default)

        with mock.patch.object(mc, "get_config", side_effect=fake_get):
            cmd = mc.build_mysql_cmd({"charset": "utf8mb4"})
        self.assertIn("--login-path=cfg_lp", cmd)
        self.assertEqual(cmd[-1], "cfg_db")

    def test_without_login_path_omits_option(self):
        with mock.patch.object(mc, "get_config", side_effect=lambda s, k, d=None: ""):
            cmd = mc.build_mysql_cmd({"charset": "utf8mb4"})
        self.assertFalse(any(token.startswith("--login-path") for token in cmd))


class BuildMysqlQueryCmdTest(unittest.TestCase):
    """一次性查询命令构造（queryAndUpdate 两个入口共用）。"""

    def test_login_path_layout_with_e(self):
        cmd = mc.build_mysql_query_cmd(login_path="lp", charset="utf8mb4", sql="SELECT 1")
        self.assertEqual(
            cmd,
            [
                "mysql",
                "--login-path=lp",
                "--default-character-set=utf8mb4",
                "-N",
                "-s",
                "-e",
                "SELECT 1",
            ],
        )

    def test_stdin_mode_omits_e(self):
        cmd = mc.build_mysql_query_cmd(login_path="lp")
        self.assertEqual(cmd, ["mysql", "--login-path=lp", "-N", "-s"])

    def test_explicit_credentials_layout(self):
        cmd = mc.build_mysql_query_cmd(
            user="u",
            host="h",
            port=3306,
            password="secret",
            charset="utf8mb4",
            sql="SELECT 1",
        )
        self.assertEqual(
            cmd,
            [
                "mysql",
                "--default-character-set=utf8mb4",
                "-u",
                "u",
                "-h",
                "h",
                "-P",
                "3306",
                "-N",
                "-s",
                "-e",
                "SELECT 1",
            ],
        )

    def test_explicit_credentials_ignore_login_path(self):
        cmd = mc.build_mysql_query_cmd(login_path="lp", password="secret", charset="utf8mb4")
        self.assertNotIn("--login-path=lp", cmd)

    def test_explicit_credentials_without_charset_omits_charset_option(self):
        # charset 为空时显式凭据模式不能拼出 --default-character-set=，
        # 但仍按 -u/-h/-P 顺序传账号信息。
        cmd = mc.build_mysql_query_cmd(
            user="u",
            host="h",
            port=3306,
            password="x",  # pragma: allowlist secret
        )
        self.assertEqual(cmd, ["mysql", "-u", "u", "-h", "h", "-P", "3306", "-N", "-s"])
        self.assertFalse(any(token.startswith("--default-character-set") for token in cmd))

    def test_none_login_path_omits_option(self):
        self.assertEqual(mc.build_mysql_query_cmd(), ["mysql", "-N", "-s"])

    def test_empty_charset_omitted(self):
        cmd = mc.build_mysql_query_cmd(login_path="lp", charset="")
        self.assertFalse(any(token.startswith("--default-character-set") for token in cmd))


class BuildMysqlEnvTest(unittest.TestCase):
    def test_password_goes_to_mysql_pwd(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            env = mc.build_mysql_env("secret")
        self.assertEqual(env["MYSQL_PWD"], "secret")

    def test_missing_password_removes_inherited_value(self):
        with mock.patch.dict(os.environ, {"MYSQL_PWD": "stale"}, clear=True):
            self.assertNotIn("MYSQL_PWD", mc.build_mysql_env(""))
            self.assertNotIn("MYSQL_PWD", mc.build_mysql_env(None))


class DumpOptionsTest(unittest.TestCase):
    ALLOWED = ["--single-transaction", "--no-tablespaces", "--routines"]

    def _validate(self, task):
        with mock.patch.object(mc, "get_config", return_value=self.ALLOWED):
            return mc._validate_dump_options(task)

    def test_whitelisted_options_kept(self):
        result = self._validate({"dump_options": "--single-transaction --routines"})
        self.assertEqual(result, ["--single-transaction", "--routines"])

    def test_non_option_ignored(self):
        with mock.patch.object(mc, "safe_print") as printer:
            result = self._validate({"dump_options": "rubbish --routines"})
        self.assertEqual(result, ["--routines"])
        self.assertIn("忽略非选项参数", printer.call_args.args[0])

    def test_denylisted_even_if_whitelisted(self):
        with (
            mock.patch.object(mc, "get_config", return_value=[*self.ALLOWED, "--result-file"]),
            mock.patch.object(mc, "safe_print") as printer,
        ):
            result = mc._validate_dump_options({"dump_options": "--result-file=/etc/passwd"})
        self.assertEqual(result, [])
        self.assertIn("被禁止", printer.call_args.args[0])

    def test_not_in_whitelist_ignored(self):
        with mock.patch.object(mc, "safe_print") as printer:
            result = self._validate({"dump_options": "--triggers"})
        self.assertEqual(result, [])
        self.assertIn("不在白名单", printer.call_args.args[0])

    def test_empty_values_return_empty(self):
        self.assertEqual(self._validate({}), ["--single-transaction", "--no-tablespaces"])
        self.assertEqual(self._validate({"dump_options": ""}), [])


class BuildDumpCmdTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(mc, "get_mysqldump_cmd", return_value="mysqldump")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_layout_with_database_and_tables(self):
        with mock.patch.object(mc, "get_config", return_value=["--single-transaction"]):
            cmd = mc.build_mysqldump_cmd(
                {
                    "charset": "utf8mb4",
                    "login_path": "lp",
                    "database": "db",
                    "tables": ["t1", "t2"],
                    "dump_options": "--single-transaction",
                }
            )
        self.assertEqual(cmd[0], "mysqldump")
        self.assertIn("--login-path=lp", cmd)
        self.assertEqual(cmd[-3:], ["db", "t1", "t2"])

    def test_no_tables_dumps_database_only(self):
        with mock.patch.object(mc, "get_config", return_value=[]):
            cmd = mc.build_mysqldump_cmd(
                {"charset": "utf8mb4", "database": "db", "dump_options": ""}
            )
        self.assertEqual(cmd[-1], "db")

    def test_tables_without_database_appends_tables_only(self):
        # 未指定库名（配置也为空）时，位置参数只保留表名，不能拼出空库名。
        def fake_get(section, key, default=None):
            return {"default_database": "", "default_login_path": ""}.get(key, default)

        with mock.patch.object(mc, "get_config", side_effect=fake_get):
            cmd = mc.build_mysqldump_cmd(
                {"charset": "utf8mb4", "database": "", "tables": ["t1", "t2"], "dump_options": ""}
            )
        self.assertEqual(cmd, ["mysqldump", "--default-character-set=utf8mb4", "t1", "t2"])


class CommandDiscoveryTest(unittest.TestCase):
    def setUp(self):
        mc._mysql_cmd_cache = None
        mc._mysqldump_cmd_cache = None
        self.addCleanup(self._reset)

    def _reset(self):
        mc._mysql_cmd_cache = None
        mc._mysqldump_cmd_cache = None

    def test_absolute_existing_path_wins(self):
        with (
            mock.patch.object(mc, "get_config", return_value=["/opt/mysql", "mysql"]),
            mock.patch.object(mc.os.path, "exists", return_value=True),
            mock.patch.object(mc, "safe_print"),
        ):
            self.assertEqual(mc.get_mysql_cmd(), "/opt/mysql")

    def test_path_lookup_uses_which(self):
        with (
            mock.patch.object(mc, "get_config", return_value=["mysql"]),
            mock.patch.object(mc.shutil, "which", return_value="/usr/bin/mysql"),
            mock.patch.object(mc, "safe_print"),
        ):
            self.assertEqual(mc.get_mysql_cmd(), "/usr/bin/mysql")

    def test_fallback_to_bare_name(self):
        with (
            mock.patch.object(mc, "get_config", return_value=["/nope/mysql", "mysql"]),
            mock.patch.object(mc.os.path, "exists", return_value=False),
            mock.patch.object(mc.shutil, "which", return_value=None),
            mock.patch.object(mc, "safe_print"),
        ):
            self.assertEqual(mc.get_mysql_cmd(), "mysql")

    def test_dump_command_cached(self):
        with mock.patch.object(mc, "_mysqldump_cmd_cache", "/cached"):
            self.assertEqual(mc.get_mysqldump_cmd(), "/cached")


class DbSemaphoreTest(unittest.TestCase):
    def setUp(self):
        mc._db_semaphore = None
        self.addCleanup(self._reset)

    def _reset(self):
        mc._db_semaphore = None

    def test_configured_limit_is_capped(self):
        with mock.patch.object(mc, "get_config", return_value=2):
            sem = mc.get_db_semaphore(5)
        self.assertTrue(sem.acquire(blocking=False))
        self.assertTrue(sem.acquire(blocking=False))
        self.assertFalse(sem.acquire(blocking=False))

    def test_non_positive_config_uses_workers(self):
        with mock.patch.object(mc, "get_config", return_value=0):
            sem = mc.get_db_semaphore(3)
        self.assertTrue(sem.acquire(blocking=False))
        self.assertTrue(sem.acquire(blocking=False))
        self.assertTrue(sem.acquire(blocking=False))
        self.assertFalse(sem.acquire(blocking=False))

    def test_singleton(self):
        with mock.patch.object(mc, "get_config", return_value=None):
            self.assertIs(mc.get_db_semaphore(2), mc.get_db_semaphore(2))

    def test_double_checked_lock_reuses_semaphore_set_by_other_thread(self):
        # 外层判空后等锁期间，另一线程已创建信号量：内层二次检查必须复用它，
        # 不能再读配置或覆盖。
        sentinel = threading.Semaphore(1)

        class _LockFillsSemaphore:
            def __enter__(self):
                mc._db_semaphore = sentinel
                return self

            def __exit__(self, *_exc):
                return False

        with (
            mock.patch.object(mc, "_db_semaphore_lock", _LockFillsSemaphore()),
            mock.patch.object(mc, "get_config") as getter,
        ):
            self.assertIs(mc.get_db_semaphore(5), sentinel)
        getter.assert_not_called()


class SecureTmpTest(unittest.TestCase):
    def test_creates_file_in_output_dir(self):
        out = _tmp_out(self, "final.txt")
        fd, tmp_path = mc.create_secure_tmp(out)
        try:
            self.assertTrue(os.path.isfile(tmp_path))
            self.assertEqual(os.path.dirname(tmp_path), os.path.dirname(out))
            self.assertIn("final.txt.tmp_", os.path.basename(tmp_path))
        finally:
            os.close(fd)
            os.remove(tmp_path)


class DetectCodecTest(unittest.TestCase):
    def test_utf8(self):
        self.assertEqual(mc._detect_stream_codec("中文".encode("utf-8")), "utf-8")

    def test_gbk(self):
        self.assertEqual(mc._detect_stream_codec("中文".encode("gbk")), "gbk")


class StreamOutputTest(unittest.TestCase):
    def _stream(self, proc, separator="|", tmp_name="out.txt"):
        out = _tmp_out(self, tmp_name)
        with open(out, "wb") as handle:
            rows = mc._stream_output_to_file(proc, handle, separator, "T")
        with open(out, "rb") as handle:
            return rows, handle.read()

    def test_tab_replaced_with_separator(self):
        rows, data = self._stream(_Proc(b"a\tb\nc\td\n"))
        self.assertEqual(rows, 2)
        self.assertEqual(data, b"a|b\nc|d\n")

    def test_trailing_line_without_newline(self):
        rows, data = self._stream(_Proc(b"a\tb"))
        self.assertEqual(rows, 1)
        self.assertEqual(data, b"a|b")

    def test_overflow_long_line_flushed_then_finished(self):
        proc = _ChunkProc([b"abcdefgh", b"\tZ\n"])
        with mock.patch.object(mc, "_MAX_PENDING_BYTES", 5):
            rows, data = self._stream(proc)
        self.assertEqual(rows, 1)
        self.assertEqual(data, b"abcdefgh|Z\n")

    def test_second_overflow_flush_reuses_decoder(self):
        # 连续三块都无换行且超过阈值：第 2 次溢出必须复用第 1 次建立的增量
        # 解码器，才能把跨块的半个 UTF-8 字符拼完整（完整字符分两块压着）。
        proc = _ChunkProc([b"\xe4", b"\xbd\xa0", b"X\n"])
        with (
            mock.patch.object(mc, "_MAX_PENDING_BYTES", 1),
            mock.patch.object(mc.time, "time", return_value=0.0),
        ):
            rows, data = self._stream(proc)
        self.assertEqual(rows, 1)
        self.assertEqual(data, "你X\n".encode("utf-8"))

    def test_overflow_flush_of_incomplete_multibyte_writes_nothing(self):
        # 溢出块只剩半个多字节字符：解码器暂存、本次解码为空串，不能在写
        # 空串时也调用 write；下一块补齐后整行一次性写出、只算 1 行。
        class _HalfCharDecoder:
            def __init__(self, errors=None):
                self.errors = errors

            def decode(self, data, final=False):
                return "你" if final else ""

            def getstate(self):
                return (b"", 0)

        class _CountingSink(io.BytesIO):
            def __init__(self):
                super().__init__()
                self.writes = []

            def write(self, data):
                self.writes.append(bytes(data))
                return super().write(data)

        sink = _CountingSink()
        with (
            mock.patch.object(mc, "_MAX_PENDING_BYTES", 1),
            mock.patch.object(mc.time, "time", return_value=0.0),
            mock.patch.object(mc.codecs, "getincrementaldecoder", return_value=_HalfCharDecoder),
        ):
            rows = mc._stream_output_to_file(_ChunkProc([b"\xe4", b"\xbd\xa0\n"]), sink, "|", "T")
        self.assertEqual(rows, 1)
        # 溢出阶段 text 为空，不应产生任何写调用；只有补齐后的整行写一次。
        self.assertEqual(sink.writes, ["你\n".encode("utf-8")])
        self.assertEqual(sink.getvalue(), "你\n".encode("utf-8"))

    def test_progress_reported(self):
        proc = _Proc(b"a\n")
        out = _tmp_out(self)
        with (
            open(out, "wb") as handle,
            mock.patch.object(mc.time, "time", side_effect=[0, 100]),
            mock.patch.object(mc, "safe_print") as printer,
        ):
            rows = mc._stream_output_to_file(proc, handle, "|", "T")
        self.assertEqual(rows, 1)
        self.assertIn("进行中", printer.call_args.args[0])

    def test_raw_stream_counts_newlines(self):
        out = _tmp_out(self)
        with open(out, "wb") as handle:
            rows = mc._stream_raw_to_file(_Proc(b"a\nb\n"), handle, "T")
        with open(out, "rb") as handle:
            self.assertEqual(handle.read(), b"a\nb\n")
        self.assertEqual(rows, 2)

    def test_missing_stdout_raises_for_output_stream(self):
        """stdout 缺失是不变量破坏：显式 RuntimeError，不能依赖 assert（-O 会剥离）。"""
        out = _tmp_out(self)
        with open(out, "wb") as handle:
            with self.assertRaisesRegex(RuntimeError, "_stream_output_to_file"):
                mc._stream_output_to_file(mock.Mock(stdout=None), handle, "|", "T")

    def test_missing_stdout_raises_for_raw_stream(self):
        out = _tmp_out(self)
        with open(out, "wb") as handle:
            with self.assertRaisesRegex(RuntimeError, "_stream_raw_to_file"):
                mc._stream_raw_to_file(mock.Mock(stdout=None), handle, "T")


class FinalizeTest(unittest.TestCase):
    def test_returns_code_and_stderr(self):
        proc = _Proc(b"", returncode=0)
        proc.close = lambda: setattr(proc, "closed", True)
        timer = mock.Mock()
        thread = mock.Mock()
        code, stderr = mc._finalize_mysql_proc(proc, timer, thread, {"data": b"err\n"})
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "err")
        timer.cancel.assert_called_once()
        thread.join.assert_called_once()

    def test_wait_timeout_kills_process(self):
        class _Slow(_Proc):
            def wait(self, timeout=None):
                self.wait_calls.append(timeout)
                if len(self.wait_calls) == 1:
                    raise mc.subprocess.TimeoutExpired("mysql", timeout)
                return -9

        proc = _Slow(b"", returncode=-9)
        proc.close = lambda: None
        code, _ = mc._finalize_mysql_proc(proc, None, mock.Mock(), {})
        self.assertEqual(code, -9)
        self.assertTrue(proc.killed)

    def test_missing_stdout_skips_close_but_still_joins_and_waits(self):
        # stdout 为空（启动即失败/已被接管）时不能去 close(None)，
        # 但 stderr 线程仍要 join、子进程仍要带兜底超时 wait。
        proc = mock.Mock()
        proc.stdout = None
        proc.returncode = 0
        proc.wait.return_value = 0
        thread = mock.Mock()

        code, stderr = mc._finalize_mysql_proc(proc, None, thread, {})

        self.assertEqual((code, stderr), (0, ""))
        thread.join.assert_called_once_with(timeout=10)
        proc.wait.assert_called_once_with(timeout=mc._FINALIZE_WAIT_SECONDS)


class RunMysqlQueryTest(unittest.TestCase):
    def _run(self, final_code=0, final_err="", start=None):
        proc = _Proc(b"row1\nrow2\n", returncode=final_code)
        start = start or (lambda *a, **k: (proc, None, mock.Mock(), {}))
        seen = {}
        real_start = start

        def capture_start(cmd, timeout, stdin_data=None, extra_env=None):
            seen["stdin"] = stdin_data
            seen["cmd"] = cmd
            return real_start()

        with (
            mock.patch.object(mc, "_start_proc", side_effect=capture_start),
            mock.patch.object(mc, "_finalize_mysql_proc", return_value=(final_code, final_err)),
        ):
            result = mc.run_mysql_query({"charset": "utf8mb4"}, "SELECT 1", timeout=3)
        return result, seen

    def test_success_strips_stdout(self):
        (ok, out, err), seen = self._run()
        self.assertTrue(ok)
        self.assertEqual(out, "row1\nrow2")
        self.assertEqual(err, "")
        self.assertEqual(seen["stdin"], b"SELECT 1\n")

    def test_nonzero_uses_stderr(self):
        (ok, _out, err), _ = self._run(final_code=1, final_err="syntax error")
        self.assertFalse(ok)
        self.assertEqual(err, "syntax error")

    def test_nonzero_without_stderr_has_fallback(self):
        (ok, _, err), _ = self._run(final_code=2)
        self.assertFalse(ok)
        self.assertIn("退出码 2", err)

    def test_start_exception_returns_false(self):
        with mock.patch.object(mc, "_start_proc", side_effect=OSError("no mysql")):
            ok, out, err = mc.run_mysql_query({"charset": "utf8mb4"}, "SELECT 1")
        self.assertFalse(ok)
        self.assertEqual(out, "")
        self.assertIn("no mysql", err)

    def test_missing_stdout_raises_runtime_error(self):
        """stdout 缺失是不变量破坏：显式 RuntimeError，不能依赖 assert（-O 会剥离）。"""
        proc = mock.Mock(stdout=None)
        with mock.patch.object(mc, "_start_proc", return_value=(proc, None, mock.Mock(), {})):
            with self.assertRaisesRegex(RuntimeError, "run_mysql_query"):
                mc.run_mysql_query({"charset": "utf8mb4"}, "SELECT 1")


class RunStreamingTest(unittest.TestCase):
    def _install(self, data=b"a\tb\n", final=(0, ""), chunks=None):
        proc = _ChunkProc(chunks) if chunks is not None else _Proc(data)
        patcher = mock.patch.object(mc, "_start_proc", return_value=(proc, None, mock.Mock(), {}))
        final_patcher = mock.patch.object(mc, "_finalize_mysql_proc", return_value=final)
        patcher.start()
        final_patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(final_patcher.stop)
        return proc

    def test_success_writes_output(self):
        self._install()
        out = _tmp_out(self)
        ok, rows, err = mc.run_mysql_streaming(
            {"charset": "utf8mb4"}, "SELECT 1", out, "|", 10, "T"
        )
        self.assertTrue(ok, err)
        self.assertEqual(rows, 1)
        with open(out, "rb") as handle:
            self.assertEqual(handle.read(), b"a|b\n")

    def test_failure_keeps_existing_output(self):
        self._install(data=b"", final=(1, "boom"))
        out = _tmp_out(self)
        with open(out, "w", encoding="utf-8") as handle:
            handle.write("ORIGINAL\n")
        ok, _, err = mc.run_mysql_streaming({"charset": "utf8mb4"}, "SELECT 1", out, "|", 10, "T")
        self.assertFalse(ok)
        self.assertEqual(err, "boom")
        with open(out, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "ORIGINAL\n")

    def test_exception_cleans_up(self):
        class _Boom(_ChunkProc):
            def read(self, size=-1):
                raise OSError("read failed")

        proc = _Boom([])
        with (
            mock.patch.object(mc, "_start_proc", return_value=(proc, None, mock.Mock(), {})),
            mock.patch.object(mc, "_finalize_mysql_proc", return_value=(0, "")),
            mock.patch.object(mc, "_cleanup_on_exception") as cleanup,
        ):
            out = _tmp_out(self)
            ok, rows, err = mc.run_mysql_streaming(
                {"charset": "utf8mb4"}, "SELECT 1", out, "|", 10, "T"
            )
        self.assertFalse(ok)
        self.assertEqual(rows, 0)
        self.assertIn("read failed", err)
        cleanup.assert_called_once()


class RunMysqldumpTest(unittest.TestCase):
    def _install(self, data=b"-- dump\n", final=(0, "")):
        proc = _Proc(data)
        patcher = (
            mock.patch.object(mc, "build_mysqldump_cmd", return_value=["mysqldump"]),
            mock.patch.object(mc, "_start_proc", return_value=(proc, None, mock.Mock(), {})),
            mock.patch.object(mc, "_finalize_mysql_proc", return_value=final),
        )
        for item in patcher:
            item.start()
            self.addCleanup(item.stop)

    def test_success_writes_raw_output(self):
        self._install()
        out = _tmp_out(self, "dump.sql")
        ok, rows, err = mc.run_mysqldump({"charset": "utf8mb4"}, out, 10, "T")
        self.assertTrue(ok, err)
        self.assertEqual(rows, 1)
        with open(out, "rb") as handle:
            self.assertEqual(handle.read(), b"-- dump\n")

    def test_failure_reports_stderr(self):
        self._install(data=b"", final=(2, "disk full"))
        out = _tmp_out(self, "dump.sql")
        ok, _, err = mc.run_mysqldump({"charset": "utf8mb4"}, out, 10, "T")
        self.assertFalse(ok)
        self.assertEqual(err, "disk full")


if __name__ == "__main__":
    unittest.main()
