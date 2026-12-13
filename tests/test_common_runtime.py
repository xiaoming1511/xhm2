# -*- coding: utf-8 -*-
"""通用运行时工具与进程锁的关键路径测试。

``common.utils``：安全入口、命令执行/超时/流式输出、原子写、日志句柄复用、
子进程清理与信号处理。``common.file_lock``：锁目录/属主校验、残留锁接管、
PID 复用判定、异常回滚与释放归属校验。
"""

import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import file_lock, utils
from common.exceptions import XhmError


class SafeMainTest(unittest.TestCase):
    def _call(self, func):
        out = io.StringIO()
        with redirect_stdout(out):
            with self.assertRaises(SystemExit) as ctx:
                utils.safe_main(func)()
        return ctx.exception.code, out.getvalue()

    def test_success_runs(self):
        called = []
        utils.safe_main(lambda: called.append(1))()
        self.assertEqual(called, [1])

    def test_interrupt_exit_130(self):
        code, out = self._call(lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
        self.assertEqual(code, 130)
        self.assertIn("用户中断", out)

    def test_business_error_exit_2(self):
        code, out = self._call(lambda: (_ for _ in ()).throw(XhmError("bad")))
        self.assertEqual(code, 2)
        self.assertIn("业务错误: bad", out)

    def test_unknown_error_exit_1(self):
        code, out = self._call(lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        self.assertEqual(code, 1)
        self.assertIn("未知异常: boom", out)


class FileWriteTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_utils_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def test_ensure_dir(self):
        target = os.path.join(self.work, "a", "b")
        utils.ensure_dir(target)
        self.assertTrue(os.path.isdir(target))
        utils.ensure_dir("")

    def test_write_text_default_and_append(self):
        path = os.path.join(self.work, "x", "out.txt")
        utils.write_text(path, "a\n")
        utils.write_text(path, "b\n", append=True, encoding="utf-8")
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "a\nb\n")

    def test_atomic_write_lines_new_and_existing_mode(self):
        path = os.path.join(self.work, "out.txt")
        utils.atomic_write_lines(path, ["a\n", "b\n"], encoding="utf-8")
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "a\nb\n")
        if os.name != "nt":
            os.chmod(path, 0o640)
            utils.atomic_write_lines(path, ["c\n"], encoding="utf-8")
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o640)
        leftovers = [n for n in os.listdir(self.work) if n.startswith(".tmp_atomic_")]
        self.assertEqual(leftovers, [])

    def test_format_timestamp(self):
        import datetime

        dt = datetime.datetime(2026, 12, 3, 4, 5)
        self.assertEqual(utils.format_timestamp("%Y%m%d%H%M", dt), "202612030405")
        self.assertEqual(len(utils.format_timestamp()), 12)


