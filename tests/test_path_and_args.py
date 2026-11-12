# -*- coding: utf-8 -*-
"""输出路径白名单与参数注入防护测试。"""

import os
import sys
import tempfile
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common.exceptions import ValidationError  # noqa: E402
from common.mysql_client import build_mysql_cmd, build_mysqldump_cmd  # noqa: E402
from common.path_validator import validate_path_whitelist  # noqa: E402
from modules.sql.queryAndUpdate_sql import normalize_paramvalue  # noqa: E402


class PathWhitelistTest(unittest.TestCase):
    def setUp(self):
        self.allowed = os.path.join(tempfile.gettempdir(), "xhm_allowed")

    def test_inside_allowed(self):
        self.assertTrue(validate_path_whitelist(
            os.path.join(self.allowed, "a.txt"), [self.allowed], "t"))

    def test_sibling_prefix_not_allowed(self):
        """ /a/b 不能匹配到 /a/bbb """
        self.assertFalse(validate_path_whitelist(
            self.allowed + "xxx/a.txt", [self.allowed], "t"))

    def test_traversal_blocked(self):
        self.assertFalse(validate_path_whitelist(
            os.path.join(self.allowed, "..", "passwd"), [self.allowed], "t"))

    def test_empty_whitelist_fails_closed(self):
        self.assertFalse(validate_path_whitelist("/tmp/a.txt", [], "t"))


class ParamValueGuardTest(unittest.TestCase):
    """PARAMVALUE 的注入防护（反斜杠/引号/分号/注释/超长）。"""

    ALLOWED = ["2", "1|2", "PHOTO_ON", "v1.2.3,beta", "a b c"]

    BLOCKED = [
        "x\\",                  # 反斜杠转义越界
        "a\\' OR 1=1 -- ",
        "a'; DROP TABLE t; -- ",
        "a;b",
        "a--b",
        "a#b",
        "a/*b",
        'a"b',
        "a\x00b",
        "x" * 201,              # 超长
    ]

    def test_allowed(self):
        for value in self.ALLOWED:
            with self.subTest(value=value):
                self.assertIn(normalize_paramvalue(value)[1], ("NUM", "CODE", "STR"))

    def test_blocked(self):
        for value in self.BLOCKED:
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    normalize_paramvalue(value)


class CommandArgumentGuardTest(unittest.TestCase):
    """库名/表名作为位置参数时不得被解析成命令行选项。"""

    def test_database_option_injection_blocked(self):
        for bad in ["--result-file=/tmp/x", "--defaults-file=/etc/passwd", "hsh;drop"]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValidationError):
                    build_mysqldump_cmd({"database": bad})
                with self.assertRaises(ValidationError):
                    build_mysql_cmd({"database": bad})

    def test_table_option_injection_blocked(self):
        with self.assertRaises(ValidationError):
            build_mysqldump_cmd({"database": "hsh", "tables": ["--tab=/tmp"]})

    def test_normal_command_layout(self):
        cmd = build_mysqldump_cmd({"database": "hsh", "tables": ["t1", "t2"]})
        self.assertEqual(cmd[-3:], ["hsh", "t1", "t2"])
        self.assertNotIn("--force", build_mysql_cmd({"database": "hsh"}))


if __name__ == "__main__":
    unittest.main()
