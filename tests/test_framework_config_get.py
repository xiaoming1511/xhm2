# -*- coding: utf-8 -*-
"""framework_config.get() / load_config() 拷贝语义与热更新回归测试。"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import framework_config


class GetCopySemanticsTest(unittest.TestCase):
    def setUp(self):
        self._saved_cache = framework_config._cache
        framework_config._cache = {
            "defaults": {"ssh_user": "u", "parallel_workers": 4},
            "monitor": {"services": {"jar": {"prefix": "jar"}}},
            "logging": {"fallback_encodings": ["utf-8", "gbk"]},
        }

    def tearDown(self):
        framework_config._cache = self._saved_cache

    def test_nested_value_is_copy(self):
        services = framework_config.get("monitor", "services")
        services["jar"]["prefix"] = "MUTATED"
        again = framework_config.get("monitor", "services")
        self.assertEqual(again["jar"]["prefix"], "jar")
        self.assertEqual(framework_config._cache["monitor"]["services"]["jar"]["prefix"], "jar")

    def test_section_is_copy(self):
        section = framework_config.get("monitor")
        section["services"]["jar"]["prefix"] = "MUTATED"
        self.assertEqual(
            framework_config.get("monitor")["services"]["jar"]["prefix"],
            "jar",
        )

    def test_list_value_is_copy(self):
        encodings = framework_config.get("logging", "fallback_encodings")
        encodings.append("mutated")
        self.assertEqual(framework_config.get("logging", "fallback_encodings"), ["utf-8", "gbk"])

    def test_scalar_and_defaults(self):
        self.assertEqual(framework_config.get("defaults", "ssh_user"), "u")
        self.assertEqual(framework_config.get("defaults", "missing", 7), 7)
        self.assertEqual(framework_config.get("absent", "key", 9), 9)
        self.assertEqual(framework_config.get("absent"), {})

    def test_load_config_is_full_copy(self):
        config = framework_config.load_config()
        config["defaults"]["ssh_user"] = "MUTATED"
        self.assertEqual(framework_config.load_config()["defaults"]["ssh_user"], "u")

    def test_repeated_reads_return_distinct_containers(self):
        first = framework_config.get("monitor", "services")
        second = framework_config.get("monitor", "services")
        self.assertIsNot(first, second)
        self.assertIsNot(first["jar"], second["jar"])

    def test_missing_key_default_container_is_copied(self):
        default = {"nested": [1, 2]}
        got = framework_config.get("defaults", "missing", default)
        got["nested"].append(3)
        self.assertEqual(default, {"nested": [1, 2]})
        self.assertEqual(framework_config.get("defaults", "missing", default), {"nested": [1, 2]})

    def test_section_list_is_copy(self):
        framework_config._cache["lists"] = {"items": ["a"]}
        section = framework_config.get("lists")
        section["items"].append("b")
        self.assertEqual(framework_config.get("lists"), {"items": ["a"]})

    def test_scalar_types_are_preserved(self):
        framework_config._cache["typed"] = {"count": 5, "flag": False, "nothing": None}
        self.assertEqual(framework_config.get("typed", "count"), 5)
        self.assertIsInstance(framework_config.get("typed", "count"), int)
        self.assertIs(framework_config.get("typed", "flag"), False)
        self.assertIsNone(framework_config.get("typed", "nothing"))
        self.assertEqual(
            framework_config.get("typed"), {"count": 5, "flag": False, "nothing": None}
        )

    def test_exotic_container_falls_back_to_deepcopy(self):
        # 配置正常只有 dict/list/标量；tuple 等少见类型应走 deepcopy 兜底，
        # 同样保证修改返回值不影响缓存。
        framework_config._cache["typed"] = {"pair": (1, [2])}
        value = framework_config.get("typed", "pair")
        self.assertEqual(value, (1, [2]))
        value[1].append(3)
        self.assertEqual(framework_config.get("typed", "pair"), (1, [2]))
        self.assertEqual(framework_config.get("typed")["pair"], (1, [2]))


class ReloadConfigTest(unittest.TestCase):
    def setUp(self):
        self._saved_cache = framework_config._cache
        self._work = tempfile.mkdtemp(prefix="xhm_test_fwcfg_")
        self.addCleanup(shutil.rmtree, self._work, True)
        self._path = os.path.join(self._work, "framework.yaml")
        self._write("defaults:\n  ssh_user: alice\n")

    def tearDown(self):
        framework_config._cache = self._saved_cache

    def _write(self, content):
        with open(self._path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)

    # get() 只读缓存；这里用独立实例验证「reload 后读到新值」，
    # 不依赖仓库内 framework.yaml 的实际内容。
    def test_reload_reads_new_values(self):
        with (
            mock.patch.object(framework_config, "_CONFIG_FILE", self._path),
            mock.patch.object(framework_config, "refresh_runtime_snapshots"),
        ):
            framework_config._cache = None
            self.assertEqual(framework_config.get("defaults", "ssh_user"), "alice")
            self._write("defaults:\n  ssh_user: bob\n")
            framework_config.reload_config()
            self.assertEqual(framework_config.get("defaults", "ssh_user"), "bob")


if __name__ == "__main__":
    unittest.main()
