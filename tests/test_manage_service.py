# -*- coding: utf-8 -*-
"""manage_service（统一服务管理）关键路径测试。

Ansible 清单、playbook 执行与用户交互全部 mock：
- 服务/动作参数校验与批量安全约束；
- target 归一化（集群 / 别名 / IP）；
- ansible 命令与 extra-vars 构造、超时配置、成功/失败输出；
- 批量与交互模式的退出码和失败提示。
"""

import argparse
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.tools import manage_service as ms


class PlaybookAndInventoryTest(unittest.TestCase):
    def test_playbook_path_comes_from_deploy_config(self):
        with mock.patch("modules.deploy.config.SERVICE_PLAYBOOK", "/opt/svc.yml"):
            self.assertEqual(ms._get_playbook_path(), "/opt/svc.yml")

    def test_inventory_data_success(self):
        payload = {"jar_a": {"hosts": ["a1"]}}
        with (
            mock.patch(
                "common.ansible_ops.get_ansible_bin", return_value="ansible-inventory"
            ) as bin_,
            mock.patch("common.ansible_ops.get_inventory_file", return_value="/opt/hosts"),
            mock.patch("common.ansible_ops.get_ansible_env", return_value={"A": "1"}),
            mock.patch.object(
                ms.utils, "run_command", return_value=(True, json.dumps(payload), "")
            ) as runner,
        ):
            self.assertEqual(ms.get_inventory_data(), payload)
        bin_.assert_called_once_with("inventory")
        cmd = runner.call_args.args[0]
        self.assertEqual(cmd, ["ansible-inventory", "-i", "/opt/hosts", "--list"])
        self.assertEqual(runner.call_args.kwargs["timeout"], 30)

    def test_inventory_failure_returns_empty(self):
        with (
            mock.patch("common.ansible_ops.get_ansible_bin", return_value="ansible-inventory"),
            mock.patch("common.ansible_ops.get_inventory_file", return_value="/opt/hosts"),
            mock.patch("common.ansible_ops.get_ansible_env", return_value={}),
            mock.patch.object(ms.utils, "run_command", return_value=(False, "", "inventory boom")),
        ):
            self.assertEqual(ms.get_inventory_data(), {})

    def test_inventory_bad_json_returns_empty(self):
        with (
            mock.patch("common.ansible_ops.get_ansible_bin", return_value="ansible-inventory"),
            mock.patch("common.ansible_ops.get_inventory_file", return_value="/opt/hosts"),
            mock.patch("common.ansible_ops.get_ansible_env", return_value={}),
            mock.patch.object(ms.utils, "run_command", return_value=(True, "not-json", "")),
            mock.patch.object(ms, "safe_print"),
        ):
            self.assertEqual(ms.get_inventory_data(), {})


class ParseTargetTest(unittest.TestCase):
    def setUp(self):
        self.inventory = {
            "_meta": {"hostvars": {"jara1": {"ansible_host": "10.0.0.1"}}},
        }

    def test_empty_and_cluster_inputs(self):
        self.assertEqual(ms.parse_target_input("   ", self.inventory), "")
        self.assertEqual(ms.parse_target_input(" A ", self.inventory), "a")
        self.assertEqual(ms.parse_target_input("B", self.inventory), "b")

    def test_known_alias_passthrough(self):
        self.assertEqual(ms.parse_target_input("jara1", self.inventory), "jara1")

    def test_ip_maps_to_alias(self):
        with mock.patch.object(ms.utils, "parse_ips", return_value=["10.0.0.1"]):
            self.assertEqual(ms.parse_target_input("1", self.inventory), "jara1")

    def test_unknown_ip_is_kept(self):
        with mock.patch.object(ms.utils, "parse_ips", return_value=["10.0.0.9"]):
            self.assertEqual(ms.parse_target_input("9", self.inventory), "10.0.0.9")

    def test_parse_failure_returns_original_input(self):
        with mock.patch.object(ms.utils, "parse_ips", side_effect=ValueError("bad")):
            self.assertEqual(ms.parse_target_input("nonsense", self.inventory), "nonsense")


