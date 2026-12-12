# -*- coding: utf-8 -*-
"""common.mysql_client 进程生命周期关键路径。

覆盖真实子进程启动（stdin 写入 / stderr 读取线程 / extra_env / 收尾）、
超时终止升级路径、流式输出边界（超长行溢出、解码器收尾、进度日志），
以及各入口的异常清理。真实子进程只用 ``sys.executable -c`` 短命进程，
不连 MySQL、不 sleep；其余外部边界全部 mock。
"""

import io
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from common import mysql_client as mc


def _tmp_out(testcase, name="out.txt"):
    workdir = tempfile.mkdtemp(prefix="xhm_test_mysql_proc_")
    testcase.addCleanup(shutil.rmtree, workdir, True)
    return os.path.join(workdir, name)


class _StdinBoom:
    def write(self, _data):
        raise OSError("broken pipe")

    def close(self):
        raise AssertionError("close 不应在 write 失败后调用")


class _FakePopen:
    """_start_proc 的 Popen 替身：stdin 写入失败，stderr/stdout 为空。"""

    def __init__(self):
        self.stdout = io.BytesIO(b"")
        self.stderr = io.BytesIO(b"")
        self.stdin = _StdinBoom()

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0


class _LiveProc:
    """仍存活的子进程替身，terminate/wait/kill 可观测。"""

    def __init__(self):
        self.terminated = False
        self.killed = False
        self.wait_calls = []

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        return 0

    def kill(self):
        self.killed = True


class _ChunkProc:
    """按预设块返回 stdout 的替身。"""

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


