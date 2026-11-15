# -*- coding: utf-8 -*-
"""进程锁回归测试：锁名按绝对路径唯一、互斥正确、残留锁可接管。"""

import json
import os
import shutil
import sys
import tempfile
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import framework_config  # noqa: E402
from common.file_lock import acquire_lock, release_lock  # noqa: E402


class FileLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="xhm_lock_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # 锁目录收敛到临时目录，避免污染 ~/.xhm/locks
        os.environ["XHM_TEMP_LOCK_DIR"] = os.path.join(self.tmp, "locks")
        framework_config.reload_config()

    def tearDown(self):
        os.environ.pop("XHM_TEMP_LOCK_DIR", None)
        framework_config.reload_config()

    def _path(self, *parts):
        path = os.path.join(self.tmp, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{}")
        return path

    def test_same_basename_different_dirs_do_not_conflict(self):
        first = self._path("a", "tasks.json")
        second = self._path("b", "tasks.json")
        lock_a = acquire_lock(first, lock_prefix="execute_sql_")
        lock_b = acquire_lock(second, lock_prefix="execute_sql_")
        try:
            self.assertIsNotNone(lock_a)
            self.assertIsNotNone(lock_b)
            self.assertNotEqual(lock_a, lock_b)
        finally:
            release_lock(lock_a)
            release_lock(lock_b)

    def test_same_resource_is_mutually_exclusive(self):
        target = self._path("c", "tasks.json")
        first = acquire_lock(target, lock_prefix="execute_sql_")
        second = acquire_lock(target, lock_prefix="execute_sql_")
        try:
            self.assertIsNotNone(first)
            self.assertIsNone(second)
        finally:
            release_lock(first)

    def test_stale_lock_taken_over(self):
        target = self._path("d", "tasks.json")
        first = acquire_lock(target, lock_prefix="execute_sql_")
        self.assertIsNotNone(first)
        # 伪造"进程已退出"的残留锁
        with open(first, "w", encoding="utf-8") as handle:
            json.dump({"pid": 999999, "start": 1}, handle)
        again = acquire_lock(target, lock_prefix="execute_sql_")
        try:
            self.assertIsNotNone(again)
        finally:
            release_lock(again)


if __name__ == "__main__":
    unittest.main()
