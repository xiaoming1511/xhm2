# -*- coding: utf-8 -*-
"""清单监控辅助函数的关键路径测试。

覆盖环境服务/进程匹配/端口探测登记表、远程探测脚本拼装与解析、分层配置合并、
配置校验、活跃环境判定与 JAR 主机选择。SSH 全部 mock。
"""

import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import inventory_monitoring as m
from common import inventory_utils


class EnvServiceRegistryTest(unittest.TestCase):
    def tearDown(self):
        m._ENV_SERVICES.pop("keepalived", None)

    def test_register_lookup_and_replace(self):
        m.register_env_service("keepalived", "app_{suffix}")
        self.assertIn("keepalived", m.available_env_services())
        self.assertEqual(m.get_companion_group("keepalived", "b"), "app_b")
        self.assertEqual(m.get_companion_group("nginx", "a"), "jar_a")
        with self.assertRaises(ValueError):
            m.register_env_service("keepalived", "x_{suffix}")
        m.register_env_service("keepalived", "x_{suffix}", replace=True)
        self.assertEqual(m.get_companion_group("keepalived", "c"), "x_c")

    def test_register_rejects_invalid(self):
        with self.assertRaises(ValueError):
            m.register_env_service("")
        with self.assertRaises(ValueError):
            m.register_env_service("bad_name")
        with self.assertRaises(ValueError):
            m.register_env_service("svc", "no-placeholder")

    def test_unknown_service_raises_with_available_list(self):
        with self.assertRaises(ValueError) as ctx:
            m.get_companion_group("nope", "a")
        self.assertIn("已登记: nginx", str(ctx.exception))

    def test_env_group_suffix(self):
        self.assertEqual(m.env_group_suffix("nginx_a"), "a")
        self.assertEqual(m.env_group_suffix("plain"), "plain")
        self.assertEqual(m.env_group_suffix(""), "")


class ProcessMatchRegistryTest(unittest.TestCase):
    def tearDown(self):
        m._PROCESS_MATCH_ARGS.pop("by_user", None)
        m._PROCESS_MATCH_DOCS.pop("by_user", None)

    def test_register_and_resolve(self):
        m.register_process_match("by_user", ("-u",), description="按用户")
        self.assertIn("by_user", m.available_process_matches())
        self.assertEqual(m.process_match_args("by_user"), ("-u",))
        with self.assertRaises(ValueError):
            m.register_process_match("by_user", ("-u",))
        m.register_process_match("by_user", ("-U",), replace=True)
        self.assertEqual(m.process_match_args("by_user"), ("-U",))

    def test_register_rejects_invalid(self):
        with self.assertRaises(ValueError):
            m.register_process_match("", ("-x",))
        with self.assertRaises(ValueError):
            m.register_process_match("has space", ("-x",))
        with self.assertRaises(ValueError):
            m.register_process_match("empty", ())

    def test_get_process_match_fallback_and_warning(self):
        self.assertEqual(m.get_process_match(None), m.DEFAULT_PROCESS_MATCH)
        self.assertEqual(m.get_process_match("EXACT"), "exact")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(m.get_process_match("unknown"), m.DEFAULT_PROCESS_MATCH)
        self.assertIn("未登记的进程匹配策略", out.getvalue())

    def test_match_marker(self):
        self.assertEqual(m._match_marker("exact"), "E")
        self.assertEqual(m._match_marker("cmdline"), "F")
        self.assertEqual(m._match_marker("other"), "O")


class PortProbeRegistryTest(unittest.TestCase):
    def setUp(self):
        self._saved = list(m._PORT_PROBE_COMMANDS)

    def tearDown(self):
        m._PORT_PROBE_COMMANDS[:] = self._saved

    def test_register_append_prepend_replace(self):
        m.register_port_probe_command("lsof", "lsof -iTCP")
        self.assertEqual(m.available_port_probe_commands()[-1], "lsof")
        m.register_port_probe_command("first", "first-cmd", prepend=True)
        self.assertEqual(m.available_port_probe_commands()[0], "first")
        m.register_port_probe_command("ss", "ss -tulpn", replace=True)
        self.assertIn("ss -tulpn", m._port_probe_chain())

    def test_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            m.register_port_probe_command("", "x")
        with self.assertRaises(ValueError):
            m.register_port_probe_command("a b", "x")
        with self.assertRaises(ValueError):
            m.register_port_probe_command("x", "")
        with self.assertRaises(ValueError):
            m.register_port_probe_command("ss", "x")

    def test_port_probe_chain(self):
        chain = m._port_probe_chain()
        self.assertIn("(ss -lnt 2>/dev/null)", chain)
        self.assertIn(" || ", chain)
        piped = m._port_probe_chain("grep ':80 '")
        self.assertIn("(ss -lnt 2>/dev/null | grep ':80 ')", piped)


