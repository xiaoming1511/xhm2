#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第二轮宽捕获复审计：mysql_client 两处收窄后的回归测试。

本轮把 ``_read_stream_to_bytes`` 与 ``_cleanup_on_exception`` 的
``except Exception`` 收窄为「该调用点真实可能抛出的异常」。这里覆盖：

- 收窄后的预期异常仍保持原有降级/收尾行为；
- 非预期异常（编程错误）不再被静默吞掉，而是向上暴露。

其余三处（importer 模块加载、utils 原子写、ansible 脱敏兜底）为真实边界，
保留宽捕获，其回归用例见 ``tests/test_broad_except_boundaries.py``。
"""

import os
import subprocess
import sys
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import mysql_client as mc


class _FakeStream:
    """可控 read/close 行为的最小二进制流替身。"""

    def __init__(self, read_error=None, close_error=None):
        self.read_error = read_error
        self.close_error = close_error
        self.closed = False

    def read(self):
        if self.read_error is not None:
            raise self.read_error
        return b"payload"

    def close(self):
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


class ReadStreamNarrowTest(unittest.TestCase):
    """_read_stream_to_bytes：只降级 OSError/ValueError，编程错误向上暴露。"""

    def test_oserror_degrades_to_empty_bytes(self):
        stream = _FakeStream(read_error=OSError("pipe boom"))
        buffer = {}
        mc._read_stream_to_bytes(stream, buffer, "data")
        self.assertEqual(buffer["data"], b"")
        self.assertTrue(stream.closed)

    def test_value_error_degrades_to_empty_bytes(self):
        stream = _FakeStream(read_error=ValueError("closed"))
        buffer = {}
        mc._read_stream_to_bytes(stream, buffer, "data")
        self.assertEqual(buffer["data"], b"")
        self.assertTrue(stream.closed)

    def test_success_stores_bytes(self):
        stream = _FakeStream()
        buffer = {}
        mc._read_stream_to_bytes(stream, buffer, "data")
        self.assertEqual(buffer["data"], b"payload")
        self.assertTrue(stream.closed)

    def test_close_oserror_is_suppressed(self):
        stream = _FakeStream(close_error=OSError("close boom"))
        buffer = {}
        mc._read_stream_to_bytes(stream, buffer, "data")
        self.assertEqual(buffer["data"], b"payload")
        self.assertTrue(stream.closed)

    def test_unexpected_error_is_not_swallowed_but_stream_still_closed(self):
        stream = _FakeStream(read_error=RuntimeError("programming bug"))
        buffer = {}
        with self.assertRaises(RuntimeError):
            mc._read_stream_to_bytes(stream, buffer, "data")
        self.assertNotIn("data", buffer)
        self.assertTrue(stream.closed)


class CleanupNarrowTest(unittest.TestCase):
    """_cleanup_on_exception：只吞 OSError/TimeoutExpired，编程错误向上暴露。"""

    def _live_proc(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        return proc

    def test_timeout_expired_still_kills_process(self):
        proc = self._live_proc()
        proc.wait.side_effect = subprocess.TimeoutExpired(cmd="mysql", timeout=5)
        mc._cleanup_on_exception(proc, "")
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()

    def test_oserror_still_kills_process(self):
        proc = self._live_proc()
        proc.terminate.side_effect = OSError("terminate boom")
        mc._cleanup_on_exception(proc, "")
        proc.kill.assert_called_once()

    def test_kill_error_is_suppressed(self):
        proc = self._live_proc()
        proc.terminate.side_effect = OSError("terminate boom")
        proc.kill.side_effect = OSError("kill boom")
        mc._cleanup_on_exception(proc, "")  # 不应抛出
        proc.kill.assert_called_once()

    def test_unexpected_error_is_not_swallowed(self):
        proc = self._live_proc()
        proc.terminate.side_effect = RuntimeError("programming bug")
        with self.assertRaises(RuntimeError):
            mc._cleanup_on_exception(proc, "")
        proc.kill.assert_not_called()


if __name__ == "__main__":
    unittest.main()
