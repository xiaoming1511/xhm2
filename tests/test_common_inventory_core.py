# -*- coding: utf-8 -*-
"""清单核心路径测试：helpers / host_target / parser / inventory_utils。

覆盖清单解析、范围展开、别名/组/IP 解析、缓存与降级路径。所有文件读
写都在临时目录内，不依赖本机清单。
"""

import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import host_target, inventory_helpers, inventory_parser, inventory_utils


class InventoryHelpersTest(unittest.TestCase):
    def test_expand_group_hosts_prefers_ansible_host(self):
        items = [
            {"name": "h1", "ansible_host": "10.0.0.1"},
            {"name": "h2", "ansible_host": ""},
            {"name": "", "ansible_host": ""},
        ]
        self.assertEqual(inventory_helpers.expand_group_hosts(items), ["10.0.0.1", "h2"])

    def test_is_app_host_respects_membership_and_enabled(self):
        names = {"h1", "h2"}
        self.assertTrue(inventory_helpers.is_app_host("h1", {}, names))
        self.assertFalse(inventory_helpers.is_app_host("h1", {"h1": False}, names))
        self.assertFalse(inventory_helpers.is_app_host("h3", {}, names))

    def test_app_service_prefixes_from_registry(self):
        services = {
            "jar": {"strategy": "service_port_map", "prefix": None},
            "web": {"strategy": "service_port_map", "prefix": "webapp"},
            "db": {"strategy": "process"},
            "broken": "not-a-dict",
        }
        with mock.patch("common.framework_config.get_services", return_value=services):
            self.assertEqual(inventory_helpers.app_service_prefixes(), ["jar", "webapp"])

    def test_app_service_prefixes_falls_back_to_jar(self):
        with mock.patch("common.framework_config.get_services", return_value={}):
            self.assertEqual(inventory_helpers.app_service_prefixes(), ["jar"])

    def test_app_service_prefixes_warns_on_read_failure(self):
        out = io.StringIO()
        with (
            mock.patch("common.framework_config.get_services", side_effect=OSError("no config")),
            redirect_stderr(out),
        ):
            self.assertEqual(inventory_helpers.app_service_prefixes(), ["jar"])
        self.assertIn("读取 monitor.services 失败", out.getvalue())

    def test_collect_app_host_names_matches_prefix(self):
        groups = {
            "jar_a": [{"name": "h1"}, {"name": ""}],
            "webapp_a": [{"name": "h2"}],
            "other": [{"name": "h3"}],
        }
        self.assertEqual(
            inventory_helpers.collect_app_host_names(groups, ["jar", "webapp"]), {"h1", "h2"}
        )

    def test_build_legacy_header(self):
        header = inventory_helpers.build_legacy_header(
            {"deploy_base": "/a", "log_base": "/b", "start_script_name": "s.sh"}, "wasadmin"
        )
        self.assertEqual(header["default_user"], "wasadmin")
        self.assertEqual(header["deploy_base"], "/a")
        self.assertEqual(header["log_base"], "/b")
        self.assertEqual(header["start_script_name"], "s.sh")
        self.assertEqual(header["jar_clusters"], {})

    def test_find_host_in_groups_returns_other_address(self):
        groups = {
            "g1": [{"name": "h1", "ansible_host": "1.1.1.1"}],
            "g2": [{"name": "h2", "ansible_host": "2.2.2.2"}],
        }
        self.assertEqual(inventory_helpers.find_host_in_groups("h2", groups), "2.2.2.2")
        # 名字即地址时不返回（调用方按原名处理）
        self.assertIsNone(inventory_helpers.find_host_in_groups("h1", {"g": [{"name": "h1"}]}))
        self.assertIsNone(inventory_helpers.find_host_in_groups("absent", groups))