class RemoteProbeTest(unittest.TestCase):
    OUTPUT = (
        "@@XHM_PROC@@\n"
        "E\tnginx\t11,22,\n"
        "F\tapp\t\n"
        "@@XHM_PORT@@\n"
        "LISTEN 0 128 0.0.0.0:7010 0.0.0.0:*\n"
        "LISTEN 0 128 [::]:7011 [::]:*\n"
    )

    def test_check_remote_process_empty_and_pids(self):
        self.assertEqual(m.check_remote_process("", "nginx"), (False, []))
        self.assertEqual(m.check_remote_process("h", ""), (False, []))
        with mock.patch(
            "common.utils.run_remote_command", return_value=(True, "123\nabc\n456\n")
        ) as runner:
            self.assertEqual(m.check_remote_process("h", "nginx", user="u"), (True, ["123", "456"]))
        cmd = runner.call_args.args[1]
        self.assertIn("pgrep -f nginx", cmd)

    def test_collect_probe_names(self):
        self.assertEqual(
            m._collect_probe_names(["a", "b"], ["b", "c"], {"c": "exact"}),
            {"exact": ["a", "c"], "cmdline": ["b"]},
        )
        self.assertEqual(m._collect_probe_names([], [], None), {})
        # matches 里空名称不参与归并。
        self.assertEqual(m._collect_probe_names([], [], {"": "exact"}), {})
        # 同一批次重复名称只入桶一次。
        probes: dict[str, list[str]] = {}
        m._add_probe_names(probes, "exact", ["dup", "dup"])
        self.assertEqual(probes, {"exact": ["dup"]})

    def test_build_probe_script(self):
        script = m._build_probe_script({"exact": ["nginx"], "cmdline": ["app x"]})
        self.assertIn("@@XHM_PROC@@", script)
        self.assertIn("pgrep -x", script)
        self.assertIn("pgrep -f", script)
        self.assertIn("'app x'", script)
        self.assertIn("@@XHM_PORT@@", script)

    def test_parse_output_filters_requested_ports(self):
        result = m._parse_probe_output(self.OUTPUT, {7010, 9999})
        self.assertEqual(result["processes"], {"nginx": ["11", "22"], "app": []})
        self.assertEqual(result["listening"], {7010})

    def test_parse_line_helpers(self):
        result = {"processes": {}, "listening": set()}
        m._parse_proc_line("E\tonly-one", result)
        m._parse_proc_line("E\tnginx\t1,2", result)
        m._parse_port_line("no port here", result)
        m._parse_port_line("LISTEN 0 1 0.0.0.0:80 0.0.0.0:*", result)
        self.assertEqual(
            result, {"processes": {"only-one": [], "nginx": ["1", "2"]}, "listening": {80}}
        )

    def test_batch_probe_host_paths(self):
        with mock.patch("common.utils.run_remote_command", return_value=(False, "")):
            result = m.batch_probe_host("h", fuzzy_names=["a"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["processes"], {})

        with mock.patch("common.utils.run_remote_command", return_value=(True, "no markers")):
            result = m.batch_probe_host("h", fuzzy_names=["a"])
        self.assertFalse(result["ok"])

        with mock.patch(
            "common.utils.run_remote_command", return_value=(True, self.OUTPUT)
        ) as runner:
            result = m.batch_probe_host(
                "h", exact_names=["nginx"], fuzzy_names=["app"], ports=[7010]
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["listening"], {7010})
        self.assertEqual(runner.call_count, 1)

    def test_check_remote_port(self):
        self.assertFalse(m.check_remote_port("h", None))
        with mock.patch("common.utils.run_remote_command", return_value=(True, "LISTEN")):
            self.assertTrue(m.check_remote_port("h", 80))
        with mock.patch("common.utils.run_remote_command", return_value=(True, "")):
            self.assertFalse(m.check_remote_port("h", 80))

    def test_normalize_ports(self):
        self.assertEqual(m.normalize_ports(None), [])
        self.assertEqual(m.normalize_ports([80, "81", "x"]), [80, 81])
        self.assertEqual(m.normalize_ports("80,81,x"), [80, 81])
        self.assertEqual(m.normalize_ports(80), [80])
        self.assertEqual(m.normalize_ports(object()), [])


class LayeredConfigTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_layered_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def test_read_and_layer_group_vars(self):
        with open(os.path.join(self.work, "svc.yml"), "w", encoding="utf-8") as handle:
            handle.write("process_name: p1\nports: 80\n")
        with open(os.path.join(self.work, "grp.yml"), "w", encoding="utf-8") as handle:
            handle.write("ports: 81\n")
        with mock.patch.object(
            inventory_utils,
            "ANSIBLE_GROUP_VARS_DIR",
            self.work,
        ):
            self.assertEqual(m._read_group_vars("missing"), {})
            merged = m._layered_group_cfg("svc", "grp")
        self.assertEqual(merged, {"process_name": "p1", "ports": 81})

    def test_build_layered_service_config(self):
        raw = {
            "group_vars": {"grp": {"process_name": "raw", "ports": "90"}},
            "host_vars": {"h1": {"svc_extra": [{"port": 91}, {"ports": "92,93"}]}},
        }
        with (
            mock.patch("common.inventory_utils.get_raw_inventory", return_value=raw),
            mock.patch.object(
                m,
                "_layered_group_cfg",
                return_value={"process_name": "base", "ports": [80], "process_match": "exact"},
            ),
        ):
            cfg = m.build_layered_service_config("svc", "grp", "h1")
        self.assertEqual(cfg["service"], "svc")
        self.assertEqual(cfg["process_name"], "raw")
        self.assertEqual(cfg["process_match"], "exact")
        self.assertEqual(cfg["ports"], [90, 91, 92, 93])
        self.assertEqual(cfg["host_vars"], raw["host_vars"]["h1"])

    def test_build_layered_service_config_ignores_non_dict_group_vars(self):
        """raw group_vars 不是字典时保持分层配置，不 update 非法值。"""
        raw = {"group_vars": {"grp": ["not", "a", "dict"]}, "host_vars": {}}
        layered = {"process_name": "base", "ports": [80]}
        with (
            mock.patch("common.inventory_utils.get_raw_inventory", return_value=raw),
            mock.patch.object(m, "_layered_group_cfg", return_value=layered),
        ):
            cfg = m.build_layered_service_config("svc", "grp", None)
        self.assertEqual(cfg["process_name"], "base")
        self.assertEqual(cfg["ports"], [80])
        self.assertEqual(cfg["group_vars"], layered)

    def test_merge_extra_ports_noop(self):
        ports = [80]
        m._merge_host_extra_ports({}, "svc", ports)
        self.assertEqual(ports, [80])


class ConfigValidationTest(unittest.TestCase):
    def test_validate_config_shapes(self):
        with mock.patch(
            "common.inventory_utils.get_monitoring_config",
            return_value={"jar_clusters": {"1.1.1.1": {"service_port_map": {}}}},
        ):
            self.assertTrue(m.validate_config())
        self.assertFalse(m.validate_config({}, strict=True))
        self.assertTrue(m.validate_config({}, strict=False))
        self.assertFalse(m.validate_config({"jar_clusters": []}, strict=True))
        self.assertFalse(m.validate_config({"jar_clusters": {"h": {"service_port_map": 1}}}))
        self.assertTrue(m.validate_config({"jar_clusters": {"h": {"service_port_map": {}}}}))

    def test_parse_and_format_datetime(self):
        self.assertEqual(
            m.parse_compact_datetime("202612031230").strftime("%Y-%m-%d %H:%M"), "2026-12-03 12:30"
        )
        self.assertIsNone(m.parse_compact_datetime("bad"))
        self.assertIsNone(m.parse_compact_datetime(object()))
        self.assertEqual(m.format_compact_minute("202612031230"), "2026-12-03 12:30")
        self.assertEqual(m.format_compact_minute("other"), "other")


class ActiveEnvTest(unittest.TestCase):
    def test_check_host_active_batch_paths(self):
        layered = {"process_name": "nginx", "ports": [80], "process_match": "exact"}
        with (
            mock.patch.object(m, "build_layered_service_config", return_value=layered),
            mock.patch.object(
                m,
                "batch_probe_host",
                return_value={"ok": True, "processes": {}, "listening": set()},
            ),
        ):
            self.assertIsNone(m._check_host_active({"name": "h1"}, "nginx_a", True))

        with (
            mock.patch.object(m, "build_layered_service_config", return_value=layered),
            mock.patch.object(
                m,
                "batch_probe_host",
                return_value={"ok": True, "processes": {"nginx": ["1"]}, "listening": {80}},
            ),
        ):
            self.assertEqual(m._check_host_active({"name": "h1"}, "nginx_a", True), "a")
            self.assertEqual(m._check_host_active({"name": "h1"}, "nginx_a", False), "a")

        with (
            mock.patch.object(m, "build_layered_service_config", return_value=layered),
            mock.patch.object(
                m,
                "batch_probe_host",
                return_value={"ok": True, "processes": {"nginx": ["1"]}, "listening": {999}},
            ),
        ):
            self.assertIsNone(m._check_host_active({"name": "h1"}, "nginx_a", True))

    def test_check_host_active_fallback_paths(self):
        layered = {"process_name": "nginx", "ports": [80]}
        with (
            mock.patch.object(m, "build_layered_service_config", return_value=layered),
            mock.patch.object(m, "batch_probe_host", return_value={"ok": False}),
            mock.patch.object(m, "check_remote_process", return_value=(False, [])),
        ):
            self.assertIsNone(m._check_host_active({"name": "h1"}, "nginx_a", True))

        with (
            mock.patch.object(m, "build_layered_service_config", return_value=layered),
            mock.patch.object(m, "batch_probe_host", return_value={"ok": False}),
            mock.patch.object(m, "check_remote_process", return_value=(True, ["1"])),
            mock.patch.object(m, "check_remote_port", return_value=False),
        ):
            self.assertIsNone(m._check_host_active({"name": "h1"}, "nginx_a", True))

        with (
            mock.patch.object(m, "build_layered_service_config", return_value=layered),
            mock.patch.object(m, "batch_probe_host", return_value={"ok": False}),
            mock.patch.object(m, "check_remote_process", return_value=(True, ["1"])),
            mock.patch.object(m, "check_remote_port", return_value=True),
        ):
            self.assertEqual(m._check_host_active({"name": "h1"}, "nginx_a", True), "a")

    def test_check_host_active_fallback_without_port_check(self):
        """逐项回退时 check_ports=False 直接返回后缀，不再探测端口。"""
        layered = {"process_name": "nginx", "ports": [80]}
        with (
            mock.patch.object(m, "build_layered_service_config", return_value=layered),
            mock.patch.object(m, "batch_probe_host", return_value={"ok": False}) as batch,
            mock.patch.object(m, "check_remote_process", return_value=(True, ["1"])),
            mock.patch.object(m, "check_remote_port") as port_check,
        ):
            self.assertEqual(m._check_host_active({"name": "h1"}, "nginx_a", False), "a")
        self.assertEqual(batch.call_args.kwargs["ports"], [])
        port_check.assert_not_called()

    def test_detect_active_env_suffixes(self):
        raw = {
            "hosts_by_group": {
                "nginx_a": [{"name": "h1"}],
                "nginx_b": [{"name": "h2"}],
                "jar_a": [{"name": "h3"}],
            }
        }

        def active(host_item, group, check_ports, service):
            return "a" if group == "nginx_a" else None

        with (
            mock.patch("common.inventory_utils.get_raw_inventory", return_value=raw),
            mock.patch.object(m, "_check_host_active", side_effect=active),
        ):
            self.assertEqual(m.detect_active_env_suffixes(), ["a"])
            self.assertEqual(m.detect_active_env_suffixes(labels=["a", "missing"]), ["a"])
            self.assertEqual(m.detect_active_env_suffixes(labels=["missing"]), [])

    def test_get_active_cluster_jar_hosts(self):
        with mock.patch.object(m, "detect_active_env_suffixes", return_value=[]):
            with self.assertRaises(ValueError):
                m.get_active_cluster_jar_hosts()

        with (
            mock.patch.object(m, "detect_active_env_suffixes", return_value=["a"]),
            mock.patch("common.inventory_utils.get_raw_inventory", return_value={}),
            mock.patch("common.inventory_utils.expand_target_hosts", return_value=["1.1.1.1"]),
        ):
            self.assertEqual(m.get_active_cluster_jar_hosts(), ["1.1.1.1"])

        out = io.StringIO()
        with (
            mock.patch.object(m, "detect_active_env_suffixes", return_value=["a", "b"]),
            mock.patch("common.inventory_utils.get_raw_inventory", return_value={}),
            mock.patch("common.inventory_utils.expand_target_hosts", return_value=["1.1.1.1"]),
            redirect_stdout(out),
        ):
            self.assertEqual(m.get_active_cluster_jar_hosts(), ["1.1.1.1"])
        self.assertIn("多个活跃环境", out.getvalue())

        with (
            mock.patch.object(m, "detect_active_env_suffixes", return_value=["a"]),
            mock.patch("common.inventory_utils.get_raw_inventory", return_value={}),
            mock.patch("common.inventory_utils.expand_target_hosts", return_value=[]),
        ):
            with self.assertRaises(ValueError):
                m.get_active_cluster_jar_hosts()


if __name__ == "__main__":
    unittest.main()
