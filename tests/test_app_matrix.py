# -*- coding: utf-8 -*-
"""应用矩阵自检脚本回归测试（ansible/inventory/check_app_matrix.py）。

该脚本原先没有测试；本次重构把 ``_walk`` / ``_load_ini`` / ``main`` 拆小，
这里覆盖清单解析（YAML children 展开、INI :children 不动点、去重）与
E1/E2 告警及退出码契约。
"""

import importlib.util
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

_SCRIPT = os.path.join(_ROOT, "ansible", "inventory", "check_app_matrix.py")
_spec = importlib.util.spec_from_file_location("check_app_matrix", _SCRIPT)
matrix = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(matrix)


class ExpandTest(unittest.TestCase):
    def test_range_and_plain_name(self):
        self.assertEqual(matrix._expand("jar[1:2]"), ["jar1", "jar2"])
        self.assertEqual(matrix._expand("web"), ["web"])
        self.assertEqual(matrix._expand("a[1:2]x"), ["a1x", "a2x"])


class WalkTest(unittest.TestCase):
    """YAML 清单：hosts / vars / children 两遍展开。"""

    def test_nested_children_and_declared(self):
        doc = {
            "hosts": {"h1": {"ansible_host": "10.0.0.1"}, "h2": {}},
            "children": {
                "web": {
                    "hosts": {"h3": {"ansible_host": "10.0.0.3"}},
                    "children": {"db": {"hosts": {"h4": {}}}},
                }
            },
        }
        groups, addr = {}, {}
        declared = matrix._walk(doc, "all", groups, addr)

        self.assertEqual(groups["web"], ["h3", "h4"])
        self.assertEqual(groups["db"], ["h4"])
        self.assertEqual(groups["all"], ["h1", "h2", "h3", "h4"])
        self.assertEqual(declared, {"h1", "h2", "h3", "h4"})
        self.assertEqual(addr["h1"], "10.0.0.1")
        self.assertEqual(addr["h2"], "h2")  # 未写 ansible_host 时回落到主机名
        self.assertEqual(addr["h4"], "h4")

    def test_group_vars_ansible_host_applies_to_members(self):
        doc = {
            "hosts": {"h1": {}, "h2": {}},
            "vars": {"ansible_host": "10.0.0.9"},
        }
        groups, addr = {}, {}
        matrix._walk(doc, "web", groups, addr)
        self.assertEqual(addr["h1"], "10.0.0.9")
        self.assertEqual(addr["h2"], "10.0.0.9")


class LoadIniTest(unittest.TestCase):
    """INI 清单：显式声明、ansible_host 参数、嵌套 :children 不动点。"""

    CONTENT = """\
[web]
h1 ansible_host=10.0.0.1
h2
[db]
h3
[web:children]
db
[all:children]
web
"""

    def test_parse_and_expand(self):
        with tempfile.NamedTemporaryFile(
            "w", suffix=".ini", delete=False, encoding="utf-8"
        ) as handle:
            handle.write(self.CONTENT)
        self.addCleanup(os.unlink, handle.name)

        groups, addr, declared = matrix._load_ini(handle.name)

        self.assertEqual(groups["web"], ["h1", "h2", "h3"])
        self.assertEqual(groups["db"], ["h3"])
        self.assertEqual(groups["all"], ["h1", "h2", "h3"])
        self.assertEqual(declared, {"h1", "h2", "h3"})
        self.assertEqual(addr["h1"], "10.0.0.1")
        self.assertEqual(addr["h2"], "h2")
        self.assertEqual(addr["h3"], "h3")

    def test_dedupe_keeps_first_order(self):
        self.assertEqual(matrix._dedupe(["b", "a", "b", "c"]), ["b", "a", "c"])


class MainTest(unittest.TestCase):
    """main 的告警/退出码契约：0 正常、1 --strict 有告警、2 读取失败。"""

    def _run_main(self, argv, groups, declared, roles=None, extras=None, assertions=None):
        out, err = io.StringIO(), io.StringIO()
        patches = [
            mock.patch.object(matrix, "load_hosts", return_value=(groups, {}, declared)),
            mock.patch.object(matrix, "load_role_apps", return_value=(roles or {}, [])),
            mock.patch.object(matrix, "load_host_extras", return_value=extras or {}),
            mock.patch.object(matrix, "load_subset_assertions", return_value=assertions or {}),
        ]
        with patches[0], patches[1], patches[2], patches[3]:
            with redirect_stdout(out), redirect_stderr(err):
                code = matrix.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_e1_declared_host_missing(self):
        code, out, _ = self._run_main(["--strict"], {"web": ["ghost"]}, set())
        self.assertEqual(code, 1)
        self.assertIn("[E1]", out)
        self.assertIn("[E1] web", out)

    def test_no_issues(self):
        code, out, _ = self._run_main(["--strict"], {"web": ["h1"]}, {"h1"})
        self.assertEqual(code, 0)
        self.assertIn("未发现 E1-E7 类问题", out)

    def test_read_failure_returns_2(self):
        err = io.StringIO()
        with mock.patch.object(matrix, "load_hosts", side_effect=OSError("boom")):
            with redirect_stderr(err):
                code = matrix.main([])
        self.assertEqual(code, 2)
        self.assertIn("读取失败: boom", err.getvalue())

    def test_app_distribution(self):
        roles = {"role_web": {"svc": 8080}}
        code, out, _ = self._run_main(["--app", "svc"], {"role_web": ["h1"]}, {"h1"}, roles=roles)
        self.assertEqual(code, 0)
        self.assertIn("应用 svc 分布在 1 台主机", out)
        self.assertIn("port=8080", out)

    def test_e2_empty_role_reported(self):
        # role_web 有应用但组里没有任何主机承载 → E2
        roles = {"role_web": {"svc": 8080}}
        code, out, _ = self._run_main(["--strict"], {"role_web": []}, set(), roles=roles)
        self.assertEqual(code, 1)
        self.assertIn("[E2]", out)


if __name__ == "__main__":
    unittest.main()