class HostTargetTest(unittest.TestCase):
    INVENTORY = {
        "hosts_addr_map": {"web1": "10.0.0.1", "web2": "2.2.2.2"},
        "hosts_by_group": {
            "jar_a": [{"name": "web1"}, {"name": "web2"}],
            "single": [{"name": "web1"}],
            "empty": [],
        },
        "hosts": ["web1", "web2", "barehost"],
    }

    def _resolve(self, token, inventory=None, ips=None):
        with (
            mock.patch.object(
                host_target, "get_raw_inventory", return_value=inventory or self.INVENTORY
            ),
            mock.patch.object(host_target, "parse_ips", side_effect=ips or (lambda text: [text])),
        ):
            return host_target.resolve_host_target(token)

    def test_empty_token_raises(self):
        with self.assertRaises(ValueError):
            self._resolve("   ")

    def test_alias_returns_alias_and_address(self):
        self.assertEqual(self._resolve("web1"), ("web1", "10.0.0.1"))

    def test_bare_host_returned_as_is(self):
        self.assertEqual(self._resolve("barehost"), ("barehost", "barehost"))

    def test_single_group_resolves(self):
        self.assertEqual(self._resolve("single"), ("web1", "10.0.0.1"))

    def test_multi_host_group_raises(self):
        with self.assertRaises(ValueError) as ctx:
            self._resolve("jar_a")
        self.assertIn("2 台主机", str(ctx.exception))

    def test_ip_reverse_lookup(self):
        self.assertEqual(self._resolve("2.2.2.2"), ("web2", "2.2.2.2"))

    def test_ip_that_is_inventory_name_allowed(self):
        inventory = dict(self.INVENTORY, hosts=["10.9.9.9"])
        self.assertEqual(self._resolve("10.9.9.9", inventory=inventory), ("10.9.9.9", "10.9.9.9"))

    def test_unresolvable_ip_raises(self):
        with self.assertRaises(ValueError) as ctx:
            self._resolve("10.9.9.9")
        self.assertIn("反查不到别名", str(ctx.exception))

    def test_multiple_ips_raise(self):
        with self.assertRaises(ValueError):
            self._resolve("1.1.1.1", ips=lambda text: ["1.1.1.1", "2.2.2.2"])

    def test_unparsable_ip_raises(self):
        with self.assertRaises(ValueError):
            self._resolve("nope", ips=lambda text: [])

    def test_normalize_host_token(self):
        self.assertEqual(host_target.normalize_host_token("  "), "")
        with mock.patch.object(host_target, "get_raw_inventory", return_value=self.INVENTORY):
            self.assertEqual(host_target.normalize_host_token("web1"), "web1")
            self.assertEqual(host_target.normalize_host_token("jar_a"), "jar_a")
        with (
            mock.patch.object(host_target, "get_raw_inventory", return_value=self.INVENTORY),
            mock.patch.object(host_target, "parse_ips", side_effect=ValueError("bad")),
        ):
            self.assertEqual(host_target.normalize_host_token("x y"), "x y")

    def test_normalize_host_token_resolves_multiple_ips(self):
        with (
            mock.patch.object(host_target, "get_raw_inventory", return_value=self.INVENTORY),
            mock.patch.object(host_target, "parse_ips", return_value=["2.2.2.2", "9.9.9.9"]),
        ):
            self.assertEqual(host_target.normalize_host_token("2.2.2.2,9.9.9.9"), "web2,9.9.9.9")

    def test_normalize_host_token_passes_through_broadcast_and_unresolvable(self):
        """广播/本地/通配符/不可解析 token 必须原样透传，不能被改写成空串或主机名。"""
        with (
            mock.patch.object(host_target, "get_raw_inventory", return_value=self.INVENTORY),
            mock.patch.object(host_target, "parse_ips", return_value=[]),
        ):
            for token in ("all", "ALL", "local", "*", "jar*", "jar?", "a,b"):
                with self.subTest(token=token):
                    self.assertEqual(host_target.normalize_host_token(token), token)

    def test_normalize_host_token_broadcast_skips_ip_resolution(self):
        """广播目标不进入 IP 解析：即使 parse_ips 能解析出主机也不能改写。"""
        with (
            mock.patch.object(host_target, "get_raw_inventory", return_value=self.INVENTORY),
            mock.patch.object(
                host_target, "parse_ips", side_effect=AssertionError("broadcast 不应走 IP 解析")
            ),
        ):
            for token in ("all", "ALL", "local", "*", "jar*", "jar?"):
                with self.subTest(token=token):
                    self.assertEqual(host_target.normalize_host_token(token), token)

    def test_normalize_host_token_keeps_range_syntax(self):
        """jara[1:3] 是本项目的范围语法，必须交给 parse_ips 展开，不能当通配符拦掉。"""
        with (
            mock.patch.object(host_target, "get_raw_inventory", return_value=self.INVENTORY),
            mock.patch.object(
                host_target, "parse_ips", return_value=["jara1", "jara2", "jara3"]
            ) as parse_mock,
        ):
            self.assertEqual(host_target.normalize_host_token("jara[1:3]"), "jara1,jara2,jara3")
        parse_mock.assert_called_once()

    def test_normalize_host_token_keeps_broadcast_in_comma_list(self):
        """逗号列表里含广播/本地/通配符时整串透传，不能只留下可解析的那一段。"""
        with (
            mock.patch.object(host_target, "get_raw_inventory", return_value=self.INVENTORY),
            mock.patch.object(host_target, "parse_ips", return_value=["web1"]),
        ):
            for token in ("all,web1", "web1,all", "local,web1", "all,*,web1"):
                with self.subTest(token=token):
                    self.assertEqual(host_target.normalize_host_token(token), token)


class InventoryParserTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_inv_parser_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def _write(self, name, text):
        path = os.path.join(self.work, name)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        return path

    def test_small_parsers(self):
        self.assertEqual(inventory_parser.parse_group_header("[jar_a]"), "jar_a")
        self.assertIsNone(inventory_parser.parse_group_header("jar_a"))
        self.assertEqual(
            inventory_parser.parse_host_entry(["h", "ansible_host=1.1.1.1"]), ("h", "1.1.1.1")
        )
        self.assertEqual(inventory_parser.parse_host_entry(["h"]), ("h", "h"))
        self.assertEqual(inventory_parser.split_group_name("jar_a"), ("jar_a", "hosts"))
        self.assertEqual(inventory_parser.split_group_name("jar:children"), ("jar", "children"))

    def test_expand_host_pattern(self):
        self.assertEqual(
            inventory_parser.expand_host_pattern("jara[1:3]"), ["jara1", "jara2", "jara3"]
        )
        self.assertEqual(inventory_parser.expand_host_pattern("jara[09:10]"), ["jara09", "jara10"])
        self.assertEqual(
            inventory_parser.expand_host_pattern("jara[3:1]"), ["jara3", "jara2", "jara1"]
        )
        self.assertEqual(inventory_parser.expand_host_pattern("plain"), ["plain"])
        with self.assertRaises(ValueError):
            inventory_parser.expand_host_pattern("jara[1:20000]")

    def test_dedupe_hosts(self):
        hosts = [{"name": "a"}, {"name": "a"}, {"name": "b"}]
        self.assertEqual(inventory_parser.dedupe_hosts(hosts), [{"name": "a"}, {"name": "b"}])

    def test_read_ini_sections_with_children_and_ranges(self):
        path = self._write(
            "hosts.ini",
            "[jar_a]\n"
            "# comment\n"
            "h1 ansible_host=1.1.1.1\n"
            "h2\n"
            "[jar_a:children]\n"
            "jar_b\n"
            "[jar_b]\n"
            "h3 ansible_host=3.3.3.3\n",
        )
        direct, children, addr = inventory_parser.read_inventory_sections(path)
        self.assertEqual(len(direct["jar_a"]), 2)
        self.assertEqual(children["jar_a"], ["jar_b"])
        self.assertEqual(addr["h1"], "1.1.1.1")

    def test_resolve_groups_diamond_dedupe(self):
        direct = {"a": [{"name": "h1", "ansible_host": "1.1.1.1"}]}
        children = {"root": ["a", "b"], "b": ["a"]}
        resolved = inventory_parser.resolve_inventory_groups(direct, children, {})
        self.assertEqual(resolved["root"], [{"name": "h1", "ansible_host": "1.1.1.1"}])
        self.assertEqual(resolved["a"], [{"name": "h1", "ansible_host": "1.1.1.1"}])

    def test_resolve_inventory_file_selection(self):
        self.assertEqual(
            inventory_parser.resolve_inventory_file(self.work),
            os.path.join(self.work, "hosts.yml"),
        )
        self._write("hosts.yaml", "all: {}\n")
        self.assertTrue(inventory_parser.resolve_inventory_file(self.work).endswith("hosts.yaml"))

    def test_format_registry_validation(self):
        with self.assertRaises(ValueError):
            inventory_parser.register_inventory_format(
                "",
                match=lambda p: True,
                read_sections=lambda p: ({}, {}, {}),
                read_enabled=lambda p: {},
            )
        with self.assertRaises(ValueError):
            inventory_parser.register_inventory_format(
                "yaml",
                match=lambda p: True,
                read_sections=lambda p: ({}, {}, {}),
                read_enabled=lambda p: {},
            )
        name = "test-format"
        inventory_parser.register_inventory_format(
            name,
            match=lambda p: True,
            read_sections=lambda p: ({}, {}, {}),
            read_enabled=lambda p: {},
            replace=True,
        )
        self.addCleanup(inventory_parser._FORMATS.pop, name, None)
        self.assertIn(name, inventory_parser.available_inventory_formats())
        self.assertEqual(inventory_parser.detect_inventory_format("hosts.yml"), "yaml")
        self.assertEqual(inventory_parser.detect_inventory_format("hosts.ini"), "ini")
        self.assertEqual(inventory_parser.detect_inventory_format("x.YAML"), "yaml")
        self.assertEqual(inventory_parser.detect_inventory_format("x.ini"), "ini")

    def test_yaml_inventory_parsing(self):
        path = self._write(
            "hosts.yml",
            "all:\n"
            "  children:\n"
            "    jar_a:\n"
            "      vars:\n"
            "        ansible_host: 5.5.5.5\n"
            "        enabled: false\n"
            "      hosts:\n"
            "        h1:\n"
            "          enabled: true\n"
            "        jara[1:2]:\n"
            "          ansible_host: 6.6.6.6\n",
        )
        direct, _children, addr = inventory_parser.read_inventory_sections_yaml(path)
        self.assertEqual([h["name"] for h in direct["jar_a"]], ["h1", "jara1", "jara2"])
        self.assertEqual(addr["jara1"], "6.6.6.6")
        flags = inventory_parser.read_enabled_flags(path)
        self.assertTrue(flags["h1"])
        self.assertFalse(flags["jara1"])

    def test_as_bool(self):
        self.assertFalse(inventory_parser._as_bool(None))
        self.assertTrue(inventory_parser._as_bool(True))
        self.assertFalse(inventory_parser._as_bool("off"))
        self.assertTrue(inventory_parser._as_bool("yes"))

    def test_enabled_flags_ini(self):
        path = self._write("hosts.ini", "[g]\nh1 enabled=false\nh2\n")
        self.assertEqual(inventory_parser.read_enabled_flags(path), {"h1": False, "h2": True})
        self.assertEqual(inventory_parser.read_enabled_flags(os.path.join(self.work, "no.ini")), {})

    def test_load_inventory_file_degradation(self):
        self.assertEqual(inventory_parser.load_inventory_file("/no/such/hosts.yml"), ({}, [], {}))
        bad = self._write("bad.yml", "all: [unclosed\n")
        warnings = []
        self.assertEqual(
            inventory_parser.load_inventory_file(bad, warn=warnings.append), ({}, [], {})
        )
        self.assertTrue(warnings and "读取失败" in warnings[0])
        self.assertEqual(inventory_parser.load_inventory_file(bad), ({}, [], {}))

    def test_load_inventory_file_success_dedupes(self):
        path = self._write(
            "hosts.yml",
            "all:\n  children:\n    g:\n      hosts:\n        h1:\n          ansible_host: 1.1.1.1\n",
        )
        _groups, hosts, addr = inventory_parser.load_inventory_file(path)
        self.assertEqual(hosts, ["h1"])
        self.assertEqual(addr, {"h1": "1.1.1.1"})


