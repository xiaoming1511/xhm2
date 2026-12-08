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
        with mock.patch.object(framework_config, "_CONFIG_FILE", self._path), mock.patch.object(
            framework_config, "refresh_runtime_snapshots"
        ):
            framework_config._cache = None
            self.assertEqual(framework_config.get("defaults", "ssh_user"), "alice")
            self._write("defaults:\n  ssh_user: bob\n")
            framework_config.reload_config()
            self.assertEqual(framework_config.get("defaults", "ssh_user"), "bob")


if __name__ == "__main__":
    unittest.main()
