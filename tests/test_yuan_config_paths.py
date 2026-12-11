#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""``modules/sql/yuan/config.py`` 关键路径测试。

该模块是演练副本 ``queryAndUpdate_sql.py`` 的配置源：7 个业务常量通过
PEP 562 模块级 ``__getattr__`` 从 ``framework.yaml`` 的 ``query_and_update``
节惰性读取，每次访问实时读取，因此支持配置热重载。

本文件直接测真实 config 模块（现有 ``test_query_update_yuan_entry.py`` 通过
patch ``Q._config`` 绕过了它），覆盖：

- 导入成功与 ``_SPEC`` 规范表结构；
- 未配置时的 7 个默认值（含 ``MYSQL_PORT`` 为 int、口令默认空串）；
- 配置覆盖（含非空口令）；
- 每次访问实时读取（热重载、无模块级缓存）；
- 未知属性抛 ``AttributeError`` / ``hasattr`` 为 False；
- ``from ... import SEP`` 经模块 ``__getattr__`` 取值；
- ``common.importer.lazy_module`` 按目录加载的确实是本文件。

全部用例 mock ``common.settings._read_config``，不联网、不读本机真实
framework.yaml。
"""

import os
import sys
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from modules.sql.yuan import config

# 属性名 → (配置节, 配置键, 默认值)
_EXPECTED_SPEC = {
    "SEP": ("query_and_update", "sep", "|~|"),
    "TABLE": ("query_and_update", "table", "HSH.MCI_SA_SYSTEMPARAM"),
    "LOGIN_PATH": ("query_and_update", "login_path", "hsh"),
    "MYSQL_HOST": ("query_and_update", "mysql_host", "10.108.228.233"),
    "MYSQL_PORT": ("query_and_update", "mysql_port", 8882),
    "MYSQL_USER": ("query_and_update", "mysql_user", "hsh"),
    "MYSQL_PASSWORD": ("query_and_update", "mysql_password", ""),
}


def _patch_read_config(values):
    """mock ``common.settings._read_config`` 按 (section, key) 返回配置值。

    未在 ``values`` 中给出的键回退到调用方传入的 default，模拟「未配置」。
    """

    def fake_read_config(section, key, default):
        return values.get((section, key), default)

    return mock.patch("common.settings._read_config", side_effect=fake_read_config)


class SpecTableTest(unittest.TestCase):
    """模块导入与 ``_SPEC`` 规范表。"""

    def test_module_imports(self):
        self.assertTrue(hasattr(config, "_SPEC"))
        self.assertTrue(callable(config.__getattr__))

    def test_spec_contains_all_seven_keys(self):
        self.assertEqual(set(config._SPEC), set(_EXPECTED_SPEC))

    def test_spec_entries_are_section_key_default(self):
        for name, entry in config._SPEC.items():
            with self.subTest(name=name):
                self.assertEqual(len(entry), 3)
                section, key, _default = entry
                self.assertEqual(section, "query_and_update")
                self.assertIsInstance(key, str)
                self.assertTrue(key)

    def test_spec_matches_expected_mapping(self):
        for name, expected in _EXPECTED_SPEC.items():
            with self.subTest(name=name):
                self.assertEqual(config._SPEC[name], expected)


class DefaultValueTest(unittest.TestCase):
    """未配置时返回内置默认值。"""

    def test_attributes_fall_back_to_defaults(self):
        with mock.patch("common.settings._read_config", side_effect=lambda s, k, d: d):
            for name, (_section, _key, expected) in _EXPECTED_SPEC.items():
                with self.subTest(name=name):
                    self.assertEqual(getattr(config, name), expected)

    def test_mysql_port_default_is_int(self):
        with mock.patch("common.settings._read_config", side_effect=lambda s, k, d: d):
            self.assertIsInstance(config.MYSQL_PORT, int)
            self.assertEqual(config.MYSQL_PORT, 8882)

    def test_mysql_password_default_is_empty(self):
        with mock.patch("common.settings._read_config", side_effect=lambda s, k, d: d):
            self.assertEqual(config.MYSQL_PASSWORD, "")


class ConfigOverrideTest(unittest.TestCase):
    """framework.yaml 有配置时返回配置值。"""

    _OVERRIDES = {
        ("query_and_update", "sep"): "<|>",
        ("query_and_update", "table"): "OPS.PARAM_TABLE",
        ("query_and_update", "login_path"): "/etc/mysql/ops-login.cnf",
        ("query_and_update", "mysql_host"): "192.0.2.10",
        ("query_and_update", "mysql_port"): 13306,
        ("query_and_update", "mysql_user"): "reporter",
        ("query_and_update", "mysql_password"): "s3cret",
    }

    def test_attributes_return_configured_values(self):
        with _patch_read_config(self._OVERRIDES):
            for name, (_section, key, _default) in _EXPECTED_SPEC.items():
                with self.subTest(name=name):
                    self.assertEqual(
                        getattr(config, name), self._OVERRIDES[("query_and_update", key)]
                    )

    def test_non_empty_password_is_returned(self):
        with _patch_read_config(self._OVERRIDES):
            self.assertEqual(config.MYSQL_PASSWORD, "s3cret")


class HotReloadTest(unittest.TestCase):
    """每次属性访问实时读取，修改配置后再次访问即可拿到新值。"""

    def test_second_access_reads_new_value(self):
        values = {("query_and_update", "sep"): "old"}
        with _patch_read_config(values):
            self.assertEqual(config.SEP, "old")
            values[("query_and_update", "sep")] = "new"
            self.assertEqual(config.SEP, "new")

    def test_all_attributes_are_read_live(self):
        values = {}
        with _patch_read_config(values):
            for index, name in enumerate(_EXPECTED_SPEC):
                with self.subTest(name=name):
                    first = "value-{}-a".format(index)
                    second = "value-{}-b".format(index)
                    _section, key, _default = _EXPECTED_SPEC[name]
                    values[("query_and_update", key)] = first
                    self.assertEqual(getattr(config, name), first)
                    values[("query_and_update", key)] = second
                    self.assertEqual(getattr(config, name), second)


class UnknownAttributeTest(unittest.TestCase):
    """未知属性按 PEP 562 约定抛 ``AttributeError``。"""

    def test_accessing_unknown_attribute_raises(self):
        with self.assertRaises(AttributeError):
            _ = config.NOT_EXIST

    def test_hasattr_is_false_for_unknown_attribute(self):
        self.assertFalse(hasattr(config, "NOT_EXIST"))


class FromImportTest(unittest.TestCase):
    """``from modules.sql.yuan.config import SEP`` 触发模块 ``__getattr__``。"""

    def test_from_import_uses_lazy_getattr(self):
        with _patch_read_config({("query_and_update", "sep"): "<=>"}):
            from modules.sql.yuan.config import SEP

            self.assertEqual(SEP, "<=>")


class LazyModuleIntegrationTest(unittest.TestCase):
    """``lazy_module`` 按目录加载的确实是 yuan 目录下的 config.py。"""

    def setUp(self):
        # ``lazy_module`` 以裸名 ``config`` 登记模块；保存并清理，
        # 避免与本进程其他测试的同名模块互相污染，结束后原样还原。
        self._saved_bare_config = sys.modules.pop("config", None)

    def tearDown(self):
        if self._saved_bare_config is not None:
            sys.modules["config"] = self._saved_bare_config
        else:
            sys.modules.pop("config", None)

    def test_lazy_module_loads_this_file_and_reads_attributes(self):
        from common.importer import lazy_module

        yuan_dir = os.path.dirname(os.path.abspath(config.__file__))
        loader = lazy_module("config", base_dir=yuan_dir)

        with _patch_read_config({("query_and_update", "mysql_port"): 4321}):
            module = loader.load()
            self.assertEqual(
                os.path.normcase(os.path.abspath(module.__file__)),
                os.path.normcase(os.path.abspath(config.__file__)),
            )
            self.assertEqual(module.MYSQL_PORT, 4321)
            self.assertEqual(module.SEP, "|~|")
            self.assertFalse(hasattr(module, "NOT_EXIST"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
