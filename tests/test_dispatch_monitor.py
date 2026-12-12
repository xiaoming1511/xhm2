# -*- coding: utf-8 -*-
"""dispatch_monitor（并发监控调度）关键路径测试。

子任务执行器全部 mock，不启动真实监控脚本：
- 组件清单与任务生成；
- 单任务命令构造、成功/失败输出；
- 并行结果收集（成功/失败/异常）；
- 主流程的集群校验、早退退出码与汇总 JSON。
"""

import io
import json
import os
import sys
import unittest
from concurrent.futures import Future
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.monitor.dispatch_monitor import dispatch_monitor as dm


class ComponentsTest(unittest.TestCase):
    def test_default_components_when_config_empty(self):
        with mock.patch.object(dm, "get_components", wraps=dm.get_components):
            with (
                mock.patch("modules.monitor.dispatch_monitor.config.COMPONENTS", []),
                mock.patch("modules.monitor.dispatch_monitor.config.PYTHON_BIN", ""),
            ):
                self.assertEqual(
                    dm.get_components(),
                    [
                        ("-jar", "jar"),
                        ("-redis", "redis"),
                        ("-nacos", "nacos"),
                        ("-nginx", "nginx"),
                    ],
                )
                self.assertEqual(dm.get_python_bin(), "python3")

    def test_configured_components_filter_invalid_entries(self):
        raw = [
            {"flag": "-jar", "prefix": "jar"},
            {"flag": "", "prefix": "x"},
            {"flag": "-x"},
            "string",
            {"flag": "-nginx", "prefix": "nginx"},
        ]
        with (
            mock.patch("modules.monitor.dispatch_monitor.config.COMPONENTS", raw),
            mock.patch("modules.monitor.dispatch_monitor.config.PYTHON_BIN", "/opt/py/bin/python3"),
        ):
            self.assertEqual(dm.get_components(), [("-jar", "jar"), ("-nginx", "nginx")])
            self.assertEqual(dm.get_python_bin(), "/opt/py/bin/python3")

    def test_monitor_script_comes_from_config(self):
        with mock.patch(
            "modules.monitor.dispatch_monitor.config.MONITOR_SCRIPT", "/tmp/monitor.py"
        ):
            self.assertEqual(dm._get_monitor_script(), "/tmp/monitor.py")

    def test_build_tasks_by_suffixes(self):
        with mock.patch.object(dm, "get_components", return_value=[("-a", "a"), ("-b", "b")]):
            tasks = dm.build_tasks_by_suffixes(["a", "c"])
        self.assertEqual(tasks, [("-a", "a_a"), ("-b", "b_a"), ("-a", "a_c"), ("-b", "b_c")])

    def test_build_tasks_by_cluster(self):
        with mock.patch.object(dm, "get_components", return_value=[("-jar", "jar")]):
            self.assertEqual(dm.build_tasks_by_cluster("b"), [("-jar", "jar_b")])

    def test_active_suffixes_delegates_to_detection(self):
        with mock.patch.object(
            dm.utils, "detect_active_env_suffixes", return_value=["a", "c"]
        ) as detect:
            self.assertEqual(dm.get_active_suffixes(), ["a", "c"])
        detect.assert_called_once_with(check_ports=True)