class CommandExecutionTest(unittest.TestCase):
    def test_rejects_sequence_with_shell(self):
        with self.assertRaises(ValueError):
            utils.run_command(["echo", "x"], shell=True)

    def test_run_command_string_and_failure(self):
        ok, out, _err = utils.run_command("printf hi", shell=True)
        self.assertTrue(ok)
        self.assertEqual(out, "hi")
        ok, out, err = utils.run_command(["/nonexistent/xhm-bin"])
        self.assertFalse(ok)
        self.assertEqual(out, "")
        self.assertTrue(err)

    def test_run_command_rc_timeout_and_launch_error(self):
        timeout = subprocess.TimeoutExpired("x", 1, output=b"partial", stderr=b"slow")
        with mock.patch.object(utils.subprocess, "run", side_effect=timeout):
            rc, out, err = utils.run_command_rc(["x"], timeout=1)
        self.assertEqual((rc, out, err), (124, "partial", "slow"))
        with mock.patch.object(utils.subprocess, "run", side_effect=OSError("nope")):
            rc, out, err = utils.run_command_rc(["x"])
        self.assertEqual(rc, -1)
        self.assertEqual((out, err), ("", "nope"))

    def test_run_foreground_command(self):
        self.assertEqual(utils.run_foreground_command([sys.executable, "-c", "print('x')"]), 0)
        with self.assertRaises(RuntimeError):
            utils.run_foreground_command([sys.executable, "-c", "raise SystemExit(3)"], check=True)

    def test_emit_transcoded_without_buffer(self):
        old = sys.stdout
        fake = io.StringIO()
        sys.stdout = fake
        try:
            utils._emit_transcoded("中文\n".encode("utf-8"), "utf-8")
        finally:
            sys.stdout = old
        self.assertEqual(fake.getvalue(), "中文\n")

    def test_run_command_streaming_success_and_start_failure(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = utils.run_command_streaming([sys.executable, "-c", "print('hi')"])
        self.assertEqual(rc, 0)
        self.assertIn("hi", out.getvalue())

        err = io.StringIO()
        with redirect_stderr(err):
            rc = utils.run_command_streaming(["/nonexistent/xhm-bin"])
        self.assertEqual(rc, 127)
        self.assertIn("命令启动失败", err.getvalue())

    def test_run_command_streaming_missing_stdout_raises(self):
        """stdout 缺失是不变量破坏：显式 RuntimeError，不能依赖 assert（-O 会剥离）。"""
        with mock.patch.object(utils.subprocess, "Popen", return_value=mock.Mock(stdout=None)):
            with self.assertRaisesRegex(RuntimeError, "run_command_streaming"):
                utils.run_command_streaming(["fake-cmd"])

    def test_run_command_streaming_timeout(self):
        err = io.StringIO()
        with redirect_stderr(err):
            rc = utils.run_command_streaming(
                [sys.executable, "-c", "import time; time.sleep(2)"], timeout=0.2
            )
        self.assertEqual(rc, 124)
        self.assertIn("命令超时", err.getvalue())

    def test_run_command_streaming_keyboard_interrupt(self):
        class _Proc:
            def __init__(self):
                self.stdout = mock.Mock()
                self.stdout.readline.side_effect = KeyboardInterrupt
                self.returncode = 0

            def poll(self):
                return None

            def terminate(self):
                self.terminated = True

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        proc = _Proc()
        with mock.patch.object(utils.subprocess, "Popen", return_value=proc):
            rc = utils.run_command_streaming(["x"])
        self.assertEqual(rc, 130)
        self.assertTrue(proc.stdout.close.called)

    def test_dynamic_parallel_count(self):
        with (
            mock.patch.object(utils.os, "cpu_count", return_value=8),
            mock.patch.object(utils.os, "getloadavg", return_value=(1.0, 0, 0)),
        ):
            self.assertEqual(utils.get_dynamic_parallel_count(), 7)
        with mock.patch.object(utils.os, "getloadavg", side_effect=OSError("no")):
            self.assertEqual(utils.get_dynamic_parallel_count(), 2)


class ProcessCleanupTest(unittest.TestCase):
    def setUp(self):
        with utils._active_procs_lock:
            self._saved = set(utils._active_procs)
            utils._active_procs.clear()

    def tearDown(self):
        with utils._active_procs_lock:
            utils._active_procs.clear()
            utils._active_procs.update(self._saved)

    def test_register_unregister(self):
        proc = mock.Mock()
        utils.register_proc(proc)
        self.assertIn(proc, utils._active_procs)
        utils.unregister_proc(proc)
        self.assertNotIn(proc, utils._active_procs)

    def test_cleanup_terminates_and_escalates(self):
        finished = mock.Mock()
        finished.poll.return_value = 0

        stubborn = mock.Mock()
        stubborn.poll.return_value = None
        stubborn.wait.side_effect = [subprocess.TimeoutExpired("x", 5), None]

        broken = mock.Mock()
        broken.poll.return_value = None
        broken.terminate.side_effect = RuntimeError("deny")

        for proc in (finished, stubborn, broken):
            utils.register_proc(proc)
        out = io.StringIO()
        with redirect_stdout(out):
            utils.cleanup_active_procs()
        stubborn.terminate.assert_called_once()
        stubborn.kill.assert_called_once()
        broken.terminate.assert_called_once()
        self.assertIn("子进程清理失败", out.getvalue())

    def test_install_signal_handlers_registers_and_exits(self):
        with mock.patch("signal.signal") as register:
            utils.install_signal_handlers()
        handler = register.call_args_list[0].args[1]
        with mock.patch.object(utils, "cleanup_active_procs") as cleanup:
            with self.assertRaises(SystemExit) as ctx:
                handler(signal.SIGINT, None)
        self.assertEqual(ctx.exception.code, 130)
        cleanup.assert_called_once()

    def test_install_signal_handlers_ignores_non_main_thread(self):
        with mock.patch("signal.signal", side_effect=ValueError("not main")):
            utils.install_signal_handlers()


class LogFileTest(unittest.TestCase):
    def setUp(self):
        utils._close_log_file()
        self.work = tempfile.mkdtemp(prefix="xhm_test_log_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.addCleanup(utils._close_log_file)
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        os.environ.pop("XHM_LOG_FILE", None)

    def test_safe_print_appends_to_log_file(self):
        path = os.path.join(self.work, "logs", "xhm.log")
        os.environ["XHM_LOG_FILE"] = path
        utils.safe_print("hello")
        utils.safe_print("world")
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "hello\nworld\n")
        self.assertIsNotNone(utils._log_file_handle)

    def test_log_rotate_reopens_on_inode_change(self):
        path = os.path.join(self.work, "xhm.log")
        os.environ["XHM_LOG_FILE"] = path
        utils.safe_print("old")
        rotated = os.path.join(self.work, "xhm.log.1")
        os.replace(path, rotated)
        utils._log_file_checked = -100.0
        utils.safe_print("new")
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "new\n")
        with open(rotated, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "old\n")

    def test_log_file_rotated_missing(self):
        self.assertTrue(utils._log_file_rotated(os.path.join(self.work, "absent")))


class FileLockTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_flock_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self._saved_atexit = dict(file_lock._atexit_registered)
        file_lock._atexit_registered.clear()

    def tearDown(self):
        file_lock._atexit_registered.clear()
        file_lock._atexit_registered.update(self._saved_atexit)

    def _write(self, name, text):
        path = os.path.join(self.work, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_lock_dir_and_owner(self):
        with mock.patch.object(file_lock, "get_config", return_value="/x"):
            self.assertEqual(file_lock.get_lock_dir(), "/x")
        with mock.patch.object(file_lock, "get_config", return_value=None):
            self.assertEqual(
                file_lock.get_lock_dir(), os.path.join(os.path.expanduser("~"), ".xhm", "locks")
            )
        self.assertTrue(file_lock._lock_dir_owned_by_user(self.work))
        with mock.patch.object(file_lock.os, "stat", side_effect=OSError("no")):
            self.assertTrue(file_lock._lock_dir_owned_by_user("/no/such"))

    def test_pid_helpers(self):
        self.assertTrue(file_lock.pid_alive(os.getpid()))
        self.assertFalse(file_lock.pid_alive(999999))
        with mock.patch.object(file_lock.os, "kill", side_effect=PermissionError):
            self.assertTrue(file_lock.pid_alive(1))
        with mock.patch.object(file_lock.os, "kill", side_effect=OSError):
            self.assertEqual(file_lock.pid_alive(1), os.name != "nt")
        self.assertIsNone(file_lock._proc_starttime(999999))
        payload = json.loads(file_lock._lock_payload())
        self.assertEqual(payload["pid"], os.getpid())

    def test_sanitize_and_stale_removal(self):
        self.assertEqual(file_lock.sanitize_lock_name("a/b c"), "a_b_c")
        self.assertFalse(file_lock._remove_stale_lock(os.path.join(self.work, "absent")))
        path = self._write("lock", "{}")
        self.assertTrue(file_lock._remove_stale_lock(path))
        self.assertFalse(os.path.exists(path))

    def test_handle_corrupt_and_dead_lock(self):
        path = self._write("corrupt", "[]")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertTrue(file_lock._handle_existing_lock(path, "res"))
        self.assertIn("锁文件损坏", out.getvalue())

        dead = self._write("dead", "999999")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertTrue(file_lock._handle_existing_lock(dead, "res"))
        self.assertIn("PID 已退出", out.getvalue())

        bad_start = self._write("bad_start", '{"pid": 1, "start": "5"}')
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertTrue(file_lock._handle_existing_lock(bad_start, "res"))
        self.assertIn("锁文件损坏", out.getvalue())

        non_object = self._write("non_object", "123")
        with (
            mock.patch.object(file_lock, "pid_alive", return_value=False),
            redirect_stdout(io.StringIO()),
        ):
            self.assertTrue(file_lock._handle_existing_lock(non_object, "res"))

    def test_handle_live_lock_and_pid_reuse(self):
        live = self._write("live", json.dumps({"pid": os.getpid(), "start": 5}))
        with (
            mock.patch.object(file_lock, "pid_alive", return_value=True),
            mock.patch.object(file_lock, "_proc_starttime", return_value=5),
            redirect_stdout(io.StringIO()),
        ):
            self.assertFalse(file_lock._handle_existing_lock(live, "res"))

        reused = self._write("reused", json.dumps({"pid": os.getpid(), "start": 5}))
        out = io.StringIO()
        with (
            mock.patch.object(file_lock, "pid_alive", return_value=True),
            mock.patch.object(file_lock, "_proc_starttime", return_value=6),
            redirect_stdout(out),
        ):
            self.assertTrue(file_lock._handle_existing_lock(reused, "res"))
        self.assertIn("已被系统复用", out.getvalue())

        no_start = self._write("no_start", json.dumps({"pid": os.getpid()}))
        with (
            mock.patch.object(file_lock, "pid_alive", return_value=True),
            redirect_stdout(io.StringIO()),
        ):
            self.assertFalse(file_lock._handle_existing_lock(no_start, "res"))

    def test_acquire_and_release(self):
        with mock.patch.object(file_lock, "get_lock_dir", return_value=self.work):
            lock = file_lock.acquire_lock("/config/app.yml", lock_prefix="p_")
            self.assertIsNotNone(lock)
            self.assertTrue(os.path.exists(lock))
            self.assertIn(lock, file_lock._atexit_registered)
            file_lock.release_lock(lock)
            self.assertFalse(os.path.exists(lock))
            self.assertNotIn(lock, file_lock._atexit_registered)

    def test_acquire_failure_paths(self):
        target = "/config/app.yml"
        with (
            mock.patch.object(file_lock, "get_lock_dir", return_value=self.work),
            mock.patch.object(file_lock, "ensure_dir", side_effect=OSError("deny")),
            redirect_stdout(io.StringIO()),
        ):
            self.assertIsNone(file_lock.acquire_lock(target))

        with (
            mock.patch.object(file_lock, "get_lock_dir", return_value=self.work),
            mock.patch.object(file_lock, "_lock_dir_owned_by_user", return_value=False),
            redirect_stdout(io.StringIO()),
        ):
            self.assertIsNone(file_lock.acquire_lock(target))

        with (
            mock.patch.object(file_lock, "get_lock_dir", return_value=self.work),
            mock.patch.object(file_lock.os, "open", side_effect=OSError("nope")),
            redirect_stdout(io.StringIO()),
        ):
            self.assertIsNone(file_lock.acquire_lock(target))

    def test_acquire_write_failure_rolls_back(self):
        with (
            mock.patch.object(file_lock, "get_lock_dir", return_value=self.work),
            mock.patch.object(file_lock.os, "write", side_effect=OSError("full")),
            redirect_stdout(io.StringIO()),
        ):
            self.assertIsNone(file_lock.acquire_lock("/config/app.yml"))
        self.assertEqual([n for n in os.listdir(self.work) if n.endswith(".lock")], [])

    def test_acquire_competition_gives_up(self):
        with (
            mock.patch.object(file_lock, "get_lock_dir", return_value=self.work),
            mock.patch.object(file_lock.os.path, "exists", return_value=False),
            mock.patch.object(file_lock.os, "open", side_effect=FileExistsError),
            redirect_stdout(io.StringIO()),
        ):
            self.assertIsNone(file_lock.acquire_lock("/config/app.yml"))

    def test_acquire_respects_live_lock(self):
        with mock.patch.object(file_lock, "get_lock_dir", return_value=self.work):
            first = file_lock.acquire_lock("/config/app.yml")
            second = file_lock.acquire_lock("/config/app.yml")
            file_lock.release_lock(first)
        self.assertIsNotNone(first)
        self.assertIsNone(second)

    def test_release_skips_foreign_or_corrupt(self):
        foreign = self._write("foreign", json.dumps({"pid": 999999, "start": 1}))
        file_lock.release_lock(foreign)
        self.assertTrue(os.path.exists(foreign))

        corrupt = self._write("corrupt", "not-json")
        file_lock.release_lock(corrupt)
        self.assertTrue(os.path.exists(corrupt))

        file_lock.release_lock(os.path.join(self.work, "absent"))


if __name__ == "__main__":
    unittest.main()
