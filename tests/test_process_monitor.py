# -*- coding: utf-8 -*-
"""process_monitor（进程/端口巡检）关键路径测试。

主机探测（SSH）、logger 文件写入与参数解析均可控：
- 配置驱动的服务发现与聚合父组剔除；
- 逐主机探测结果分类（运行 / 未运行 / 端口未监听）；
- 空主机、空服务、异常主机不中断整轮；
- 策略注册表、临时结果落盘与主流程退出行为。
"""

import argparse
import io
import json
import logging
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

from modules.monitor.process_monitor import monitor as mon


class FakeLogger:
    def __init__(self):
        self.records = []

    def info(self, message, extra=None):
        self.records.append((message, extra))

    def handlers(self):
        return []


class BaseMonitorTest(unittest.TestCase):
    def setUp(self):
        mon._cluster_temp_lines.clear()
        mon._cluster_loggers.clear()
        self.addCleanup(mon._cluster_temp_lines.clear)
        self.addCleanup(mon._cluster_loggers.clear)


class LoggerTest(BaseMonitorTest):
    def test_output_type_filter(self):
        record = logging.LogRecord("x", logging.INFO, __file__, 1, "m", None, None)
        record.__dict__["output_type"] = "console"
        self.assertTrue(mon.OutputTypeFilter("console").filter(record))
        self.assertFalse(mon.OutputTypeFilter("file").filter(record))

    def test_load_output_config_uses_services_and_encoding(self):
        with (
            mock.patch(
                "modules.monitor.process_monitor.config.SERVICES",
                {"jar": {"prefix": "jar"}, "nginx": {}},
            ),
            mock.patch(
                "modules.monitor.process_monitor.monitor.get_output_encoding", return_value="utf-8"
            ),
        ):
            cfg = mon.load_output_config()
        self.assertEqual(cfg["encoding"], "utf-8")
        self.assertEqual(cfg["output_subdirs"], {"jar": "jar", "nginx": "nginx"})
        self.assertTrue(cfg["output_dir"].endswith(os.path.join("process_monitor", "output")))

    def test_setup_cluster_logger_writes_file_and_console(self):
        work = tempfile.mkdtemp(prefix="xhm_monitor_")
        self.addCleanup(shutil.rmtree, work, True)
        cfg = {"output_dir": work, "encoding": "utf-8", "output_subdirs": {"jar": "jar"}}
        out = io.StringIO()
        with redirect_stdout(out):
            logger = mon.setup_cluster_logger(cfg, "jar", "jar_a", True, True)
        self.assertIs(logger, mon._cluster_loggers["jar:jar_a"])
        self.assertTrue(any(isinstance(h, logging.FileHandler) for h in logger.handlers))
        self.assertTrue(any(isinstance(h, logging.StreamHandler) for h in logger.handlers))
        self.assertIn("日志文件", out.getvalue())
        self.assertTrue(os.path.isdir(os.path.join(work, "jar", "jar_a")))
        mon._close_cluster_loggers()

    def test_log_cluster_status_writes_json_and_console_text(self):
        logger = FakeLogger()
        mon._cluster_loggers["jar:jar_a"] = logger
        mon.log_cluster_status("jar", "jar_a", "10.0.0.1", "app", True, "123", 8080, "进程: 运行中")

        self.assertEqual(len(logger.records), 2)
        file_record, console_record = logger.records
        payload = json.loads(file_record[0])
        self.assertEqual(payload["status"], "1")
        self.assertEqual(payload["pid"], "123")
        self.assertEqual(file_record[1], {"output_type": "file"})
        self.assertEqual(console_record[1], {"output_type": "console"})
        self.assertIn("运行中", console_record[0])
        self.assertEqual(len(mon._cluster_temp_lines["jar:jar_a"]), 1)

    def test_log_cluster_status_stopped_and_no_logger(self):
        mon.log_cluster_status("jar", "missing", "ip", "app", False, None, None, None)
        logger = FakeLogger()
        mon._cluster_loggers["jar:jar_a"] = logger
        mon.log_cluster_status("jar", "jar_a", "ip", "app", False, None, None, None)
        console = logger.records[1][0]
        self.assertIn("未运行", console)
        self.assertIn("未找到进程", console)


