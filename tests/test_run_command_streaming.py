#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""run_command_streaming 超时/自然退出竞态回归测试。

评审 P4：超时定时器在子进程已经退出、主线程尚未检查超时标记的瞬间触发，
会把成功的命令误报成 124（超时）。用可控的假 Popen / 假 Timer 精确复现
「子进程先退出、定时器后触发」的时序，避免依赖真实 sleep 带来的抖动；
另用一条真实命令确认假实现对 Popen 语义的模拟没有偏离。
"""

import io
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common import utils


class _FakeTimer:
    """可控定时器：start 不自动触发，由假进程在指定时机 fire。"""

    last = None

    def __init__(self, interval, function):
        self.interval = interval
        self.function = function
        self.daemon = False
        self.cancelled = False
        _FakeTimer.last = self

    def start(self):
        """记录后等待手动触发。"""

    def cancel(self):
        """标记取消（与被测代码的 finally 清理对应）。"""
        self.cancelled = True

    def fire(self):
        """模拟定时器到点。"""
        if not self.cancelled:
            self.function()


class _FakeProc:
    """假子进程：stdout 立即 EOF；可在 wait 返回前触发定时器。

    ``fire_on_wait=True`` 模拟最坏时序——定时器恰好在子进程退出之后、
    主线程检查标记之前触发。触发时 ``poll()`` 已能拿到退出码，表示
    「自然退出」，不应判超时。
    """

    def __init__(self, returncode=0, fire_on_wait=True):
        self.returncode = returncode
        self.stdout = io.BytesIO(b"")
        self.killed = False
        self._fire_on_wait = fire_on_wait

    def poll(self):
        """与 Popen.poll 一致：已退出返回退出码，运行中返回 None。"""
        return self.returncode

    def wait(self):
        """先让定时器触发，再返回退出码（超时路径由 kill 改写 returncode）。"""
        if self._fire_on_wait:
            _FakeTimer.last.fire()
        return self.returncode

    def kill(self):
        """模拟 kill：子进程以 -9 结束。"""
        self.killed = True
        self.returncode = -9

    def terminate(self):
        """模拟 terminate。"""
        self.killed = True
        self.returncode = -15


class StreamingTimeoutRaceTest(unittest.TestCase):
    """超时标记必须让位给已经完成的自然退出。"""

    def setUp(self):
        _FakeTimer.last = None
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()

    def _run(self, proc, timeout):
        with (
            patch.object(utils.subprocess, "Popen", return_value=proc),
            patch.object(utils.threading, "Timer", _FakeTimer),
            redirect_stdout(self.stdout),
            redirect_stderr(self.stderr),
        ):
            return utils.run_command_streaming(["zz-fake"], timeout=timeout)

    def test_natural_exit_at_timeout_boundary_returns_rc_not_124(self):
        proc = _FakeProc(returncode=0, fire_on_wait=True)
        self.assertEqual(self._run(proc, timeout=1), 0)
        self.assertFalse(proc.killed, "已自然退出时不应再 kill")
        self.assertNotIn("超时", self.stderr.getvalue())

    def test_nonzero_natural_exit_is_preserved(self):
        proc = _FakeProc(returncode=7, fire_on_wait=True)
        self.assertEqual(self._run(proc, timeout=1), 7)
        self.assertFalse(proc.killed)

    def test_real_timeout_still_returns_124(self):
        proc = _FakeProc(returncode=None, fire_on_wait=True)
        self.assertEqual(self._run(proc, timeout=1), 124)
        self.assertTrue(proc.killed)
        self.assertIn("超时", self.stderr.getvalue())

    def test_real_command_success_with_generous_timeout(self):
        """不 mock 的真实路径：快速成功的命令必须返回 0。"""
        with redirect_stdout(self.stdout), redirect_stderr(self.stderr):
            rc = utils.run_command_streaming([sys.executable, "-c", "print('ok')"], timeout=30)
        self.assertEqual(rc, 0)
        self.assertIn("ok", self.stdout.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