class ExecuteAnsibleTest(unittest.TestCase):
    def setUp(self):
        self.patches = [
            mock.patch("common.ansible_ops.get_ansible_bin", return_value="ansible-playbook"),
            mock.patch("common.ansible_ops.get_inventory_file", return_value="/opt/hosts"),
            mock.patch("common.ansible_ops.get_ansible_env", return_value={"K": "V"}),
            mock.patch("modules.deploy.config.SERVICE_PLAYBOOK", "/opt/service.yml"),
            mock.patch("common.framework_config.get", return_value=120),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_batch_command_contains_extra_vars_and_timeout(self):
        with (
            mock.patch.object(ms.utils, "run_command", return_value=(True, "ok-out", "")) as runner,
            mock.patch.object(ms, "log_audit") as audit,
        ):
            ok, output = ms._execute_ansible("nacos", "status", target="a", batch_mode=True)

        self.assertTrue(ok)
        self.assertEqual(output, "ok-out")
        cmd = runner.call_args.args[0]
        self.assertEqual(cmd[0], "ansible-playbook")
        self.assertEqual(cmd[1], "/opt/service.yml")
        self.assertEqual(cmd[3], "/opt/hosts")
        extra = json.loads(cmd[5])
        self.assertEqual(extra, {"service": "nacos", "action": "status", "target": "a"})
        self.assertEqual(runner.call_args.kwargs["timeout"], 120)
        self.assertEqual(runner.call_args.kwargs["env"], {"K": "V"})
        audit.assert_called_once()

    def test_cluster_takes_precedence_over_target(self):
        with (
            mock.patch.object(ms.utils, "run_command", return_value=(True, "", "")) as runner,
            mock.patch.object(ms, "log_audit"),
        ):
            ms._execute_ansible("redis", "start", target="a", cluster="b", batch_mode=True)
        extra = json.loads(runner.call_args.args[0][5])
        self.assertEqual(extra, {"service": "redis", "action": "start", "cluster": "b"})

    def test_no_target_omits_target_extra_var(self):
        """target/cluster 都为空时不向 extra-vars 塞 target（视为全清单动作）。"""
        with (
            mock.patch.object(ms.utils, "run_command", return_value=(True, "", "")) as runner,
            mock.patch.object(ms, "log_audit"),
        ):
            ms._execute_ansible("nacos", "status", batch_mode=True)
        extra = json.loads(runner.call_args.args[0][5])
        self.assertEqual(extra, {"service": "nacos", "action": "status"})

    def test_interactive_cancel_skips_execution(self):
        with (
            mock.patch("builtins.input", return_value="n") as ask,
            mock.patch.object(ms.utils, "run_command") as runner,
            mock.patch.object(ms, "safe_print"),
        ):
            ok, output = ms._execute_ansible("nginx", "stop", target="a")
        self.assertFalse(ok)
        self.assertEqual(output, "用户取消")
        ask.assert_called_once()
        runner.assert_not_called()

    def test_interactive_confirmation_runs(self):
        with (
            mock.patch("builtins.input", return_value=""),
            mock.patch.object(ms.utils, "run_command", return_value=(True, "done", "")) as runner,
            mock.patch.object(ms, "log_audit"),
            mock.patch.object(ms, "safe_print"),
        ):
            ok, output = ms._execute_ansible("nginx", "start", target="a")
        self.assertTrue(ok)
        self.assertEqual(output, "done")
        runner.assert_called_once()

    def test_failure_prefers_stderr(self):
        with (
            mock.patch.object(
                ms.utils, "run_command", return_value=(False, "stdout-text", "stderr-text")
            ),
            mock.patch.object(ms, "log_audit"),
        ):
            ok, output = ms._execute_ansible("nacos", "start", cluster="a", batch_mode=True)
        self.assertFalse(ok)
        self.assertEqual(output, "stderr-text")

    def test_failure_without_stderr_returns_stdout(self):
        with (
            mock.patch.object(ms.utils, "run_command", return_value=(False, "stdout-text", "")),
            mock.patch.object(ms, "log_audit"),
        ):
            ok, output = ms._execute_ansible("nacos", "start", cluster="a", batch_mode=True)
        self.assertFalse(ok)
        self.assertEqual(output, "stdout-text")


class PromptTest(unittest.TestCase):
    def test_user_choice_retries_invalid_then_maps_action(self):
        with (
            mock.patch("builtins.input", side_effect=["5", "1"]),
            mock.patch.object(ms, "safe_print") as printer,
        ):
            self.assertEqual(ms._get_user_choice(), "start")
        self.assertTrue(any("无效选项" in call.args[0] for call in printer.call_args_list))

    def test_user_choice_exit_and_each_action(self):
        for answer, expected in (("4", None), ("2", "stop"), ("3", "status")):
            with (
                mock.patch("builtins.input", return_value=answer),
                mock.patch.object(ms, "safe_print"),
            ):
                self.assertEqual(ms._get_user_choice(), expected)

    def test_service_and_target_inputs_are_stripped(self):
        with (
            mock.patch("builtins.input", return_value="  nacos  "),
            mock.patch.object(ms, "safe_print"),
        ):
            self.assertEqual(ms._get_service_input(), "nacos")
        with (
            mock.patch("builtins.input", return_value="  10.0.0.1  "),
            mock.patch.object(ms, "safe_print"),
        ):
            self.assertEqual(ms._get_target_input(), "10.0.0.1")

    def test_parser_accepts_service_action_target_and_flags(self):
        with mock.patch.object(
            sys,
            "argv",
            [
                "service",
                "--batch",
                "--service",
                "redis",
                "--action",
                "stop",
                "--target",
                "a",
                "--cluster",
                "b",
                "--json",
                "--yes",
            ],
        ):
            args = ms._build_parser().parse_args()
        self.assertTrue(args.batch)
        self.assertEqual(args.service, "redis")
        self.assertEqual(args.action, "stop")
        self.assertEqual(args.target, "a")
        self.assertEqual(args.cluster, "b")
        self.assertTrue(args.json_mode)
        self.assertTrue(args.yes)


class ValidateBatchTest(unittest.TestCase):
    def test_requires_target_or_cluster(self):
        self.assertIn("必须指定", ms._validate_batch_request(None, None, "start", False))

    def test_stop_requires_explicit_yes(self):
        self.assertIn("--yes", ms._validate_batch_request("a", None, "stop", False))

    def test_stop_with_yes_and_normal_actions_pass(self):
        self.assertIsNone(ms._validate_batch_request("a", None, "stop", True))
        self.assertIsNone(ms._validate_batch_request(None, "a", "start", False))
        self.assertIsNone(ms._validate_batch_request("a", None, "status", False))


class BatchModeTest(unittest.TestCase):
    def _args(self, target="a", cluster=None, json_mode=False):
        return argparse.Namespace(
            service="nacos", action="status", target=target, cluster=cluster, json_mode=json_mode
        )

    def test_unresolvable_target_aborts_before_execution(self):
        formatter = mock.MagicMock()
        formatter.json_mode = False
        formatter.output_result.return_value = 1
        stderr = io.StringIO()
        with (
            mock.patch.object(ms, "parse_target_input", return_value=""),
            mock.patch.object(ms, "_execute_ansible") as execute,
            redirect_stderr(stderr),
        ):
            with self.assertRaises(SystemExit) as ctx:
                ms._run_batch_mode(self._args(), formatter, {})
        self.assertEqual(ctx.exception.code, 1)
        execute.assert_not_called()
        self.assertIn("解析结果为空", stderr.getvalue())

    def test_unresolvable_target_in_json_mode_records_error_without_exit(self):
        formatter = mock.MagicMock()
        formatter.json_mode = True
        formatter.output_result.return_value = 0
        with (
            mock.patch.object(ms, "parse_target_input", return_value=""),
            mock.patch.object(ms, "_execute_ansible") as execute,
        ):
            ms._run_batch_mode(self._args(json_mode=True), formatter, {})
        execute.assert_not_called()
        self.assertTrue(formatter.add_error.called)

    def test_cluster_target_is_forwarded(self):
        formatter = mock.MagicMock()
        formatter.json_mode = True
        formatter.output_result.return_value = 0
        with mock.patch.object(ms, "_execute_ansible", return_value=(True, "ok")) as execute:
            ms._run_batch_mode(self._args(target=None, cluster="b", json_mode=True), formatter, {})
        execute.assert_called_once_with("nacos", "status", None, "b", batch_mode=True)
        payload = formatter.success.call_args.kwargs["data"]
        self.assertEqual(payload["target"], "b")
        self.assertTrue(payload["success"])

    def test_failure_json_payload_and_error(self):
        formatter = mock.MagicMock()
        formatter.json_mode = True
        formatter.output_result.return_value = 1
        with (
            mock.patch.object(ms, "parse_target_input", return_value="a"),
            mock.patch.object(ms, "_execute_ansible", return_value=(False, "line1\nline2")),
        ):
            with self.assertRaises(SystemExit) as ctx:
                ms._run_batch_mode(self._args(json_mode=True), formatter, {})
        self.assertEqual(ctx.exception.code, 1)
        self.assertTrue(formatter.add_error.called)
        payload = formatter.set_data.call_args.args[0]
        self.assertFalse(payload["success"])
        self.assertEqual(payload["output"], "line1\nline2")

    def test_failure_with_empty_output_prints_only_error_line(self):
        """文本模式失败且 ansible 无输出时，只写错误行、不写空的输出块。"""
        formatter = mock.MagicMock()
        formatter.json_mode = False
        formatter.output_result.return_value = 0
        stderr = io.StringIO()
        with (
            mock.patch.object(ms, "parse_target_input", return_value="a"),
            mock.patch.object(ms, "_execute_ansible", return_value=(False, "")),
            redirect_stderr(stderr),
        ):
            ms._run_batch_mode(self._args(), formatter, {})
        formatter.add_error.assert_called_once()
        formatter.success.assert_not_called()
        self.assertIn("执行失败", stderr.getvalue())
        self.assertEqual(stderr.getvalue().count("\n"), 1)


class InteractiveModeTest(unittest.TestCase):
    def test_runs_one_action_and_quits(self):
        with (
            mock.patch.object(ms, "_get_user_choice", side_effect=["status", None]),
            mock.patch.object(ms, "_get_service_input", return_value="nacos"),
            mock.patch.object(ms, "_get_target_input", return_value="a"),
            mock.patch.object(ms, "parse_target_input", return_value="nacos_a"),
            mock.patch.object(ms, "_execute_ansible", return_value=(True, "ok-output")) as execute,
            mock.patch("builtins.input", return_value="q"),
            mock.patch.object(ms, "safe_print") as printer,
        ):
            ms._run_interactive_mode({})

        execute.assert_called_once_with("nacos", "status", "nacos_a")
        printed = "\n".join(call.args[0] for call in printer.call_args_list)
        self.assertIn("ok-output", printed)

    def test_empty_output_is_not_printed(self):
        """ansible 无输出且成功时不打印任何结果行。"""
        with (
            mock.patch.object(ms, "_get_user_choice", side_effect=["status", None]),
            mock.patch.object(ms, "_get_service_input", return_value="nacos"),
            mock.patch.object(ms, "_get_target_input", return_value=""),
            mock.patch.object(ms, "_execute_ansible", return_value=(True, "")) as execute,
            mock.patch("builtins.input", return_value="q"),
            mock.patch.object(ms, "safe_print") as printer,
        ):
            ms._run_interactive_mode({})
        execute.assert_called_once_with("nacos", "status", None)
        printer.assert_not_called()

    def test_non_quit_answer_continues_loop(self):
        """回车继续（非 q）后进入下一轮，最终由菜单退出。"""
        with (
            mock.patch.object(ms, "_get_user_choice", side_effect=["status", None]) as choice,
            mock.patch.object(ms, "_get_service_input", return_value="nacos"),
            mock.patch.object(ms, "_get_target_input", return_value=""),
            mock.patch.object(ms, "_execute_ansible", return_value=(True, "")) as execute,
            mock.patch("builtins.input", return_value="") as ask,
            mock.patch.object(ms, "safe_print"),
        ):
            ms._run_interactive_mode({})
        self.assertEqual(choice.call_count, 2)
        execute.assert_called_once()
        ask.assert_called_once()

    def test_failure_is_reported(self):
        with (
            mock.patch.object(ms, "_get_user_choice", side_effect=["start", None]),
            mock.patch.object(ms, "_get_service_input", return_value="redis"),
            mock.patch.object(ms, "_get_target_input", return_value=""),
            mock.patch.object(ms, "_execute_ansible", return_value=(False, "boom")),
            mock.patch("builtins.input", return_value="q"),
            mock.patch.object(ms, "safe_print") as printer,
        ):
            ms._run_interactive_mode({})
        printed = "\n".join(call.args[0] for call in printer.call_args_list)
        self.assertIn("boom", printed)
        self.assertIn("执行失败", printed)

    def test_keyboard_interrupt_and_unexpected_exception_exit_loop(self):
        with mock.patch.object(ms, "_get_user_choice", side_effect=KeyboardInterrupt):
            ms._run_interactive_mode({})
        with (
            mock.patch.object(
                ms, "_get_user_choice", side_effect=[RuntimeError("x"), KeyboardInterrupt]
            ),
            mock.patch.object(ms, "safe_print") as printer,
        ):
            ms._run_interactive_mode({})
        self.assertIn("执行时异常", printer.call_args.args[0])


class MainTest(unittest.TestCase):
    def _run(self, argv):
        with (
            mock.patch.object(sys, "argv", ["service", *argv]),
            mock.patch.object(ms, "get_inventory_data", return_value={}),
            mock.patch.object(ms, "create_formatter") as formatter_factory,
            mock.patch.object(ms, "_run_batch_mode") as batch,
            mock.patch.object(ms, "_run_interactive_mode") as interactive,
            mock.patch.object(ms, "safe_print"),
            mock.patch("common.utils.safe_print"),
        ):
            formatter_factory.return_value.output_result.return_value = 0
            try:
                ms.main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, batch, interactive

    def test_batch_missing_service_fails_fast(self):
        code, batch, interactive = self._run(["--batch", "--action", "status"])
        self.assertEqual(code, 2)
        batch.assert_not_called()
        interactive.assert_not_called()

    def test_batch_stop_without_yes_fails(self):
        code, batch, _ = self._run(
            ["--batch", "--service", "nacos", "--action", "stop", "--target", "a"]
        )
        self.assertEqual(code, 2)
        batch.assert_not_called()

    def test_batch_valid_request_dispatches(self):
        code, batch, interactive = self._run(
            ["--batch", "--service", "nacos", "--action", "status", "--target", "a"]
        )
        self.assertEqual(code, 0)
        batch.assert_called_once()
        interactive.assert_not_called()

    def test_interactive_mode_is_default(self):
        code, batch, interactive = self._run([])
        self.assertEqual(code, 0)
        interactive.assert_called_once()
        batch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