class ProbeHelpersTest(BaseMonitorTest):
    def test_probe_workers_clamped(self):
        self.assertEqual(mon._probe_workers(0), 1)
        self.assertEqual(mon._probe_workers(1), 1)
        with mock.patch.object(mon.utils, "get_dynamic_parallel_count", return_value=4):
            self.assertEqual(mon._probe_workers(10), 4)
        with mock.patch.object(mon.utils, "get_dynamic_parallel_count", return_value=100):
            self.assertEqual(mon._probe_workers(20), mon._MAX_PROBE_WORKERS)
        with mock.patch.object(mon.utils, "get_dynamic_parallel_count", side_effect=OSError("x")):
            self.assertEqual(mon._probe_workers(10), 2)

    def test_probe_hosts_empty_and_serial(self):
        self.assertEqual(mon._probe_hosts([], lambda ip, item: None, "jar"), [])
        items = [("1.1.1.1", {}), ("1.1.1.2", {})]
        with mock.patch.object(mon, "_probe_workers", return_value=1):
            self.assertEqual(
                mon._probe_hosts(items, lambda ip, item: ip, "jar"), ["1.1.1.1", "1.1.1.2"]
            )

    def test_probe_hosts_single_failure_does_not_stop_others(self):
        def probe(ip, item):
            if ip == "1.1.1.1":
                raise RuntimeError("boom")
            return ip

        items = [("1.1.1.1", {}), ("1.1.1.2", {})]
        with (
            mock.patch.object(mon, "_probe_workers", return_value=1),
            mock.patch.object(mon, "safe_print") as printer,
        ):
            result = mon._probe_hosts(items, probe, "jar_a")
        self.assertEqual(result, [None, "1.1.1.2"])
        self.assertIn("探测异常", printer.call_args.args[0])

    def test_probe_hosts_uses_shared_executor(self):
        class Executor:
            def __init__(self):
                self.calls = []

            def map(self, func, items):
                self.calls.append(list(items))
                return [func(item) for item in items]

        executor = Executor()
        result = mon._probe_hosts([("1.1.1.1", {})], lambda ip, item: ip, "jar", executor)
        self.assertEqual(result, ["1.1.1.1"])
        self.assertEqual(executor.calls, [[("1.1.1.1", {})]])

    def test_probe_jar_host(self):
        self.assertIsNone(mon._probe_jar_host("1.1.1.1", {}))
        clusters = {"1.1.1.1": {"service_port_map": {"app": 80, "alias": [81, 82], "empty": ""}}}
        with mock.patch.object(mon.utils, "batch_probe_host", return_value={"ok": True}) as batch:
            self.assertEqual(mon._probe_jar_host("1.1.1.1", clusters), {"ok": True})
        kwargs = batch.call_args.kwargs
        self.assertEqual(kwargs["fuzzy_names"], ["app", "alias", "empty"])
        self.assertEqual(kwargs["ports"], [80, 81, 82])

    def test_probe_generic_host(self):
        with (
            mock.patch.object(
                mon.utils,
                "build_layered_service_config",
                return_value={"process_name": "nginx", "ports": [80], "process_match": "exact"},
            ),
            mock.patch.object(mon.utils, "batch_probe_host", return_value={"ok": True}) as batch,
        ):
            result = mon._probe_generic_host("1.1.1.1", {"name": "h1"}, "nginx", "nginx_a")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(batch.call_args.kwargs["matches"], {"nginx": "exact"})
        self.assertEqual(batch.call_args.kwargs["ports"], [80])

    def test_resolve_and_pending_hosts(self):
        self.assertEqual(mon._resolve_cluster_ip({"ansible_host": "1.1.1.1"}), "1.1.1.1")
        self.assertEqual(mon._resolve_cluster_ip({"name": "h1"}), "h1")
        self.assertIsNone(mon._resolve_cluster_ip({}))
        hosts = [
            {"name": "h1", "ansible_host": "1.1.1.1"},
            {"name": "h2"},
            {},
        ]
        pending = mon._pending_hosts(hosts, skip_ips={"1.1.1.1"})
        self.assertEqual(pending, [("h2", {"name": "h2"})])


