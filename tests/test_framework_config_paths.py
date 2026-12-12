#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""``common/framework_config.py`` 关键路径测试。

覆盖四类用户可见行为：

1. 加载语义：缺文件 / 空文件 / 非字典 / 非法 YAML / 不可读文件时的
   降级与中文告警文案；默认值深合并顺序（文件只覆盖显式键）。
2. 环境变量覆盖：``XHM_<SECTION>_<KEY>`` 的优先级，bool/int/float/list/dict
   的字符串转换，非法值回退原值并告警。
3. ``get()`` 拷贝语义：返回值（含嵌套节/列表）修改不污染缓存；缺 key 的
   默认值；非字典节的降级。
4. 敏感键：占位符严格解析（缺变量抛 ``ConfigParseError``）、整节子树
   严格解析、脱敏与键名判定。

所有文件读取走 tempfile 夹具并清理，环境变量用 ``mock.patch.dict`` 隔离，
不依赖本机 ``framework.yaml`` 与进程环境。
"""

import contextlib
import copy
import io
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
from common.exceptions import ConfigParseError


class _ConfigFileMixin(unittest.TestCase):
    """提供独立临时配置文件与缓存隔离。"""

    def setUp(self):
        self._saved_cache = framework_config._cache
        framework_config._cache = None
        self._work = tempfile.mkdtemp(prefix="xhm_fwcfg_")
        self.addCleanup(shutil.rmtree, self._work, True)
        self.path = os.path.join(self._work, "framework.yaml")

    def tearDown(self):
        framework_config._cache = self._saved_cache

    def _write(self, content):
        with open(self.path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)

    def _load(self, env=None, stderr=None):
        """在当前临时配置文件下加载一份全新配置。"""
        framework_config._cache = None
        sink = stderr if stderr is not None else io.StringIO()
        with (
            mock.patch.object(framework_config, "_CONFIG_FILE", self.path),
            mock.patch.dict(os.environ, env or {}, clear=True),
            contextlib.redirect_stderr(sink),
        ):
            config = framework_config.load_config()
        return config, sink.getvalue()


class LoadFallbackTest(_ConfigFileMixin):
    """缺文件/空文件/坏内容的降级与告警。"""

    def test_missing_file_falls_back_to_defaults_with_warning(self):
        self.path = os.path.join(self._work, "absent.yaml")
        config, err = self._load()
        self.assertEqual(config["defaults"]["ssh_user"], "wasadmin")
        self.assertEqual(config["network"]["default_subnet"], "10.108.232.")
        self.assertIn("框架配置加载警告", err)
        self.assertIn("配置文件不存在: {}".format(self.path), err)

    def test_empty_file_uses_defaults_without_warning(self):
        self._write("")
        config, err = self._load()
        self.assertEqual(config["defaults"]["ssh_timeout"], 60)
        self.assertEqual(err, "")

    def test_non_dict_yaml_is_rejected_with_message(self):
        self._write("- one\n- two\n")
        config, err = self._load()
        self.assertIn("framework.yaml 内容不是有效的字典格式", err)
        self.assertEqual(config["defaults"]["ssh_user"], "wasadmin")

    def test_malformed_yaml_reports_parse_failure(self):
        self._write("defaults: [unclosed\n")
        config, err = self._load()
        self.assertIn("YAML 解析失败:", err)
        self.assertEqual(config["defaults"]["ssh_user"], "wasadmin")

    def test_directory_as_config_file_reports_read_failure(self):
        self.path = self._work  # open(目录) 抛 IsADirectoryError(OSError)
        config, err = self._load()
        self.assertIn("framework.yaml 读取失败:", err)
        self.assertEqual(config["defaults"]["ssh_user"], "wasadmin")

    def test_undecodable_file_reports_read_failure(self):
        with open(self.path, "wb") as handle:
            handle.write(b"\xff\xfe\xfa\x00")
        config, err = self._load()
        self.assertIn("framework.yaml 读取失败:", err)
        self.assertEqual(config["defaults"]["ssh_user"], "wasadmin")


class DeepMergeTest(_ConfigFileMixin):
    """framework.yaml 只覆盖显式键，其余保留内置默认值。"""

    def test_file_merges_over_defaults(self):
        self._write(
            "defaults:\n"
            "  ssh_user: alice\n"
            "  ssh_timeout: 99\n"
            "logging:\n"
            "  fallback_encodings:\n"
            "    - only-utf8\n"
            "inventory:\n"
            "  allow_missing: true\n"
        )
        config, err = self._load()
        self.assertEqual(err, "")
        self.assertEqual(config["defaults"]["ssh_user"], "alice")
        self.assertEqual(config["defaults"]["ssh_timeout"], 99)
        # 未写入的键保留默认值
        self.assertEqual(config["defaults"]["parallel_workers"], 4)
        # 列表是整体替换而非逐项合并
        self.assertEqual(config["logging"]["fallback_encodings"], ["only-utf8"])
        self.assertTrue(config["inventory"]["allow_missing"])
        self.assertEqual(config["network"]["default_subnet"], "10.108.232.")

    def test_env_overrides_yaml(self):
        self._write("defaults:\n  ssh_user: alice\n")
        config, _err = self._load(env={"XHM_DEFAULTS_SSH_USER": "bob"})
        self.assertEqual(config["defaults"]["ssh_user"], "bob")


class EnvCoercionTest(_ConfigFileMixin):
    """环境变量按原始类型转换；非法值回退原值并告警。"""

    def _override(self, values, env):
        with mock.patch.dict(os.environ, env, clear=True):
            return framework_config._env_override(copy.deepcopy(values))

    def test_bool_true_and_false(self):
        base = {"inventory": {"allow_missing": False}}
        self.assertIs(
            self._override(base, {"XHM_INVENTORY_ALLOW_MISSING": "yes"})["inventory"][
                "allow_missing"
            ],
            True,
        )
        self.assertIs(
            self._override(base, {"XHM_INVENTORY_ALLOW_MISSING": "off"})["inventory"][
                "allow_missing"
            ],
            False,
        )

    def test_bool_invalid_keeps_original_and_warns(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = self._override(
                {"inventory": {"allow_missing": True}}, {"XHM_INVENTORY_ALLOW_MISSING": "maybe"}
            )
        self.assertIs(result["inventory"]["allow_missing"], True)
        self.assertIn("XHM_INVENTORY_ALLOW_MISSING", err.getvalue())
        self.assertIn("值无法解析（maybe），已忽略", err.getvalue())

    def test_int_conversion_and_invalid_fallback(self):
        base = {"defaults": {"ssh_timeout": 60}}
        self.assertEqual(
            self._override(base, {"XHM_DEFAULTS_SSH_TIMEOUT": "120"})["defaults"]["ssh_timeout"],
            120,
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = self._override(base, {"XHM_DEFAULTS_SSH_TIMEOUT": "abc"})
        self.assertEqual(result["defaults"]["ssh_timeout"], 60)
        self.assertIn("值无法解析（abc），已忽略", err.getvalue())

    def test_float_conversion_and_invalid_fallback(self):
        base = {"calc": {"ratio": 1.5}}
        self.assertEqual(self._override(base, {"XHM_CALC_RATIO": "2.5"})["calc"]["ratio"], 2.5)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = self._override(base, {"XHM_CALC_RATIO": "x"})
        self.assertEqual(result["calc"]["ratio"], 1.5)
        self.assertIn("XHM_CALC_RATIO", err.getvalue())

    def test_list_conversion_trims_empty_items(self):
        base = {"sql": {"mysql_paths": ["mysql"]}}
        result = self._override(base, {"XHM_SQL_MYSQL_PATHS": "/a, b, , /c"})
        self.assertEqual(result["sql"]["mysql_paths"], ["/a", "b", "/c"])
        empty = self._override(base, {"XHM_SQL_MYSQL_PATHS": "  "})
        self.assertEqual(empty["sql"]["mysql_paths"], [])

    def test_dict_conversion_requires_json_object(self):
        base = {"redis": {"ip_map": {"1": "redisa1"}}}
        good = self._override(base, {"XHM_REDIS_IP_MAP": '{"3": "redisc1"}'})
        self.assertEqual(good["redis"]["ip_map"], {"3": "redisc1"})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            bad = self._override(base, {"XHM_REDIS_IP_MAP": "{not-json"})
        self.assertEqual(bad["redis"]["ip_map"], {"1": "redisa1"})
        self.assertIn("XHM_REDIS_IP_MAP", err.getvalue())
        err2 = io.StringIO()
        with contextlib.redirect_stderr(err2):
            not_object = self._override(base, {"XHM_REDIS_IP_MAP": "[1, 2]"})
        self.assertEqual(not_object["redis"]["ip_map"], {"1": "redisa1"})
        self.assertIn("值无法解析（[1, 2]），已忽略", err2.getvalue())

    def test_plain_string_value_is_taken_verbatim(self):
        base = {"clickhouse": {"default_host": "localhost"}}
        result = self._override(base, {"XHM_CLICKHOUSE_DEFAULT_HOST": "db-a"})
        self.assertEqual(result["clickhouse"]["default_host"], "db-a")

    def test_non_dict_section_is_left_untouched(self):
        result = self._override({"scalar": "keep", "rows": [1, 2]}, {})
        self.assertEqual(result, {"scalar": "keep", "rows": [1, 2]})

    def test_unknown_env_is_ignored(self):
        result = self._override(
            {"defaults": {"ssh_user": "wasadmin"}}, {"XHM_DEFAULTS_UNKNOWN": "x"}
        )
        self.assertEqual(result, {"defaults": {"ssh_user": "wasadmin"}})


class GetSemanticsTest(unittest.TestCase):
    """get() 的拷贝隔离、默认值与非字典节降级。"""

    def setUp(self):
        self._saved_cache = framework_config._cache
        framework_config._cache = {
            "defaults": {"ssh_user": "u", "parallel_workers": 4},
            "monitor": {"services": {"jar": {"prefix": "jar"}}},
            "logging": {"fallback_encodings": ["utf-8", "gbk"]},
            "scalar_section": 5,
        }

    def tearDown(self):
        framework_config._cache = self._saved_cache

    def test_section_and_nested_containers_are_distinct_objects(self):
        monitor = framework_config.get("monitor")
        self.assertIsNot(monitor, framework_config._cache["monitor"])
        self.assertIsNot(monitor["services"], framework_config._cache["monitor"]["services"])
        monitor["services"]["jar"]["prefix"] = "MUTATED"
        self.assertEqual(framework_config._cache["monitor"]["services"]["jar"]["prefix"], "jar")

    def test_list_value_mutation_does_not_touch_cache(self):
        encodings = framework_config.get("logging", "fallback_encodings")
        self.assertIsNot(encodings, framework_config._cache["logging"]["fallback_encodings"])
        encodings.append("mutated")
        self.assertEqual(framework_config.get("logging", "fallback_encodings"), ["utf-8", "gbk"])

    def test_each_absent_section_call_returns_fresh_dict(self):
        first = framework_config.get("absent")
        second = framework_config.get("absent")
        self.assertEqual(first, {})
        self.assertIsNot(first, second)

    def test_non_dict_section_returns_default(self):
        self.assertIsNone(framework_config.get("scalar_section"))
        self.assertEqual(framework_config.get("scalar_section", default="fallback"), "fallback")
        self.assertEqual(framework_config.get("scalar_section", "key", 7), 7)

    def test_missing_key_returns_default(self):
        self.assertEqual(framework_config.get("defaults", "missing", 7), 7)
        self.assertIsNone(framework_config.get("defaults", "missing"))

    def test_convenience_accessors(self):
        self.assertEqual(framework_config.get_ssh_user(), "u")
        self.assertEqual(framework_config.get_encodings(), ["utf-8", "gbk"])
        self.assertEqual(framework_config.get_services(), {"jar": {"prefix": "jar"}})
        self.assertIn("defaults", framework_config.default_section_names())
        self.assertEqual(
            framework_config.default_section_names(),
            sorted(framework_config.default_section_names()),
        )


class SensitiveKeyTest(unittest.TestCase):
    """敏感键判定（分词/后缀/复合前缀 + 黑名单）。"""

    def test_exact_and_token_matches(self):
        # 分词命中（按非字母数字切分）与精确命中
        for key in ("password", "db_password", "refresh_token", "api_key", "PASSWORD", "pwd"):
            self.assertTrue(framework_config.is_sensitive_key(key), key)

    def test_suffix_matches(self):
        for key in ("mysqlpassword", "apikey", "dbpwd", "mysqlpwd", "syspass"):
            self.assertTrue(framework_config.is_sensitive_key(key), key)

    def test_known_false_positives_stay_public(self):
        for key in ("tokenizer", "bypass", "compass", "surpass", "passenger", "hostname"):
            self.assertFalse(framework_config.is_sensitive_key(key), key)

    def test_redact_masks_nested_dict_and_list(self):
        payload = {
            "user": "hsh",
            "password": "secret",
            "nested": {"token": "abc"},
            "items": [{"secret": "s"}, "plain"],
        }
        redacted = framework_config.redact_config(payload)
        self.assertEqual(redacted["user"], "hsh")
        self.assertEqual(redacted["password"], "***")
        self.assertEqual(redacted["nested"]["token"], "***")
        self.assertEqual(redacted["items"][0]["secret"], "***")
        self.assertEqual(redacted["items"][1], "plain")
        # 原对象不被修改
        self.assertEqual(payload["password"], "secret")


class PlaceholderResolutionTest(unittest.TestCase):
    """占位符宽松/严格解析与敏感整节子树。"""

    def setUp(self):
        self._saved_cache = framework_config._cache
        framework_config._cache = None
        self.addCleanup(setattr, framework_config, "_cache", self._saved_cache)

    def test_public_strict_resolution_raises_for_undefined_vars(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ConfigParseError) as ctx:
                framework_config.resolve_env_placeholder("${A}/${A}/${B}", "task.password")
        message = str(ctx.exception)
        self.assertIn("task.password", message)
        self.assertIn("A, B", message)
        self.assertIn("export A", message)

    def test_public_strict_resolution_replaces_defined_vars(self):
        with mock.patch.dict(os.environ, {"PW": "s3cret"}, clear=True):
            self.assertEqual(framework_config.resolve_env_placeholder("${PW}", "cfg"), "s3cret")

    def test_loose_resolution_keeps_undefined_placeholder(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                framework_config._resolve_env_placeholder("${UNDEF}/x", "cfg", strict=False),
                "${UNDEF}/x",
            )

    def test_recursive_resolution_walks_nested_lists_and_dicts(self):
        config = {
            "a": {
                "b": ["${ONE}/bin", ["${TWO}/nested"], {"c": "${ONE}/z"}],
                "plain": "keep",
            }
        }
        with mock.patch.dict(os.environ, {"ONE": "/opt", "TWO": "/usr"}, clear=True):
            resolved = framework_config._resolve_config_placeholders(config)
        self.assertEqual(resolved["a"]["b"][0], "/opt/bin")
        self.assertEqual(resolved["a"]["b"][1], ["/usr/nested"])
        self.assertEqual(resolved["a"]["b"][2], {"c": "/opt/z"})
        self.assertEqual(resolved["a"]["plain"], "keep")

    def test_get_sensitive_key_raises_when_env_missing(self):
        framework_config._cache = {"sec": {"password": "${XHM_TEST_MISSING_PW}"}}
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ConfigParseError) as ctx:
                framework_config.get("sec", "password")
        self.assertIn("sec.password", str(ctx.exception))
        self.assertIn("XHM_TEST_MISSING_PW", str(ctx.exception))

    def test_get_sensitive_key_resolves_when_env_present(self):
        framework_config._cache = {"sec": {"password": "${PW}"}}
        with mock.patch.dict(os.environ, {"PW": "s3cret"}, clear=True):
            self.assertEqual(framework_config.get("sec", "password"), "s3cret")

    def test_get_non_sensitive_key_keeps_placeholder_literal(self):
        framework_config._cache = {"sec": {"host": "${UNDEFINED_HOST}"}}
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(framework_config.get("sec", "host"), "${UNDEFINED_HOST}")

    def test_get_whole_section_strictly_resolves_sensitive_children(self):
        framework_config._cache = {"sec": {"nested": {"password": "${XHM_TEST_MISSING_PW}"}}}
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ConfigParseError):
                framework_config.get("sec")

    def test_get_whole_section_resolves_sensitive_values_in_lists(self):
        framework_config._cache = {"sec": {"items": [{"password": "${PW}"}, "plain"]}}
        with mock.patch.dict(os.environ, {"PW": "s3cret"}, clear=True):
            self.assertEqual(
                framework_config.get("sec"), {"items": [{"password": "s3cret"}, "plain"]}
            )


if __name__ == "__main__":
    unittest.main()
