#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""``common`` 包门面惰性再导出的兼容性与启动开销回归测试。

``common/__init__.py`` 将原顶层 eager ``from common.utils import ...`` 改为
PEP 562 懒加载，目的是让 ``import common.command_catalog`` / ``common.cli`` 不再
连锁加载 ``common.utils`` → ``common.inventory_utils`` → ``yaml``（约 14ms）。
本文件锁定三件事：

- **向后兼容**：``from common import XhmError``、``common.expand_target_hosts``、
  ``from common import *`` 与 ``dir(common)`` 的对外行为不变；
- **同一对象**：门面导出的异常类/函数与 ``common.utils`` 中定义的是同一对象
  （``is``），且首次访问后缓存到模块全局，后续访问不再走 ``__getattr__``；
- **惰性**：全新解释器中只导入 ``common.command_catalog`` 时，
  ``common.utils`` / ``common.inventory_utils`` / ``yaml`` 均未出现在
  ``sys.modules``——回退为顶层 eager 导入会让该断言直接失败。
"""

import importlib
import os
import subprocess
import sys
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import common
import common.utils as common_utils


class CommonFacadeLazyTest(unittest.TestCase):
    """门面惰性导出的行为与缓存。"""

    def test_all_exports_match_common_utils(self):
        """``__all__`` 中每个名字都能解析，且与 common.utils 是同一对象。"""
        for name in common.__all__:
            self.assertIs(getattr(common, name), getattr(common_utils, name), name)

    def test_first_access_caches_in_module_globals(self):
        """首次访问后写入模块全局，后续访问直接命中（不再触发 ``__getattr__``）。"""
        saved = common.__dict__.pop("expand_target_hosts", None)
        try:
            self.assertNotIn("expand_target_hosts", common.__dict__)
            resolved = common.expand_target_hosts
            self.assertIs(resolved, common_utils.expand_target_hosts)
            self.assertIn("expand_target_hosts", common.__dict__)
            self.assertIs(common.expand_target_hosts, resolved)
        finally:
            if saved is not None:
                common.__dict__["expand_target_hosts"] = saved

    def test_unknown_attribute_raises_attribute_error(self):
        """未声明的名字必须按模块协议抛 AttributeError。"""
        with self.assertRaises(AttributeError) as ctx:
            _ = common.definitely_missing_attr  # type: ignore[attr-defined]
        self.assertIn("common", str(ctx.exception))
        self.assertIn("definitely_missing_attr", str(ctx.exception))

    def test_missing_export_on_utils_raises_attribute_error(self):
        """``__all__`` 声明了但 common.utils 缺失时，仍抛规范 AttributeError。"""
        saved = common.__dict__.pop("XhmError", None)
        try:
            with mock.patch.object(
                importlib, "import_module", return_value=types.SimpleNamespace()
            ):
                with self.assertRaises(AttributeError) as ctx:
                    _ = common.XhmError
            self.assertIn("XhmError", str(ctx.exception))
        finally:
            if saved is not None:
                common.__dict__["XhmError"] = saved

    def test_dir_exposes_lazy_exports(self):
        """``dir(common)`` 必须包含全部惰性导出名（IDE/自省可见）。"""
        names = dir(common)
        for name in common.__all__:
            self.assertIn(name, names)

    def test_star_import_brings_all_exports(self):
        """``from common import *`` 按 ``__all__`` 导出全部兼容名字。"""
        namespace: dict[str, object] = {}
        exec("from common import *", namespace)
        for name in common.__all__:
            self.assertIs(namespace[name], getattr(common_utils, name), name)

    def test_command_catalog_import_does_not_load_utils(self):
        """全新解释器中导入 common.command_catalog 不得加载 utils/yaml。"""
        probe = (
            "import sys\n"
            "import common.command_catalog\n"
            "loaded = [m for m in ('common.utils', 'common.inventory_utils', 'yaml')"
            " if m in sys.modules]\n"
            "if loaded:\n"
            "    raise SystemExit('unexpected eager imports: %r' % (loaded,))\n"
            "from common import XhmError\n"
            "import common, common.utils\n"
            "if common.XhmError is not common.utils.XhmError:\n"
            "    raise SystemExit('facade identity mismatch')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=REPO_ROOT,
            capture_output=True,
        )
        self.assertEqual(
            proc.returncode,
            0,
            "惰性门面回归: {!r}".format(proc.stderr.decode("utf-8", "replace")[-500:]),
        )


if __name__ == "__main__":
    unittest.main()