class JarServiceTest(BaseMonitorTest):
    def _probe(self, pids, listening):
        return {"processes": {"app": pids}, "listening": set(listening)}

    def test_probe_all_listening_is_active(self):
        with mock.patch.object(mon, "log_cluster_status") as log:
            mon._monitor_jar_service(
                "1.1.1.1",
                "app",
                [80, 81, 80],
                "jar_a",
                None,
                "u",
                probe=self._probe(["1"], [80, 81]),
            )
        args = log.call_args.args
        self.assertTrue(args[4])
        self.assertEqual(args[5], "1")
        self.assertIn("进程: 运行中", args[7])
        self.assertIn("80:监听", args[7])

    def test_probe_missing_process_is_inactive(self):
        with mock.patch.object(mon, "log_cluster_status") as log:
            mon._monitor_jar_service(
                "1.1.1.1", "app", 80, "jar_a", None, "u", probe=self._probe([], [])
            )
        self.assertFalse(log.call_args.args[4])
        self.assertIn("进程: 未运行", log.call_args.args[7])

    def test_no_ports_skips_port_check(self):
        with mock.patch.object(mon, "log_cluster_status") as log:
            mon._monitor_jar_service(
                "1.1.1.1", "app", None, "jar_a", None, "u", probe=self._probe(["1"], [])
            )
        self.assertTrue(log.call_args.args[4])
        self.assertIn("未配置（跳过）", log.call_args.args[7])

    def test_fallback_without_probe_checks_process_and_ports(self):
        with (
            mock.patch.object(mon.utils, "check_remote_process", return_value=(True, ["9"])),
            mock.patch.object(mon.utils, "check_remote_port", side_effect=[True, False]),
            mock.patch.object(mon, "log_cluster_status") as log,
        ):
            mon._monitor_jar_service("1.1.1.1", "app", [80, 81], "jar_a", None, "u")
        self.assertFalse(log.call_args.args[4])
        self.assertIn("80:监听", log.call_args.args[7])
        self.assertIn("81:未监听", log.call_args.args[7])

    def test_monitor_jar_node_skips_unknown_and_duplicate_names(self):
        logger = FakeLogger()
        clusters = {"1.1.1.1": {"service_port_map": {"app": 80, " ": 81, "app ": 82}}}
        with mock.patch.object(mon, "_monitor_jar_service") as service:
            mon._monitor_jar_node("jar_a", "1.1.1.1", clusters, logger, "u", probe={})
        service.assert_called_once_with("1.1.1.1", "app", 80, "jar_a", None, "u", "jar", probe={})

        logger = FakeLogger()
        mon._monitor_jar_node("jar_a", "9.9.9.9", clusters, logger, "u", probe={})
        self.assertIn("不在 jar_clusters 中", logger.records[-1][0])

    def test_monitor_jar_cluster_full_flow(self):
        hosts = [{"name": "h1", "ansible_host": "1.1.1.1"}]
        clusters = {"1.1.1.1": {"service_port_map": {"app": 80}}}
        skip = set()
        with (
            mock.patch.object(mon, "setup_cluster_logger"),
            mock.patch.object(mon, "_probe_hosts", return_value=[{"ok": True}]) as probes,
            mock.patch.object(mon, "_monitor_jar_node") as node,
        ):
            mon.monitor_jar_cluster(
                "jar_a", hosts, clusters, "u", {"x": 1}, False, False, skip_ips=skip
            )
        probes.assert_called_once()
        node.assert_called_once()
        self.assertEqual(skip, {"1.1.1.1"})
        mon.monitor_jar_cluster("jar_a", [], clusters, "u", {}, False, False)

    def test_cluster_console_info(self):
        mon._cluster_console_info(None, "m")
        logger = FakeLogger()
        mon._cluster_console_info(logger, "m")
        self.assertEqual(logger.records, [("m", {"output_type": "console"})])


