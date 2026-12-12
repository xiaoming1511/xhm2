# -*- coding: utf-8 -*-
"""check_nginx（Nginx 状态巡检）关键路径测试。

批量探测、SSH 回退与进程/端口检查全部 mock，不连接任何主机。
覆盖：主机收集去重、探测结果分类（正常/离线/端口异常）、
SSH 失败逐项回退与异常主机记录、文本/JSON 输出与退出码。
"""

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.monitor.check_nginx import check_nginx as nginx


def _task(group="nginx_a", name="nginxa1", ip="10.0.0.1", proc="nginx", ports=None, match="exact"):
    return (group, name, ip, proc, ports or [], match)


class CollectHostsTest(unittest.TestCase):
    def _raw(self):
        return {
            "hosts_by_group": {
                "nginx": [
                    {"name": "nginx_a", "ansible_host": "10.0.0.1"},
                    {"name": "nginx_a", "ansible_host": "10.0.0.1"},
                ],
                "nginx_a": [
                    {"name": "nginxa1", "ansible_host": "10.0.0.1"},
                    {"name": "nginxa2", "ansible_host": "10.0.0.2"},
                    {"ansible_host": "10.0.0.3"},
                    {},
                ],
                "web_a": [{"name": "web1", "ansible_host": "10.0.0.9"}],
            }
        }

    def test_collects_only_nginx_groups_and_dedupes_ips(self):
        import common.utils as utils

        layered = {"process_name": "nginx", "ports": [80], "process_match": "exact"}
        with (
            mock.patch.object(utils, "get_raw_inventory", return_value=self._raw()),
            mock.patch.object(
                utils, "build_layered_service_config", return_value=layered
            ) as layered_call,
        ):
            tasks = nginx._collect_nginx_hosts()

        ips = [task[2] for task in tasks]
        # 聚合父组与子组的同一 IP 只保留一次；无名条目跳过；非 nginx 组忽略
        self.assertEqual(ips, ["10.0.0.1", "10.0.0.2", "10.0.0.3"])
        self.assertEqual({task[3] for task in tasks}, {"nginx"})
        self.assertEqual({tuple(task[4]) for task in tasks}, {(80,)})
        self.assertEqual(layered_call.call_args_list[0].args[0], "nginx")

    def test_no_nginx_group_returns_empty(self):
        import common.utils as utils

        with mock.patch.object(
            utils, "get_raw_inventory", return_value={"hosts_by_group": {"jar_a": []}}
        ):
            self.assertEqual(nginx._collect_nginx_hosts(), [])


