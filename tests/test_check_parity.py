# -*- coding: utf-8 -*-
"""清单结构等价校验脚本回归测试（ansible/inventory/check_parity.py）。

该脚本原先没有测试；这里覆盖范围展开、INI/YAML 解析后的比较结论
（0 一致 / 1 有差异 / 2 文件缺失）以及 ``--stats`` 统计输出。
"""

import importlib.util
import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

_SCRIPT = os.path.join(_ROOT, "ansible", "inventory", "check_parity.py")
_spec = importlib.util.spec_from_file_location("check_parity", _SCRIPT)
parity = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(parity)


INI = """\
[web]
h1 ansible_host=10.0.0.1 cluster=prod enabled=yes
h2 ansible_host=10.0.0.2 cluster=prod enabled=true
"""

YML = """\
all:
  children:
    web:
      hosts:
        h1:
          ansible_host: 10.0.0.1
          cluster: prod
          enabled: true
        h2:
          ansible_host: 10.0.0.2
          cluster: prod
          enabled: true
"""


class ExpandTest(unittest.TestCase):
    def test_plain_name(self):
        self.assertEqual(parity.expand("web"), ["web"])

    def test_range(self):
        self.assertEqual(parity.expand("jara[1:8]"), ["jara%d" % i for i in range(1, 9)])

    def test_zero_padded_range_keeps_width(self):
        self.assertEqual(parity.expand("web[01:05]"), ["web01", "web02", "web03", "web04", "web05"])

    def test_non_range_name(self):
        self.assertEqual(parity.expand("host-a"), ["host-a"])

    def test_suffix_after_range(self):
        self.assertEqual(parity.expand("a[1:2]x"), ["a1x", "a2x"])


class CompareTest(unittest.TestCase):
    """用临时小样本驱动完整的 INI/YAML 比较与退出码契约。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)

    def _write(self, name, content):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    def _run(self, argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = parity.main(argv)
        return code, out.getvalue()

    def test_identical_returns_zero(self):
        ini = self._write("hosts.ini", INI)
        yml = self._write("hosts.yml", YML)
        code, out = self._run(["check_parity.py", ini, yml])
        self.assertEqual(code, 0)
        self.assertIn("完全等价", out)

    def test_group_difference_returns_one(self):
        ini = self._write("hosts.ini", INI + "h3 ansible_host=10.0.0.3\n")
        yml = self._write("hosts.yml", YML)
        code, out = self._run(["check_parity.py", ini, yml])
        self.assertEqual(code, 1)
        self.assertIn("组 web 缺少主机: h3", out)

    def test_host_var_difference_returns_one(self):
        ini = self._write("hosts.ini", INI.replace("enabled=yes", "enabled=no"))
        yml = self._write("hosts.yml", YML)
        code, out = self._run(["check_parity.py", ini, yml])
        self.assertEqual(code, 1)
        self.assertIn("主机 h1 的 enabled", out)

    def test_missing_file_returns_two(self):
        ini = os.path.join(self.tmp, "absent.ini")
        yml = self._write("hosts.yml", YML)
        code, out = self._run(["check_parity.py", ini, yml])
        self.assertEqual(code, 2)
        self.assertIn("文件不存在", out)

    def test_stats_output(self):
        ini = self._write("hosts.ini", INI)
        yml = self._write("hosts.yml", YML)
        code, out = self._run(["check_parity.py", "--stats", ini, yml])
        self.assertEqual(code, 0)
        self.assertIn("组数 1，唯一主机 2", out)
        self.assertIn("主机数", out)
        self.assertIn("web", out)


if __name__ == "__main__":
    unittest.main()