class GenericNodeTest(BaseMonitorTest):
    def test_empty_ip_returns(self):
        with mock.patch.object(mon, "log_cluster_status") as log:
            mon._monitor_generic_node("nginx", "g", "", {}, "u")
        log.assert_not_called()

    def _layered(self, ports):
        return {"process_name": "nginx", "ports": ports, "process_match": "exact"}

    def test_process_missing_without_ports(self):
        with (
            mock.patch.object(
                mon.utils, "build_layered_service_config", return_value=self._layered([])
            ),
            mock.patch.object(mon, "log_cluster_status") as log,
        ):
            mon._monitor_generic_node(
                "nginx", "g", "1.1.1.1", {"name": "h"}, "u", probe={"processes": {}}
            )
        log.assert_called_once()
        self.assertEqual(log.call_args.args[3], "nginx")
        self.assertEqual(log.call_args.args[7], "进程不存在")

    def test_process_missing_with_ports_logs_each_port(self):
        with (
            mock.patch.object(
                mon.utils, "build_layered_service_config", return_value=self._layered([80, 81])
            ),
            mock.patch.object(mon, "log_cluster_status") as log,
        ):
            mon._monitor_generic_node(
                "nginx", "g", "1.1.1.1", {"name": "h"}, "u", probe={"processes": {}}
            )
        self.assertEqual(log.call_count, 2)
        self.assertEqual(log.call_args_list[0].args[3], "nginx-80")
        self.assertEqual(log.call_args_list[1].args[3], "nginx-81")

    def test_running_without_ports(self):
        with (
            mock.patch.object(
                mon.utils, "build_layered_service_config", return_value=self._layered([])
            ),
            mock.patch.object(mon, "log_cluster_status") as log,
        ):
            mon._monitor_generic_node(
                "nginx",
                "g",
                "1.1.1.1",
                {"name": "h"},
                "u",
                probe={"processes": {"nginx": ["7"]}, "listening": set()},
            )
        self.assertTrue(log.call_args.args[4])
        self.assertIn("不检测", log.call_args.args[7])

    def test_running_with_probe_listening_set(self):
        with (
            mock.patch.object(
                mon.utils, "build_layered_service_config", return_value=self._layered([80, 81])
            ),
            mock.patch.object(mon, "log_cluster_status") as log,
        ):
            mon._monitor_generic_node(
                "nginx",
                "g",
                "1.1.1.1",
                {"name": "h"},
                "u",
                probe={"processes": {"nginx": ["7"]}, "listening": {80}},
            )
        self.assertTrue(log.call_args_list[0].args[4])
        self.assertFalse(log.call_args_list[1].args[4])

    def test_fallback_without_probe_uses_per_item_checks(self):
        with (
            mock.patch.object(
                mon.utils, "build_layered_service_config", return_value=self._layered([80])
            ),
            mock.patch.object(mon.utils, "check_remote_process", return_value=(True, ["7"])),
            mock.patch.object(mon.utils, "check_remote_port", return_value=False),
            mock.patch.object(mon, "log_cluster_status") as log,
        ):
            mon._monitor_generic_node("nginx", "g", "1.1.1.1", {"name": "h"}, "u")
        self.assertFalse(log.call_args.args[4])
        self.assertIn("未监听", log.call_args.args[7])

    def test_monitor_generic_cluster_flow_and_empty(self):
        hosts = [{"name": "h1", "ansible_host": "1.1.1.1"}]
        with (
            mock.patch.object(mon, "setup_cluster_logger"),
            mock.patch.object(mon, "_probe_hosts", return_value=[{"ok": True}]),
            mock.patch.object(mon, "_monitor_generic_node") as node,
        ):
            mon.monitor_generic_cluster(
                "nginx", "nginx_a", hosts, "u", {"x": 1}, False, False, skip_ips=set()
            )
        node.assert_called_once()
        mon.monitor_generic_cluster("nginx", "nginx_a", [], "u", {}, False, False)


