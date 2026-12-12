# -*- coding: utf-8 -*-
"""异常不再静默的回归测试（宽泛异常审计修复项）。

覆盖两处「失败被吞掉」的修复：
- 代码质量检查对不可读文件必须留痕，不能把「无法检查」当成「通过」；
- Nacos 巡检结果写盘失败必须返回失败，供调用方带入退出码。
"""

import builtins
import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import code_quality


class CodeQualityUnreadableFileTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_quality_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.path = os.path.join(self.work, "bad.py")
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("x = 1\n")

    def test_unreadable_file_is_reported(self):
        checker = code_quality.CodeQualityChecker(self.work)
        real_open = builtins.open

        def fake_open(file, *args, **kwargs):
            if os.path.abspath(str(file)) == os.path.abspath(self.path):
                raise OSError("permission denied")
            return real_open(file, *args, **kwargs)

        out = io.StringIO()
        with mock.patch("builtins.open", side_effect=fake_open), redirect_stdout(out):
            issues = checker.check_file_length()
        self.assertEqual(issues, [])
        self.assertIn("无法读取的文件", out.getvalue())
        self.assertIn(self.path, out.getvalue())


class NacosWriteFailureTest(unittest.TestCase):
    def setUp(self):
        from modules.monitor.check_nacos import check_nacos as nacos

        self.nacos = nacos
        self.work = tempfile.mkdtemp(prefix="xhm_test_nacos_")
        self.addCleanup(shutil.rmtree, self.work, True)
        original = nacos.LOG_DIR
        nacos.LOG_DIR = self.work
        self.addCleanup(setattr, nacos, "LOG_DIR", original)

    def test_success_returns_true(self):
        out = io.StringIO()
        with redirect_stdout(out):
            ok = self.nacos.write_results([])
        self.assertTrue(ok)
        self.assertIn("巡检结果已更新", out.getvalue())

    def test_write_failure_returns_false(self):
        out = io.StringIO()
        with (
            mock.patch.object(self.nacos, "atomic_write_lines", side_effect=OSError("disk full")),
            redirect_stdout(out),
        ):
            ok = self.nacos.write_results([])
        self.assertFalse(ok)
        self.assertIn("写入结果失败", out.getvalue())


if __name__ == "__main__":
    unittest.main()