_INV_GLOBALS = (
    "ANSIBLE_INVENTORY_BASE",
    "ANSIBLE_INVENTORY_FILE",
    "ANSIBLE_GROUP_VARS_DIR",
    "ANSIBLE_HOST_VARS_DIR",
    "ANSIBLE_ALL_GROUP_VARS_FILE",
    "ANSIBLE_JAR_GROUP_VARS_FILE",
    "ANSIBLE_LOG_GROUP_VARS_FILE",
    "DEFAULT_USER",
    "DEFAULT_SUBNET",
    "DEFAULT_TEXT_ENCODINGS",
)


class InventoryUtilsTest(unittest.TestCase):
    def setUp(self):
        inventory_utils.clear_config_cache()
        self._saved = {name: getattr(inventory_utils, name) for name in _INV_GLOBALS}
        self.work = tempfile.mkdtemp(prefix="xhm_test_inv_utils_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(inventory_utils, name, value)
        inventory_utils.clear_config_cache()

    def _layout(self):
        base = os.path.join(self.work, "inventory")
        os.makedirs(os.path.join(base, "group_vars"))
        os.makedirs(os.path.join(base, "host_vars"))
        with open(os.path.join(base, "hosts.yml"), "w", encoding="utf-8") as handle:
            handle.write(
                "all:\n"
                "  children:\n"
                "    jar_a:\n"
                "      hosts:\n"
                "        h1:\n"
                "          ansible_host: 1.1.1.1\n"
                "        h2:\n"
                "          ansible_host: 2.2.2.2\n"
                "    role_web:\n"
                "      hosts:\n"
                "        h1:\n"
                "          ansible_host: 1.1.1.1\n"
            )
        with open(os.path.join(base, "group_vars", "jar.yml"), "w", encoding="utf-8") as handle:
            handle.write("deploy_base: /app\nlog_base: /log\nstart_script_name: s.sh\n")
        with open(
            os.path.join(base, "group_vars", "role_web.yml"), "w", encoding="utf-8"
        ) as handle:
            handle.write(
                "apps_base:\n"
                "  - {name: api, port: 8080}\n"
                "  - {name: api, port: 8081}\n"
                "  - {name: api, port: 8081}\n"
                "  - {name: worker, port: ~}\n"
            )
        with open(os.path.join(base, "host_vars", "h1.yml"), "w", encoding="utf-8") as handle:
            handle.write("ansible_host: 1.1.1.1\napps_extra:\n  - {name: extra, port: 9999}\n")
        return base

    def _patch_paths(self, base):
        return mock.patch.multiple(
            inventory_utils,
            ANSIBLE_INVENTORY_BASE=base,
            ANSIBLE_INVENTORY_FILE=os.path.join(base, "hosts.yml"),
            ANSIBLE_GROUP_VARS_DIR=os.path.join(base, "group_vars"),
            ANSIBLE_HOST_VARS_DIR=os.path.join(base, "host_vars"),
            ANSIBLE_ALL_GROUP_VARS_FILE=os.path.join(base, "group_vars", "all.yml"),
            ANSIBLE_JAR_GROUP_VARS_FILE=os.path.join(base, "group_vars", "jar.yml"),
            ANSIBLE_LOG_GROUP_VARS_FILE=os.path.join(base, "group_vars", "log.yml"),
        )

    def test_yaml_load(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(inventory_utils._yaml_load("/no/such.yml"), {})
        self.assertIn("YAML 文件不存在", out.getvalue())
        bad = os.path.join(self.work, "bad.yml")
        with open(bad, "w", encoding="utf-8") as handle:
            handle.write("a: [unclosed\n")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(inventory_utils._yaml_load(bad), {})
        self.assertIn("YAML 解析失败", out.getvalue())
        good = os.path.join(self.work, "good.yml")
        with open(good, "w", encoding="utf-8") as handle:
            handle.write("a: 1\n")
        self.assertEqual(inventory_utils._yaml_load(good), {"a": 1})

    def test_small_parsers(self):
        self.assertEqual(inventory_utils._parse_group_header("[a]"), "a")
        self.assertIsNone(inventory_utils._parse_group_header("a"))
        self.assertEqual(
            inventory_utils._parse_host_entry(["h", "ansible_host=1.1.1.1", "enabled=false"]),
            ("h", "1.1.1.1", False),
        )
        # 既非 ansible_host 也非 enabled 的附加项不改变解析结果。
        self.assertEqual(
            inventory_utils._parse_host_entry(
                ["h", "ansible_host=1.1.1.1", "role=web", "enabled=false"]
            ),
            ("h", "1.1.1.1", False),
        )
        self.assertEqual(inventory_utils._parse_host_entry(["h"]), ("h", "h", True))

    def test_load_aliases_with_explicit_file_bypasses_cache(self):
        """显式传入清单路径时不读也不写全局缓存，结果按该文件解析。"""
        base = self._layout()
        path = os.path.join(base, "hosts.yml")
        stale = {"cached": ["stale"]}
        inventory_utils._aliases_cache = stale
        with self._patch_paths(base):
            aliases = inventory_utils.load_ansible_aliases(path)
        self.assertEqual(aliases["jar_a"], ["h1", "h2"])
        self.assertEqual(inventory_utils._aliases_cache, stale)

    def test_raw_inventory_and_monitoring_config(self):
        base = self._layout()
        with self._patch_paths(base):
            raw = inventory_utils.get_raw_inventory()
            self.assertEqual(raw["hosts"], ["h1", "h2"])
            self.assertEqual(raw["hosts_addr_map"]["h2"], "2.2.2.2")
            self.assertIn("h1", raw["host_vars"])
            self.assertEqual(raw["group_vars"]["jar"]["deploy_base"], "/app")

            aliases = inventory_utils.load_ansible_aliases()
            self.assertEqual(aliases["jar_a"], ["h1", "h2"])
            # 第二次命中缓存，内容保持一致
            self.assertEqual(inventory_utils.load_ansible_aliases()["jar_a"], ["h1", "h2"])

            config = inventory_utils.get_monitoring_config()
            self.assertEqual(config["default_user"], inventory_utils.DEFAULT_USER)
            self.assertEqual(
                config["jar_clusters"]["1.1.1.1"]["service_port_map"]["api"], [8080, 8081]
            )
            self.assertEqual(config["jar_clusters"]["1.1.1.1"]["service_port_map"]["extra"], 9999)
            self.assertIn("group_vars_log", config)

            self.assertEqual(inventory_utils.expand_target_hosts("h1"), ["1.1.1.1"])
            self.assertEqual(inventory_utils.expand_target_hosts("jar_a"), ["1.1.1.1", "2.2.2.2"])
            self.assertEqual(inventory_utils.expand_target_hosts("unknown"), ["unknown"])

    def test_missing_inventory_degrades(self):
        out = io.StringIO()
        with (
            mock.patch.multiple(
                inventory_utils, ANSIBLE_INVENTORY_FILE=os.path.join(self.work, "absent.yml")
            ),
            redirect_stdout(out),
        ):
            raw = inventory_utils.get_raw_inventory()
        self.assertEqual(raw["hosts"], [])
        self.assertIn("未找到 Ansible 清单", out.getvalue())

    def test_empty_groups_warn(self):
        path = os.path.join(self.work, "empty.yml")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("all: {}\n")
        out = io.StringIO()
        with (
            mock.patch.multiple(inventory_utils, ANSIBLE_INVENTORY_FILE=path),
            redirect_stdout(out),
        ):
            raw = inventory_utils.get_raw_inventory()
        self.assertEqual(raw["hosts_by_group"], {})
        self.assertIn("解析出 0 个分组", out.getvalue())

    def test_enabled_read_failure_warns(self):
        path = os.path.join(self.work, "hosts.yml")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("all:\n  children:\n    g:\n      hosts:\n        h:\n")
        out = io.StringIO()
        with (
            mock.patch.multiple(inventory_utils, ANSIBLE_INVENTORY_FILE=path),
            mock.patch("common.inventory_parser.read_enabled_flags", side_effect=OSError("boom")),
            redirect_stdout(out),
        ):
            raw = inventory_utils.get_raw_inventory()
        self.assertEqual(raw["hosts_enabled"], {})
        self.assertIn("enabled flags read failed", out.getvalue())

    def test_discover_role_groups_and_role_apps(self):
        base = self._layout()
        with self._patch_paths(base):
            self.assertEqual(inventory_utils.discover_role_group_names(), ["role_web"])
            apps = inventory_utils._load_role_apps(["role_web"])
        self.assertEqual(apps["role_web"]["api"], [8080, 8081])
        self.assertEqual(apps["role_web"]["worker"], None)

    def test_build_host_roles_and_service_map(self):
        with mock.patch.object(
            inventory_utils,
            "load_ansible_aliases",
            return_value={"role_web": ["h1"], "role_web_a": ["h2"], "x": ["h3"]},
        ):
            host_roles = inventory_utils._build_host_roles(["role_web"])
        self.assertEqual(host_roles["h1"], ["role_web"])
        self.assertEqual(host_roles["h2"], ["role_web"])

        service_map = inventory_utils._build_service_port_map(
            "h1",
            {"h1": ["role_web"]},
            {"role_web": {"api": 8080}},
            {"h1": {"apps_extra": [{"name": "extra", "port": 9}, {"port": 1}]}},
        )
        self.assertEqual(service_map, {"api": 8080, "extra": 9})

    def test_legacy_from_raw(self):
        raw = {
            "group_vars": {"jar": {"deploy_base": "/app"}, "log": {"x": 1}},
            "host_vars": {},
            "hosts": ["h1", "ignored"],
            "hosts_addr_map": {"h1": "1.1.1.1"},
            "hosts_enabled": {"h1": True},
            "hosts_by_group": {"jar_a": [{"name": "h1"}]},
        }
        with (
            mock.patch.object(inventory_utils, "discover_role_group_names", return_value=[]),
            mock.patch.object(inventory_helpers, "app_service_prefixes", return_value=["jar"]),
        ):
            legacy = inventory_utils._build_legacy_from_raw(raw)
        self.assertEqual(legacy["jar_clusters"], {"1.1.1.1": {"service_port_map": {}}})

    def test_is_valid_ip(self):
        self.assertTrue(inventory_utils.is_valid_ip("10.0.0.1"))
        for bad in ("10.0.0", "10.0.0.256", "10.0.0.01", " 10.0.0.1", "＋1.0.0.1", "１0.0.0.1"):
            self.assertFalse(inventory_utils.is_valid_ip(bad), bad)

    def test_host_ip_resolution_helpers(self):
        addr = {"h1": "1.1.1.1"}
        groups = {"g": [{"name": "h2", "ansible_host": "2.2.2.2"}]}
        self.assertEqual(inventory_utils._lookup_host_ip("h1", addr, groups, {}), "1.1.1.1")
        self.assertEqual(inventory_utils._lookup_host_ip("h2", addr, groups, {}), "2.2.2.2")
        self.assertEqual(
            inventory_utils._lookup_host_ip(
                "h3", addr, groups, {"h3": {"ansible_host": "3.3.3.3"}}
            ),
            "3.3.3.3",
        )
        self.assertIsNone(inventory_utils._lookup_host_ip("none", {}, {}, {}))
        self.assertEqual(
            inventory_utils._resolve_host_ip("jara09", {"jara9": "9.9.9.9"}, {}, {}), "9.9.9.9"
        )
        # 去零候选也解析不到时保留原始主机名。
        self.assertEqual(inventory_utils._resolve_host_ip("jara09", {}, {}, {}), "jara09")
        self.assertEqual(inventory_utils._resolve_host_ip("missing", {}, {}, {}), "missing")
        output = []
        inventory_utils._append_alias_hosts(output, ["h1", "none"], addr, {}, {})
        self.assertEqual(output, ["1.1.1.1", "none"])

    def test_resolve_ip_part(self):
        aliases = {"grp": ["h1", "h2"]}
        addr = {"h1": "1.1.1.1", "10.0.0.5": "h5"}
        groups = {}
        base = "10.0.0."
        part = inventory_utils._resolve_ip_part
        self.assertEqual(part("grp", aliases, addr, groups, {}, base), ["1.1.1.1", "h2"])
        self.assertEqual(part("10.0.0.5", aliases, addr, groups, {}, base), ["h5"])
        self.assertEqual(
            part("3-5", aliases, {}, groups, {}, base), ["10.0.0.3", "10.0.0.4", "10.0.0.5"]
        )
        with self.assertRaises(ValueError):
            part("1-100000", aliases, {}, groups, {}, base)
        self.assertEqual(part("7", aliases, {}, groups, {}, base), ["10.0.0.7"])
        self.assertEqual(part("１０", aliases, {}, groups, {}, base), [])
        self.assertEqual(part("8.8.8.8", aliases, {}, groups, {}, base), ["8.8.8.8"])
        self.assertEqual(part("unknown", aliases, {}, groups, {}, base), [])
        with mock.patch("common.inventory_parser.expand_host_pattern", return_value=["x1", "x2"]):
            self.assertEqual(part("x[1:2]", aliases, {}, groups, {}, base), ["x1", "x2"])

    def test_parse_ips(self):
        raw = {
            "hosts_addr_map": {"h1": "1.1.1.1"},
            "hosts_by_group": {},
            "host_vars": {},
        }
        with (
            mock.patch.object(inventory_utils, "get_raw_inventory", return_value=raw),
            mock.patch.object(inventory_utils, "load_ansible_aliases", return_value={}),
            mock.patch.object(inventory_utils, "DEFAULT_SUBNET", "10.0.0."),
        ):
            with self.assertRaises(ValueError):
                inventory_utils.parse_ips(" ")
            self.assertEqual(inventory_utils.parse_ips("h1,1.1.1.1,5"), ["1.1.1.1", "10.0.0.5"])

    def test_refresh_and_sync(self):
        fake_utils = mock.Mock()
        with (
            mock.patch.object(inventory_utils, "_resolve_inventory_base", return_value=self.work),
            mock.patch.object(inventory_utils, "_fc_ssh", return_value="u"),
            mock.patch.object(inventory_utils, "_fc_get", return_value="10.1.1."),
            mock.patch.object(inventory_utils, "_fc_enc", return_value=("utf-8",)),
            mock.patch.dict(sys.modules, {"common.utils": fake_utils}),
        ):
            inventory_utils.refresh_runtime_config()
        self.assertEqual(inventory_utils.DEFAULT_USER, "u")
        self.assertEqual(inventory_utils.DEFAULT_SUBNET, "10.1.1.")
        self.assertEqual(fake_utils.ANSIBLE_INVENTORY_BASE, self.work)

    def test_set_inventory_base_sets_env(self):
        old = os.environ.get("ANSIBLE_INVENTORY_BASE")
        try:
            with mock.patch.object(inventory_utils, "refresh_runtime_config") as refresh:
                inventory_utils.set_inventory_base("/tmp/x")
            self.assertEqual(os.environ["ANSIBLE_INVENTORY_BASE"], "/tmp/x")
            refresh.assert_called_once()
        finally:
            if old is None:
                os.environ.pop("ANSIBLE_INVENTORY_BASE", None)
            else:
                os.environ["ANSIBLE_INVENTORY_BASE"] = old


if __name__ == "__main__":
    unittest.main()