class RunMonitorTaskTest(unittest.TestCase):
    def test_success_prints_summary_and_output_file_line(self):
        stdout = io.StringIO()
        with (
            mock.patch.object(dm, "get_python_bin", return_value="python3"),
            mock.patch.object(dm, "_get_monitor_script", return_value="/opt/monitor.py"),
            mock.patch.object(
                dm.utils,
                "run_command",
                return_value=(True, "实时结果已写入 /tmp/a.txt\nother", ""),
            ) as runner,
            redirect_stdout(stdout),
        ):
            ok, out = dm.run_monitor_task("-jar", "jar_a")

        self.assertTrue(ok)
        self.assertIn("实时结果已写入", out)
        self.assertIn("other", out)
        cmd = runner.call_args.args[0]
        self.assertEqual(cmd, ["python3", "/opt/monitor.py", "-jar", "jar_a", "-no"])
        self.assertEqual(runner.call_args.kwargs["timeout"], 300)
        self.assertIn("成功", stdout.getvalue())

    def test_failure_returns_error_text_without_json_noise(self):
        stdout = io.StringIO()
        with (
            mock.patch.object(dm, "_get_monitor_script", return_value="/opt/monitor.py"),
            mock.patch.object(dm.utils, "run_command", return_value=(False, "partial", "boom")),
            redirect_stdout(stdout),
        ):
            ok, out = dm.run_monitor_task("-redis", "redis_a", json_mode=True)

        self.assertFalse(ok)
        self.assertEqual(out, "boom")
        self.assertEqual(stdout.getvalue(), "")

    def test_failure_falls_back_to_stdout_when_no_stderr(self):
        with mock.patch.object(dm.utils, "run_command", return_value=(False, "only-out", "")):
            ok, out = dm.run_monitor_task("-nacos", "nacos_a", json_mode=True)
        self.assertFalse(ok)
        self.assertEqual(out, "only-out")


class CollectResultsTest(unittest.TestCase):
    def _future(self, result=None, exc=None):
        future = Future()
        if exc is not None:
            future.set_exception(exc)
        else:
            future.set_result(result)
        return future

    def test_success_failure_and_exception_are_all_recorded(self):
        fmt = mock.MagicMock()
        ok_future = self._future((True, "fine"))
        bad_future = self._future((False, "x" * 3000))
        err_future = self._future(exc=RuntimeError("kaboom"))
        futures = {
            ok_future: ("-jar", "jar_a"),
            bad_future: ("-jar", "jar_b"),
            err_future: ("-jar", "jar_c"),
        }

        results = dm._collect_task_results(futures, fmt)
        by_task = {item["task"]: item for item in results}

        self.assertEqual(by_task["jar_a"], {"task": "jar_a", "status": "success", "output": None})
        self.assertEqual(by_task["jar_b"]["status"], "failed")
        self.assertEqual(len(by_task["jar_b"]["output"]), 2000)
        self.assertEqual(by_task["jar_c"]["status"], "error")
        self.assertEqual(fmt.error.call_count, 2)


class MainTest(unittest.TestCase):
    def _run(self, argv, suffixes=None, results=None, side_effect=None):
        stdout = io.StringIO()
        stderr = io.StringIO()
        results = results or {}

        def fake_task(flag, cluster, json_mode=False):
            return results.get(cluster, (True, "ok"))

        with (
            mock.patch.object(sys, "argv", ["dispatch.py", *argv]),
            mock.patch.object(dm, "get_active_suffixes", return_value=suffixes or []),
            mock.patch.object(dm, "run_monitor_task", side_effect=side_effect or fake_task),
            mock.patch.object(
                dm, "get_components", return_value=[("-jar", "jar"), ("-nginx", "nginx")]
            ),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            try:
                dm.main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue() + stderr.getvalue()

    def test_cluster_mode_runs_all_components_and_exits_zero(self):
        code, out = self._run(["--cluster", "A"])
        self.assertEqual(code, 0)
        self.assertIn("指定集群", out)
        self.assertIn("并发调度检查完成", out)

    def test_invalid_cluster_exits_nonzero(self):
        code, out = self._run(["--cluster", "  "])
        self.assertEqual(code, 1)
        self.assertIn("集群标识无效", out)

    def test_no_active_suffix_exits_nonzero(self):
        code, out = self._run([], suffixes=[])
        self.assertEqual(code, 1)
        self.assertIn("未检测到活跃集群", out)

    def test_one_failed_service_does_not_stop_others_and_sets_exit_code(self):
        code, out = self._run(["--cluster", "a"], results={"jar_a": (False, "jar down")})
        self.assertEqual(code, 1)
        self.assertIn("任务执行失败: jar_a", out)
        self.assertIn("并发调度检查完成", out)

    def test_json_mode_returns_structured_results(self):
        code, out = self._run(["--cluster", "a", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        tasks = {item["task"] for item in payload["data"]["results"]}
        self.assertEqual(tasks, {"jar_a", "nginx_a"})
        self.assertTrue(payload["success"])


if __name__ == "__main__":
    unittest.main()