class CheckHostTest(unittest.TestCase):
    def test_batch_probe_success_classifies_listening_ports(self):
        probe = {"ok": True, "processes": {"nginx": ["123"]}, "listening": {80, 443}}
        with mock.patch(
            "common.inventory_monitoring.batch_probe_host", return_value=probe
        ) as batch:
            result = nginx._check_host(_task(ports=[80, 443, 8080]))

        group, name, ip, proc, pids, proc_ok, port_results = result
        self.assertEqual((group, name, ip, proc), ("nginx_a", "nginxa1", "10.0.0.1", "nginx"))
        self.assertTrue(proc_ok)
        self.assertEqual(pids, ["123"])
        self.assertEqual(port_results, [(80, True), (443, True), (8080, False)])
        self.assertEqual(batch.call_args.kwargs["matches"], {"nginx": "exact"})

    def test_batch_probe_reports_missing_process(self):
        probe = {"ok": True, "processes": {}, "listening": set()}
        with mock.patch("common.inventory_monitoring.batch_probe_host", return_value=probe):
            *_, proc_ok, port_results = nginx._check_host(_task(ports=[80]))
        self.assertFalse(proc_ok)
        self.assertEqual(port_results, [(80, False)])

    def test_ssh_unreachable_raises_instead_of_reporting_offline(self):
        with (
            mock.patch("common.inventory_monitoring.batch_probe_host", return_value={"ok": False}),
            mock.patch("common.ssh_utils.run_remote_command", return_value=(False, "timeout")),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                nginx._check_host(_task())
        self.assertIn("10.0.0.1", str(ctx.exception))

    def test_ssh_reachable_falls_back_to_per_item_checks(self):
        import common.utils as utils

        with (
            mock.patch("common.inventory_monitoring.batch_probe_host", return_value={"ok": False}),
            mock.patch("common.ssh_utils.run_remote_command", return_value=(True, "")),
            mock.patch.object(utils, "check_remote_process", return_value=(True, ["42"])) as proc,
            mock.patch.object(utils, "check_remote_port", side_effect=[True, False]) as port,
        ):
            *_, proc_ok, port_results = nginx._check_host(_task(ports=[80, 81]))

        self.assertTrue(proc_ok)
        self.assertEqual(port_results, [(80, True), (81, False)])
        proc.assert_called_once()
        self.assertEqual(port.call_count, 2)


class StatusAndFormatTest(unittest.TestCase):
    def test_host_status(self):
        self.assertEqual(nginx._host_status(False, [(80, True)]), nginx.STATUS_OFFLINE)
        self.assertEqual(nginx._host_status(True, [(80, False)]), nginx.STATUS_ABNORMAL)
        self.assertEqual(nginx._host_status(True, [(80, True)]), nginx.STATUS_ACTIVE)
        self.assertEqual(nginx._host_status(True, []), nginx.STATUS_ACTIVE)

    def test_build_host_info_structure(self):
        info = nginx._build_host_info(
            "nginx_a", "nginxa1", "10.0.0.1", "nginx", ["1"], True, [(80, True)]
        )
        self.assertEqual(info["status"], nginx.STATUS_ACTIVE)
        self.assertEqual(info["ports"], [{"port": 80, "listening": True}])

    def test_print_host_result_text_for_each_status(self):
        lines = []
        nginx._print_host_result(
            {
                "host": "h1",
                "ip": "1.1.1.1",
                "status": nginx.STATUS_OFFLINE,
                "process_name": "nginx",
                "pids": [],
                "ports": [],
            },
            lines.append,
        )
        self.assertIn("【离线】", "\n".join(lines))
        self.assertIn("进程未运行", "\n".join(lines))

        lines = []
        nginx._print_host_result(
            {
                "host": "h2",
                "ip": "1.1.1.2",
                "status": nginx.STATUS_ACTIVE,
                "process_name": "nginx",
                "pids": ["1", "2"],
                "ports": [{"port": 80, "listening": True}, {"port": 81, "listening": False}],
            },
            lines.append,
        )
        text = "\n".join(lines)
        self.assertIn("PIDs:   1, 2", text)
        self.assertIn("80(监听)", text)
        self.assertIn("81(未监听)", text)

    def test_print_host_result_without_ports(self):
        lines = []
        nginx._print_host_result(
            {
                "host": "h3",
                "ip": "1.1.1.3",
                "status": nginx.STATUS_ACTIVE,
                "process_name": "nginx",
                "pids": [],
                "ports": [],
            },
            lines.append,
        )
        self.assertIn("未配置端口检测", "\n".join(lines))


class MainTest(unittest.TestCase):
    def setUp(self):
        self.tasks = [_task(ip="10.0.0.1", name="h1"), _task(ip="10.0.0.2", name="h2")]

    def _results(self):
        return {
            "10.0.0.1": ("nginx_a", "h1", "10.0.0.1", "nginx", ["1"], True, [(80, True)]),
            "10.0.0.2": ("nginx_a", "h2", "10.0.0.2", "nginx", ["2"], True, [(80, False)]),
        }

    def test_text_output_lists_hosts_and_warns_abnormal(self):
        results = self._results()

        def fake_check(task):
            return results[task[2]]

        out = io.StringIO()
        with (
            mock.patch.object(nginx, "_collect_nginx_hosts", return_value=self.tasks),
            mock.patch.object(nginx, "_check_host", side_effect=fake_check),
            mock.patch.object(sys, "argv", ["check_nginx.py"]),
            redirect_stdout(out),
        ):
            with self.assertRaises(SystemExit) as ctx:
                nginx.main()
        text = out.getvalue()
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("主机: h1", text)
        self.assertIn("【异常】", text)
        self.assertIn("端口未监听", text)

    def test_json_output_contains_structured_hosts(self):
        results = self._results()

        def fake_check(task):
            return results[task[2]]

        out = io.StringIO()
        with (
            mock.patch.object(nginx, "_collect_nginx_hosts", return_value=self.tasks),
            mock.patch.object(nginx, "_check_host", side_effect=fake_check),
            mock.patch.object(sys, "argv", ["check_nginx.py", "--json"]),
            redirect_stdout(out),
        ):
            with self.assertRaises(SystemExit) as ctx:
                nginx.main()

        payload = json.loads(out.getvalue())
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(len(payload["data"]["hosts"]), 2)
        self.assertEqual(len(payload["data"]["active_hosts"]), 1)
        self.assertEqual(len(payload["data"]["abnormal_hosts"]), 1)

    def test_host_exception_is_recorded_and_exits_nonzero(self):
        def fake_check(task):
            if task[2] == "10.0.0.2":
                raise RuntimeError("ssh boom")
            return self._results()["10.0.0.1"]

        out = io.StringIO()
        with (
            mock.patch.object(nginx, "_collect_nginx_hosts", return_value=self.tasks),
            mock.patch.object(nginx, "_check_host", side_effect=fake_check),
            mock.patch.object(sys, "argv", ["check_nginx.py", "--json"]),
            redirect_stdout(out),
        ):
            with self.assertRaises(SystemExit) as ctx:
                nginx.main()

        payload = json.loads(out.getvalue())
        self.assertEqual(ctx.exception.code, 1)
        errored = [h for h in payload["data"]["hosts"] if h["status"] == "error"]
        self.assertEqual(len(errored), 1)
        self.assertIn("ssh boom", errored[0]["error"])

    def test_empty_inventory_exits_nonzero(self):
        err = io.StringIO()
        with (
            mock.patch.object(nginx, "_collect_nginx_hosts", return_value=[]),
            mock.patch.object(sys, "argv", ["check_nginx.py"]),
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
        ):
            with self.assertRaises(SystemExit) as ctx:
                nginx.main()
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("未在 inventory", err.getvalue())


if __name__ == "__main__":
    unittest.main()