class TimeoutHandlerTest(unittest.TestCase):
    """超时回调只操作 proc，不依赖真实计时器。"""

    def test_disabled_without_positive_timeout(self):
        proc = mock.Mock()
        self.assertIsNone(mc._make_timeout_handler(proc, 0))
        self.assertIsNone(mc._make_timeout_handler(proc, -1))

    def test_terminate_then_kill_on_wait_timeout(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("mysql", 5), -9]
        timer = mc._make_timeout_handler(proc, 10)
        self.assertIsInstance(timer, threading.Timer)
        timer.function()
        proc.terminate.assert_called_once_with()
        proc.kill.assert_called_once_with()

    def test_terminate_stops_when_wait_succeeds(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        proc.wait.return_value = 0
        mc._make_timeout_handler(proc, 10).function()
        proc.terminate.assert_called_once_with()
        proc.kill.assert_not_called()

    def test_already_exited_is_untouched(self):
        proc = mock.Mock()
        proc.poll.return_value = 0
        mc._make_timeout_handler(proc, 10).function()
        proc.terminate.assert_not_called()


@unittest.skipIf(os.name == "nt", "受限 env（无 SystemRoot）下无法启动 Python 子进程")
class StartProcRealTest(unittest.TestCase):
    """用真实短命进程覆盖 stdin/extra_env/stderr 线程与收尾。"""

    def test_stdin_written_stderr_captured_and_extra_env_merged(self):
        code = (
            "import os, sys; "
            "data = sys.stdin.buffer.read(); "
            "sys.stderr.buffer.write(b'ERR:' + data + b'|' + "
            "os.environ.get('XHM_TEST_EXTRA', '').encode()); "
            "sys.stdout.buffer.write(b'hello\\n')"
        )
        proc, timer, thread, buffer = mc._start_proc(
            [sys.executable, "-c", code],
            0,
            stdin_data=b"abc\n",
            extra_env={"XHM_TEST_EXTRA": "yes"},
        )
        try:
            self.assertIsNone(timer)
            self.assertEqual(proc.stdout.read(), b"hello\n")
            returncode, stderr_text = mc._finalize_mysql_proc(proc, timer, thread, buffer)
        finally:
            mc.unregister_proc(proc)
        self.assertEqual(returncode, 0)
        # stdin 已写入并关闭（子进程 read() 能读到 EOF），extra_env 已合并
        self.assertEqual(stderr_text, "ERR:abc\n|yes")

    def test_timer_started_and_no_stdin(self):
        proc, timer, thread, buffer = mc._start_proc(
            [sys.executable, "-c", "import sys; sys.stderr.write('warn')"], 30
        )
        try:
            self.assertIsNotNone(timer)
            self.assertTrue(timer.is_alive())
            self.assertIsNone(proc.stdin)
            returncode, stderr_text = mc._finalize_mysql_proc(proc, timer, thread, buffer)
        finally:
            mc.unregister_proc(proc)
        self.assertEqual(returncode, 0)
        self.assertEqual(stderr_text, "warn")
        self.assertFalse(timer.is_alive())

    def test_stdin_write_error_is_swallowed(self):
        fake = _FakePopen()
        with mock.patch.object(mc.subprocess, "Popen", return_value=fake):
            proc, _timer, _thread, _buffer = mc._start_proc(["mysql"], 0, stdin_data=b"SELECT 1\n")
        try:
            self.assertIs(proc, fake)
        finally:
            mc.unregister_proc(proc)


class StreamEdgeTest(unittest.TestCase):
    def _stream(self, proc, separator="|", tmp_name="out.txt"):
        out = _tmp_out(self, tmp_name)
        with open(out, "wb") as handle:
            rows = mc._stream_output_to_file(proc, handle, separator, "T")
        with open(out, "rb") as handle:
            return rows, handle.read()

    def test_no_newline_chunk_reports_progress(self):
        proc = _ChunkProc([b"tail"])
        with (
            mock.patch.object(mc.time, "time", side_effect=[0.0, 100.0]),
            mock.patch.object(mc, "safe_print") as printer,
        ):
            rows, data = self._stream(proc)
        self.assertEqual(rows, 1)
        self.assertEqual(data, b"tail")
        self.assertIn("进行中", printer.call_args.args[0])

    def test_overflow_decoder_final_flush_at_eof(self):
        # 第一块无换行且超阈值 → _flush_overflow；第二块无换行到 EOF →
        # 必须用同一个解码器 final=True 收尾，返回的行数包含该行。
        proc = _ChunkProc([b"AAAAAA", b"BB"])
        with (
            mock.patch.object(mc, "_MAX_PENDING_BYTES", 4),
            mock.patch.object(mc.time, "time", return_value=0.0),
        ):
            rows, data = self._stream(proc)
        self.assertEqual(rows, 1)
        self.assertEqual(data, b"AAAAAABB")

    def test_overflow_decoder_state_error_falls_back(self):
        class _StateBoomDecoder:
            def __init__(self, errors=None):
                self.errors = errors

            def decode(self, data, final=False):
                return data.decode("utf-8", "replace")

            def getstate(self):
                raise ValueError("no state")

        proc = _ChunkProc([b"AAAAA", b"B\tC\n"])
        with (
            mock.patch.object(mc, "_MAX_PENDING_BYTES", 4),
            mock.patch.object(mc.time, "time", return_value=0.0),
            mock.patch.object(mc.codecs, "getincrementaldecoder", return_value=_StateBoomDecoder),
        ):
            rows, data = self._stream(proc)
        self.assertEqual(rows, 1)
        self.assertEqual(data, b"AAAAAB|C\n")

    def test_raw_stream_reports_progress(self):
        out = _tmp_out(self)
        proc = _ChunkProc([b"a\n"])
        with (
            open(out, "wb") as handle,
            mock.patch.object(mc.time, "time", side_effect=[0.0, 100.0]),
            mock.patch.object(mc, "safe_print") as printer,
        ):
            rows = mc._stream_raw_to_file(proc, handle, "T")
        self.assertEqual(rows, 1)
        self.assertIn("进行中", printer.call_args.args[0])


class DetectCodecFallbackTest(unittest.TestCase):
    def test_all_decoders_failing_falls_back_to_latin1(self):
        error = UnicodeDecodeError("utf-8", b"x", 0, 1, "bad")
        with mock.patch.object(mc.codecs, "getincrementaldecoder", side_effect=error):
            self.assertEqual(mc._detect_stream_codec(b"\xff"), "latin-1")


class CleanupTest(unittest.TestCase):
    def test_remove_tmp_file_removes_existing(self):
        path = _tmp_out(self)
        with open(path, "wb") as handle:
            handle.write(b"x")
        mc._remove_tmp_file(path)
        self.assertFalse(os.path.exists(path))

    def test_remove_tmp_file_ignores_oserror(self):
        with mock.patch.object(mc.os, "remove", side_effect=OSError("denied")):
            mc._remove_tmp_file("/tmp/whatever")
        mc._remove_tmp_file("")

    def test_cleanup_terminates_live_proc_and_removes_tmp(self):
        path = _tmp_out(self)
        with open(path, "wb") as handle:
            handle.write(b"x")
        proc = _LiveProc()
        mc._cleanup_on_exception(proc, path)
        self.assertTrue(proc.terminated)
        self.assertEqual(proc.wait_calls, [5])
        self.assertFalse(proc.killed)
        self.assertFalse(os.path.exists(path))

    def test_cleanup_ignores_tmp_remove_error(self):
        proc = _LiveProc()
        with (
            mock.patch.object(mc.os.path, "exists", return_value=True),
            mock.patch.object(mc.os, "remove", side_effect=OSError("denied")),
        ):
            mc._cleanup_on_exception(proc, "/tmp/whatever")
        self.assertTrue(proc.terminated)


class DumpDiscoveryTest(unittest.TestCase):
    def setUp(self):
        mc._mysqldump_cmd_cache = None
        self.addCleanup(self._reset)

    def _reset(self):
        mc._mysqldump_cmd_cache = None

    def test_absolute_existing_path_wins(self):
        with (
            mock.patch.object(mc, "get_config", return_value=["/opt/dump", "mysqldump"]),
            mock.patch.object(mc.os.path, "exists", return_value=True),
            mock.patch.object(mc, "safe_print"),
        ):
            self.assertEqual(mc.get_mysqldump_cmd(), "/opt/dump")

    def test_bare_name_resolved_via_which(self):
        with (
            mock.patch.object(mc, "get_config", return_value=["mysqldump"]),
            mock.patch.object(mc.shutil, "which", return_value="/usr/bin/mysqldump"),
            mock.patch.object(mc, "safe_print"),
        ):
            self.assertEqual(mc.get_mysqldump_cmd(), "/usr/bin/mysqldump")


class RunStreamingMultiTest(unittest.TestCase):
    def _run(self, statements, final_results, start_error=None):
        proc = _ChunkProc([])
        patches = [
            mock.patch.object(mc, "_start_proc", return_value=(proc, None, mock.Mock(), {})),
            mock.patch.object(
                mc,
                "_finalize_mysql_proc",
                side_effect=list(final_results) if final_results else None,
            ),
        ]
        if start_error is not None:
            patches = [mock.patch.object(mc, "_start_proc", side_effect=start_error)]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        out = _tmp_out(self)
        return mc.run_mysql_streaming_multi(
            {"charset": "utf8mb4"}, statements, out, "|", 10, "T"
        ), out

    def test_single_statement_failure_uses_plain_message(self):
        (ok, rows, err), _out = self._run(["SELECT 1"], [(1, "boom")])
        self.assertFalse(ok)
        self.assertEqual(rows, 0)
        self.assertEqual(err, "boom")

    def test_multi_statement_failure_names_sequence(self):
        (ok, _rows, err), _out = self._run(["SELECT 1", "SELECT 2"], [(0, ""), (1, "boom")])
        self.assertFalse(ok)
        self.assertIn("语句#2/2 失败: boom", err)

    def test_exception_cleans_up_and_returns_false(self):
        out = _tmp_out(self)
        with mock.patch.object(mc, "create_secure_tmp", side_effect=OSError("tmpboom")):
            ok, rows, err = mc.run_mysql_streaming_multi(
                {"charset": "utf8mb4"}, ["SELECT 1"], out, "|", 10, "T"
            )
        self.assertFalse(ok)
        self.assertEqual(rows, 0)
        self.assertIn("tmpboom", err)
        self.assertFalse(os.path.exists(out))


class RunMysqldumpExceptionTest(unittest.TestCase):
    def test_start_error_returns_false_and_cleans_up(self):
        out = _tmp_out(self, "dump.sql")
        with mock.patch.object(mc, "build_mysqldump_cmd", side_effect=OSError("dumpboom")):
            ok, rows, err = mc.run_mysqldump({"charset": "utf8mb4"}, out, 10, "T")
        self.assertFalse(ok)
        self.assertEqual(rows, 0)
        self.assertIn("dumpboom", err)
        self.assertFalse(os.path.exists(out))


class RunMysqlQueryExceptionTest(unittest.TestCase):
    def test_read_error_cleans_up_started_proc(self):
        proc = mock.Mock()
        proc.stdout.read.side_effect = OSError("read boom")
        with (
            mock.patch.object(mc, "build_mysql_cmd", return_value=["mysql"]),
            mock.patch.object(mc, "_start_proc", return_value=(proc, None, mock.Mock(), {})),
            mock.patch.object(mc, "_cleanup_on_exception") as cleanup,
        ):
            ok, out, err = mc.run_mysql_query({"charset": "utf8mb4"}, "SELECT 1", timeout=3)
        self.assertFalse(ok)
        self.assertEqual(out, "")
        self.assertIn("read boom", err)
        cleanup.assert_called_once_with(proc, "")


if __name__ == "__main__":
    unittest.main()
