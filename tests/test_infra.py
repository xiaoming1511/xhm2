# -*- coding: utf-8 -*-
"""基础设施回归测试：远端清理拦截、流式输出、导入隔离、锁名唯一、时间窗口。"""

import io
import os
import sys
import tempfile
import threading
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import mysql_client  # noqa: E402
from common.ansible_ops import _reject_log_path  # noqa: E402
from common.importer import _import_with_dir  # noqa: E402
from modules.monitor.gonghao.gonghao import _parse_minute_window  # noqa: E402


class RejectLogPathTest(unittest.TestCase):
    """远端清理的 log 拦截：既不能漏（通配符），也要覆盖 directory。"""

    CASES = [
        ("/app/a.txt", None, None, False),
        ("/app/logs", None, None, True),
        ("/app/app/../logs/x", None, None, True),
        ("/data/tmp", "lo*", None, True),          # 通配符反推
        ("/data/tmp", "*.lo?", None, True),
        ("/data/tmp", "*.txt", None, False),
        ("/data/tmp", None, "/app/lo*/", True),
        ("/data/tmp", None, "/data/backup", False),
    ]

    def test_cases(self):
        for path, pattern, directory, expected in self.CASES:
            with self.subTest(path=path, pattern=pattern, directory=directory):
                self.assertEqual(
                    _reject_log_path(path, pattern, directory=directory) is not None,
                    expected)


class StreamOutputTest(unittest.TestCase):
    """超长单行必须限内存，且不能截断多字节字符。"""

    class _FakeProc:
        def __init__(self, data):
            self.stdout = io.BytesIO(data)

    def setUp(self):
        self._origin = mysql_client._MAX_PENDING_BYTES

    def tearDown(self):
        mysql_client._MAX_PENDING_BYTES = self._origin

    def _run(self, data, separator="|"):
        mysql_client._MAX_PENDING_BYTES = 1000
        buf = io.BytesIO()
        rows = mysql_client._stream_output_to_file(
            self._FakeProc(data), buf, separator, "t")
        return buf.getvalue(), rows

    def test_normal_lines(self):
        out, rows = self._run(b"a\tb\nc\td\n")
        self.assertEqual(out, b"a|b\nc|d\n")
        self.assertEqual(rows, 2)

    def test_huge_single_line_utf8(self):
        text = "中" * 5000
        out, rows = self._run(text.encode("utf-8"))
        self.assertEqual(out.decode("utf-8"), text)
        self.assertEqual(rows, 1)
        self.assertNotIn(b"\xef\xbf\xbd", out)  # 无替换符 = 未截断字符

    def test_huge_line_then_normal(self):
        out, rows = self._run(("中" * 5000).encode("utf-8") + b"\nfoo\tbar\n")
        self.assertEqual(out.decode("utf-8"), "中" * 5000 + "\nfoo|bar\n")
        self.assertEqual(rows, 2)

    def test_huge_line_gbk(self):
        text = "数" * 3000
        out, rows = self._run(text.encode("gbk"))
        self.assertEqual(out.decode("utf-8"), text)
        self.assertEqual(rows, 1)


class ImporterIsolationTest(unittest.TestCase):
    """按路径加载不得污染 sys.path，并发下也不丢模块。"""

    def test_no_sys_path_mutation(self):
        before = list(sys.path)
        module = _import_with_dir("sql_safety",
                                  os.path.join(_ROOT, "modules", "sql", "execute_sql"))
        self.assertTrue(hasattr(module, "validate_sql_safety"))
        self.assertEqual(sys.path, before)

    def test_concurrent_import(self):
        dml_dir = os.path.join(_ROOT, "modules", "sql", "sql_dml")
        results, errors = [], []

        def worker():
            try:
                results.append(_import_with_dir("dml_safety", dml_dir))
            except Exception as exc:  # pragma: no cover - 失败时由断言暴露
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 16)
        self.assertEqual(len({id(item) for item in results}), 1)


class MinuteWindowTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(_parse_minute_window("20261111123456"), ("2026111112", 30))
        self.assertEqual(_parse_minute_window("2026-11-11 12:03:45"), ("2026111112", 0))
        self.assertIsNone(_parse_minute_window("2026111112"))
        self.assertIsNone(_parse_minute_window("20261311120000"))


if __name__ == "__main__":
    unittest.main()
