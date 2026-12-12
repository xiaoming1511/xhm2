#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""日志锁重入回归：写入失败时不得持锁自死锁。

历史实现中 ``_append_log_line`` 持有 ``_log_file_lock``（不可重入的
``threading.Lock``）时调用 ``_close_log_file()``，后者再次获取同一把锁：

- 配置 ``XHM_LOG_FILE`` 后 ``safe_print`` 每行都会走到这里；
- 日志写入失败（磁盘满、fd 失效、只读挂载）本应降级丢日志，实际却让
  进程永久阻塞，连解释器退出时的 atexit 关闭也会卡住。

主回归用例放在**子进程 + 超时**里执行：若死锁被重新引入，测试会得到
``TimeoutExpired`` 失败，而不是把整个测试进程挂死。
"""

import os
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common import utils

# 子进程中复现「句柄可写但 write/flush 抛 OSError」的磁盘满场景。
_DEADLOCK_SCRIPT = r"""
import sys
import threading
import time

sys.path.insert(0, ".")
from common import utils


class BadHandle:
    def write(self, text):
        raise OSError("disk full")

    def flush(self):
        raise OSError("disk full")

    def close(self):
        pass


log_path = sys.argv[1]
utils._log_file_handle = BadHandle()
utils._log_file_path = log_path
utils._log_file_ident = (-2, -2)
utils._log_file_checked = time.monotonic()

result = []


def worker():
    utils._append_log_line("x", log_path)
    result.append("done")


thread = threading.Thread(target=worker, daemon=True)
thread.start()
thread.join(5.0)
if thread.is_alive() or not result:
    print("DEADLOCK")
    sys.stdout.flush()
    sys.exit(3)
print("DONE")
sys.stdout.flush()
"""


class LogLockReentrantTest(unittest.TestCase):
    """写入失败路径必须在真实锁下返回，而不是自死锁。"""

    def test_write_failure_does_not_deadlock_in_subprocess(self):
        """磁盘满时 ``_append_log_line`` 必须快速返回并让进程正常退出。

        修复前：同一脚本在 ``_close_log_file()`` 处永久阻塞（atexit 也会
        卡住），子进程超时；修复后：打印 DONE、退出码 0。
        """
        fd, log_path = tempfile.mkstemp(prefix="xhm_deadlock_")
        os.close(fd)
        self.addCleanup(os.remove, log_path)
        completed = subprocess.run(
            [sys.executable, "-c", _DEADLOCK_SCRIPT, log_path],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("DONE", completed.stdout)
        self.assertNotIn("DEADLOCK", completed.stdout)

    def test_write_failure_clears_cache_then_reopens_real_file(self):
        """写失败后清空缓存，下一次调用重新 open 并写入真实临时文件。"""
        fd, log_path = tempfile.mkstemp(prefix="xhm_recover_")
        os.close(fd)
        self.addCleanup(os.remove, log_path)
        self.addCleanup(utils._close_log_file)

        class BadHandle:
            def write(self, text):
                raise OSError("disk full")

            def flush(self):
                raise OSError("disk full")

            def close(self):
                pass

        stat = os.stat(log_path)
        utils._log_file_handle = BadHandle()
        utils._log_file_path = log_path
        utils._log_file_ident = (stat.st_dev, stat.st_ino)
        # 刚检查过 inode，走缓存句柄，直接触发 write/flush 失败。
        utils._log_file_checked = time.monotonic()

        utils._append_log_line("hello", log_path)

        self.assertIsNone(utils._log_file_handle)
        self.assertIsNone(utils._log_file_path)
        self.assertIsNone(utils._log_file_ident)

        utils._append_log_line("hello", log_path)

        self.assertIsNotNone(utils._log_file_handle)
        with open(log_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "hello\n")

    def test_close_log_file_uses_real_non_reentrant_lock(self):
        """正常关闭路径仍使用不可重入锁，且可在锁外安全调用。"""
        self.addCleanup(utils._close_log_file)
        utils._close_log_file()
        self.assertIsNone(utils._log_file_handle)
        self.assertTrue(utils._log_file_lock.acquire(blocking=False))
        utils._log_file_lock.release()


if __name__ == "__main__":
    unittest.main()