class StrategyTest(BaseMonitorTest):
    def test_register_and_available(self):
        handler = mock.MagicMock()
        try:
            mon.register_monitor_strategy("custom", handler)
        finally:
            mon._MONITOR_STRATEGIES.pop("custom", None)
        with self.assertRaises(ValueError):
            mon.register_monitor_strategy("", handler)
        with self.assertRaises(ValueError):
            mon.register_monitor_strategy("custom2", None)

    def test_duplicate_registration_requires_replace(self):
        handler = mock.MagicMock()
        mon.register_monitor_strategy("dup", handler)
        self.addCleanup(mon._MONITOR_STRATEGIES.pop, "dup", None)
        with self.assertRaises(ValueError):
            mon.register_monitor_strategy("dup", handler)
        mon.register_monitor_strategy("dup", handler, replace=True)

    def test_available_is_sorted(self):
        self.assertEqual(mon.available_monitor_strategies(), sorted(mon._MONITOR_STRATEGIES))

    def test_build_context_and_service_strategy(self):
        ctx = mon._build_monitor_context({"jar_clusters": {"a": 1}}, "u", {"l": 1}, True, False)
        self.assertEqual(ctx["jar_clusters"], {"a": 1})
        self.assertEqual(mon._service_strategy({}), mon.DEFAULT_STRATEGY)
        self.assertEqual(
            mon._service_strategy({"strategy": "service_port_map"}), "service_port_map"
        )
        self.assertEqual(mon._service_strategy({"strategy": "  "}), "")

    def test_unknown_strategy_falls_back_with_warning(self):
        context = {}
        handler = mock.MagicMock()
        with (
            mock.patch.dict(mon._MONITOR_STRATEGIES, {mon.DEFAULT_STRATEGY: handler}),
            mock.patch.object(mon, "safe_print") as printer,
        ):
            mon._run_cluster_strategy(context, "jar", "jar_a", [], strategy="nope")
        handler.assert_called_once_with(context, "jar", "jar_a", [], None)
        self.assertIn("未知监控策略", printer.call_args.args[0])

    def test_adapters_forward_context(self):
        context = {
            "jar_clusters": {},
            "default_user": "u",
            "logging_config": {},
            "enable_console": True,
            "enable_file": False,
            "executor": "exec",
        }
        with mock.patch.object(mon, "monitor_generic_cluster") as generic:
            mon._strategy_generic(context, "nginx", "nginx_a", [], None)
        generic.assert_called_once_with(
            "nginx", "nginx_a", [], "u", {}, True, False, None, executor="exec"
        )

        with mock.patch.object(mon, "monitor_jar_cluster") as jar:
            mon._strategy_service_port_map(context, "jar", "jar_a", [], None)
        jar.assert_called_once_with(
            "jar_a", [], {}, "u", {}, True, False, "jar", None, executor="exec"
        )


class SelectionTest(BaseMonitorTest):
    def test_select_finest_groups_removes_aggregate_parent(self):
        groups = {
            "jar": [{"ansible_host": "1.1.1.1"}, {"ansible_host": "1.1.1.2"}],
            "jar_a": [{"ansible_host": "1.1.1.1"}],
            "jar_b": [{"ansible_host": "1.1.1.2"}],
        }
        self.assertEqual(
            mon._select_finest_groups(["jar", "jar_a", "jar_b"], groups), ["jar_a", "jar_b"]
        )

    def test_select_finest_groups_keeps_parent_with_unique_hosts(self):
        groups = {
            "jar": [{"ansible_host": "1.1.1.1"}, {"ansible_host": "1.1.1.9"}],
            "jar_a": [{"ansible_host": "1.1.1.1"}],
        }
        self.assertEqual(mon._select_finest_groups(["jar", "jar_a"], groups), ["jar", "jar_a"])

    def test_select_finest_groups_readds_parent_with_uncovered_hosts(self):
        # 子组只覆盖父组的一部分主机时，父组被剔除后仍要补回，避免漏监控
        groups = {
            "jar": [
                {"ansible_host": "1.1.1.1"},
                {"ansible_host": "1.1.1.2"},
                {"ansible_host": "1.1.1.9"},
            ],
            "jar_a": [{"ansible_host": "1.1.1.1"}],
            "jar_b": [{"ansible_host": "1.1.1.2"}],
        }
        self.assertEqual(
            mon._select_finest_groups(["jar", "jar_a", "jar_b"], groups),
            ["jar", "jar_a", "jar_b"],
        )

    def test_select_finest_groups_empty_sets_are_skipped(self):
        groups = {"jar": [{"ansible_host": "1.1.1.1"}], "empty": []}
        self.assertEqual(mon._select_finest_groups(["jar", "empty"], groups), ["jar"])

    def test_select_finest_groups_same_members_keeps_one(self):
        groups = {
            "a": [{"ansible_host": "1.1.1.1"}],
            "b": [{"ansible_host": "1.1.1.1"}],
        }
        self.assertEqual(mon._select_finest_groups(["b", "a"], groups), ["a"])

    def test_specified_services_records_missing_and_runs_existing(self):
        services = {"jar": {"prefix": "jar_", "strategy": "service_port_map"}}
        hosts_by_group = {"jar_a": [{"name": "h"}]}
        with mock.patch.object(mon, "_run_cluster_strategy") as run:
            missing = mon._monitor_specified_services(
                {"jar": "jar_a", "nginx": "nginx_x"},
                services,
                hosts_by_group,
                {},
                "u",
                {},
                False,
                False,
            )
        self.assertEqual(missing, ["nginx:nginx_x"])
        run.assert_called_once()

    def test_all_services_dedupes_hosts_with_skip_set(self):
        services = {"jar": {"prefix": "jar_", "strategy": "service_port_map"}}
        hosts = {"jar_a": [{"name": "h"}]}
        calls = []

        def fake_run(context, svc, group, hosts_arg, skip_ips=None, strategy=None):
            calls.append((svc, group, skip_ips))

        with mock.patch.object(mon, "_run_cluster_strategy", side_effect=fake_run):
            mon._monitor_all_services(services, hosts, {}, "u", {}, False, False)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:2], ("jar", "jar_a"))
        self.assertIsInstance(calls[0][2], set)


class OutputAndParserTest(BaseMonitorTest):
    def test_write_temp_results_console_gate(self):
        work = tempfile.mkdtemp(prefix="xhm_monitor_")
        self.addCleanup(shutil.rmtree, work, True)
        mon._cluster_temp_lines["jar:jar_a"] = ['{"a":1}']
        cfg = {"output_dir": work, "encoding": "utf-8", "output_subdirs": {"jar": "jar"}}
        out = io.StringIO()
        with redirect_stdout(out):
            mon._write_temp_results(cfg, enable_console=False)
        self.assertEqual(out.getvalue(), "")
        path = os.path.join(work, "jar", "jar_a", "jar_temp.txt")
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), '{"a":1}\n')

    def test_write_temp_results_prints_when_console_enabled(self):
        work = tempfile.mkdtemp(prefix="xhm_monitor_")
        self.addCleanup(shutil.rmtree, work, True)
        mon._cluster_temp_lines["jar:jar_a"] = ['{"a":1}']
        cfg = {"output_dir": work, "encoding": "utf-8", "output_subdirs": {}}
        out = io.StringIO()
        with redirect_stdout(out):
            mon._write_temp_results(cfg, enable_console=True)
        self.assertIn("实时结果已写入", out.getvalue())

    def test_close_cluster_loggers_closes_handlers(self):
        handler = mock.MagicMock()
        logger = mock.MagicMock()
        logger.handlers = [handler]
        mon._cluster_loggers["a:b"] = logger
        mon._close_cluster_loggers()
        handler.flush.assert_called_once()
        handler.close.assert_called_once()
        logger.removeHandler.assert_called_once_with(handler)
        self.assertEqual(mon._cluster_loggers, {})

    def test_setup_parser_and_resolve_services(self):
        with mock.patch.object(
            sys, "argv", ["monitor.py", "-jar", "jar_a", "--cluster", "b", "--json", "--all"]
        ):
            args = mon._setup_parser(["jar", "nginx"])
        self.assertEqual(args.jar, "jar_a")
        self.assertTrue(args.json_mode)
        self.assertTrue(args.all)

        hosts = {"jar_b": [], "nginx_b": []}
        specified = mon._resolve_requested_services(
            args, ["jar", "nginx"], {"jar": {}, "nginx": {}}, hosts
        )
        self.assertEqual(specified, {"jar": "jar_a", "nginx": "nginx_b"})

    def test_collect_results_tolerates_bad_json(self):
        mon._cluster_temp_lines["a:b"] = ['{"ok":1}', "not-json"]
        self.assertEqual(mon._collect_results(), [{"ok": 1}])

    def test_prepare_context_validation_and_flags(self):
        cfg = {"default_user": "svc"}
        args = argparse.Namespace(
            inventory="/tmp/inv", json_mode=True, console=True, with_log=False, all=False
        )
        with (
            mock.patch.object(mon.utils, "set_inventory_base") as set_base,
            mock.patch.object(mon.utils, "get_monitoring_config", return_value=cfg),
            mock.patch.object(mon.utils, "validate_config", return_value=True),
            mock.patch.object(
                mon.utils, "get_raw_inventory", return_value={"hosts_by_group": {"a": []}}
            ),
            mock.patch.object(mon, "load_output_config", return_value={"x": 1}),
        ):
            result = mon._prepare_monitor_context(args)
        set_base.assert_called_once_with("/tmp/inv")
        self.assertEqual(result[2], "svc")
        self.assertFalse(result[3])
        self.assertTrue(result[4])

    def test_prepare_context_raises_on_invalid_config(self):
        args = argparse.Namespace(
            inventory=None, json_mode=False, console=True, with_log=False, all=False
        )
        with (
            mock.patch.object(mon.utils, "get_monitoring_config", return_value={}),
            mock.patch.object(mon.utils, "validate_config", return_value=False),
        ):
            with self.assertRaises(mon.ConfigParseError):
                mon._prepare_monitor_context(args)


class MainTest(BaseMonitorTest):
    def _run(self, argv, services, hosts, specified=None, all_services=None):
        fmt = mock.MagicMock()
        fmt.output_result.return_value = 0
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["monitor.py", *argv]),
            mock.patch("modules.monitor.process_monitor.config.SERVICES", services),
            mock.patch("common.output.create_formatter", return_value=fmt),
            mock.patch.object(
                mon, "_prepare_monitor_context", return_value=({}, {}, "u", True, False, hosts)
            ),
            mock.patch.object(mon, "_resolve_requested_services", return_value=specified or {}),
            mock.patch.object(mon, "_monitor_all_services", side_effect=all_services) as all_call,
            mock.patch.object(mon, "_write_temp_results") as write,
            mock.patch.object(mon, "_close_cluster_loggers") as close,
            mock.patch.object(mon, "_collect_results", return_value=[{"x": 1}]),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            try:
                mon.main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, fmt, all_call, write, close

    def test_all_mode_runs_monitoring_and_exits_zero(self):
        services = {"jar": {"prefix": "jar_", "strategy": "service_port_map"}}
        code, fmt, all_call, write, close = self._run(
            ["--all"], services, {"jar_a": [{"name": "h"}]}
        )
        self.assertEqual(code, 0)
        all_call.assert_called_once()
        write.assert_called_once()
        close.assert_called_once()
        self.assertTrue(fmt.success.called)

    def test_missing_explicit_target_raises_after_cleanup(self):
        services = {"jar": {"prefix": "jar_", "strategy": "service_port_map"}}
        fmt = mock.MagicMock()
        fmt.output_result.return_value = 0
        with (
            mock.patch.object(sys, "argv", ["monitor.py", "-jar", "nope"]),
            mock.patch("modules.monitor.process_monitor.config.SERVICES", services),
            mock.patch("common.output.create_formatter", return_value=fmt),
            mock.patch.object(
                mon, "_prepare_monitor_context", return_value=({}, {}, "u", True, False, {})
            ),
            mock.patch.object(mon, "_resolve_requested_services", return_value={"jar": "jar_nope"}),
            mock.patch.object(mon, "_monitor_specified_services", return_value=["jar:jar_nope"]),
            mock.patch.object(mon, "_write_temp_results") as write,
            mock.patch.object(mon, "_close_cluster_loggers") as close,
        ):
            with self.assertRaises(mon.utils.ValidationError) as ctx:
                mon.main.__wrapped__()
        self.assertIn("jar:jar_nope", str(ctx.exception))
        write.assert_called_once()
        close.assert_called_once()

    def test_nothing_selected_raises(self):
        services = {"jar": {"prefix": "jar_", "strategy": "service_port_map"}}
        fmt = mock.MagicMock()
        fmt.output_result.return_value = 0
        with (
            mock.patch.object(sys, "argv", ["monitor.py"]),
            mock.patch("modules.monitor.process_monitor.config.SERVICES", services),
            mock.patch("common.output.create_formatter", return_value=fmt),
            mock.patch.object(
                mon, "_prepare_monitor_context", return_value=({}, {}, "u", True, False, {})
            ),
            mock.patch.object(mon, "_resolve_requested_services", return_value={}),
            mock.patch.object(mon, "_warn_nothing_selected", return_value="nothing"),
            mock.patch.object(mon, "_write_temp_results"),
            mock.patch.object(mon, "_close_cluster_loggers"),
        ):
            with self.assertRaises(mon.utils.ValidationError) as ctx:
                mon.main.__wrapped__()
        self.assertIn("nothing", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
