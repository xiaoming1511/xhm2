# -*- coding: utf-8 -*-
"""run_ansible（JAR 服务管理）关键路径测试。

inventory、ansible-playbook 与用户交互全部 mock：
- target 归一化（集群 / 角色 / 别名 / IP）；
- action 对应的 playbook 输出过滤与 extra-vars 构造；
- 批量安全校验、失败退出码与交互模式异常处理。
"""

import argparse
import json
import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.deploy.run_ansible import run_ansible as ra


class ValidateJarsTest(unittest.TestCase):
    def test_accepts_safe_names(self):
        ra._validate_jars(["a.jar", "b_2.jar", "c-1.jar"])
        ra._validate_jars([])
        ra._validate_jars(None)

    def test_rejects_shell_metacharacters(self):
        for bad in ("a b.jar", "a;rm.jar", "$(x).jar", "'q'.jar", "../x.jar"):
            with self.assertRaises(ra.utils.ValidationError):
                ra._validate_jars([bad])


class InventoryTest(unittest.TestCase):
    def test_playbook_path_from_config(self):
        with mock.patch("modules.deploy.config.JAR_PLAYBOOK", "/opt/jar.yml"):
            self.assertEqual(ra._get_playbook_path(), "/opt/jar.yml")

    def test_inventory_success(self):
        payload = {"_meta": {"hostvars": {}}}
        with (
            mock.patch("common.ansible_ops.get_ansible_bin", return_value="ansible-inventory"),
            mock.patch("common.ansible_ops.get_inventory_file", return_value="/opt/hosts"),
            mock.patch("common.ansible_ops.get_ansible_env", return_value={"X": "1"}),
            mock.patch.object(
                ra.utils, "run_command", return_value=(True, json.dumps(payload), "")
            ),
        ):
            self.assertEqual(ra.get_inventory_data(), payload)

    def test_inventory_command_failure_raises(self):
        with (
            mock.patch("common.ansible_ops.get_ansible_bin", return_value="ansible-inventory"),
            mock.patch("common.ansible_ops.get_inventory_file", return_value="/opt/hosts"),
            mock.patch("common.ansible_ops.get_ansible_env", return_value={}),
            mock.patch.object(ra.utils, "run_command", return_value=(False, "", "boom")),
        ):
            with self.assertRaises(ra.utils.ValidationError) as ctx:
                ra.get_inventory_data()
        self.assertIn("boom", str(ctx.exception))

    def test_inventory_exception_wrapped(self):
        with mock.patch(
            "common.ansible_ops.get_ansible_bin", side_effect=ra.utils.XhmError("no ansible")
        ):
            with self.assertRaises(ra.utils.ValidationError) as ctx:
                ra.get_inventory_data()
        self.assertIn("获取 Ansible 资产数据失败", str(ctx.exception))


class ParseIpInputTest(unittest.TestCase):
    def setUp(self):
        self.inventory = {
            "_meta": {"hostvars": {"jara1": {"ansible_host": "10.0.0.1"}}},
            "jar_a": {"hosts": ["jara1"]},
        }

    def test_empty_and_cluster_and_role(self):
        self.assertEqual(ra.parse_ip_input("", self.inventory), "")
        self.assertEqual(ra.parse_ip_input(" A ", self.inventory), "cluster_a")
        self.assertEqual(ra.parse_ip_input("B", self.inventory), "cluster_b")
        self.assertEqual(ra.parse_ip_input("gateway", self.inventory), "role_gateway")

    def test_alias_and_group_pass_through(self):
        self.assertEqual(ra.parse_ip_input("jara1", self.inventory), "jara1")
        self.assertEqual(ra.parse_ip_input("jar_a", self.inventory), "jar_a")

    def test_short_ip_resolves_to_alias(self):
        with mock.patch.object(ra.utils, "parse_ips", return_value=["10.0.0.1"]):
            self.assertEqual(ra.parse_ip_input("1", self.inventory), "jara1")

    def test_unparseable_ip_returns_empty(self):
        with mock.patch.object(ra.utils, "parse_ips", side_effect=ValueError("bad")):
            self.assertEqual(ra.parse_ip_input("nonsense", self.inventory), "")

    def test_alias_map_and_resolve_helpers(self):
        hostvars = {"a": {"ansible_host": "1.1.1.1"}, "b": {}, "c": {"ansible_host": "1.1.1.3"}}
        self.assertEqual(ra._build_ip_alias_map(hostvars), {"1.1.1.1": "a", "1.1.1.3": "c"})
        with mock.patch.object(ra.utils, "parse_ips", return_value=["1.1.1.1", "1.1.1.9"]):
            self.assertEqual(ra._resolve_ip_targets("x", {"1.1.1.1": "a"}), "a,1.1.1.9")


class TaskBlockTest(unittest.TestCase):
    def test_skip_task_detection(self):
        self.assertFalse(ra._should_skip_task("ok: [h]", ["执行停止任务"]))
        self.assertTrue(ra._should_skip_task("TASK [执行停止任务] ***", ["执行停止任务"]))
        lines = ["TASK [a]", "TASK [b]", "PLAY RECAP ***"]
        self.assertEqual(ra._skip_to_next_task(lines, 0), 1)
        self.assertEqual(ra._skip_to_next_task(lines, 1), 2)

    def test_empty_output(self):
        self.assertEqual(ra.extract_task_block("", "status"), "未获取到输出内容。")

    def test_no_matching_task_returns_completion_message(self):
        output = "PLAY [x]\nok: [h]\nPLAY RECAP ***"
        self.assertEqual(ra.extract_task_block(output, "status"), "执行完成。")

    def test_status_task_keeps_target_block_and_drops_skipped_include(self):
        output = "\n".join(
            [
                "TASK [Include status tasks] ***",
                "included-noise",
                "TASK [显示运行状态] ***",
                "changed: [h]",
                "TASK [Include stop tasks] ***",
                "include-noise",
                "skipped-after-include",
                "PLAY RECAP ***",
                "recap-line",
            ]
        )
        result = ra.extract_task_block(output, "status")
        self.assertIn("显示运行状态", result)
        self.assertIn("changed: [h]", result)
        self.assertIn("PLAY RECAP", result)
        self.assertNotIn("include-noise", result)
        self.assertNotIn("included-noise", result)

    def test_start_and_stop_keywords(self):
        output = "TASK [显示启动验证结果] ***\nok\nPLAY RECAP ***"
        self.assertIn("显示启动验证结果", ra.extract_task_block(output, "start"))
        output = "TASK [显示停止结果] ***\nok\nPLAY RECAP ***"
        self.assertIn("显示停止结果", ra.extract_task_block(output, "stop"))


class AvailableJarsTest(unittest.TestCase):
    def test_hostvars_all_apps_and_group_vars_fallback(self):
        hostvars = {
            "h1": {
                "all_apps": [{"jar": "a.jar"}, {"jar": ""}, "bad"],
            }
        }
        inventory = {
            "_meta": {"hostvars": hostvars},
            "jar_a": {
                "hosts": ["h1"],
                "vars": {"apps_base": [{"jar": "b.jar"}], "apps_role_x": [{"jar": "c.jar"}]},
            },
        }
        self.assertEqual(ra._extract_available_jars("h1", inventory), {"a.jar", "b.jar", "c.jar"})

    def test_first_target_in_comma_list_is_used(self):
        inventory = {
            "_meta": {"hostvars": {"h1": {"apps_base": [{"jar": "a.jar"}]}, "h2": {"jar": "no"}}},
        }
        self.assertEqual(ra._extract_available_jars("h1,h2", inventory), {"a.jar"})

    def test_no_apps_returns_empty(self):
        self.assertEqual(ra._extract_available_jars("missing", {"_meta": {"hostvars": {}}}), set())

    def test_display_jars_list(self):
        with mock.patch.object(ra, "safe_print") as printer:
            ra._display_jars_list({"b.jar", "a.jar"})
        text = "\n".join(call.args[0] for call in printer.call_args_list)
        self.assertIn("a.jar", text)
        self.assertIn("b.jar", text)
        with mock.patch.object(ra, "safe_print") as printer:
            ra._display_jars_list(set())
        self.assertIn("未在变量中检测到", printer.call_args_list[-2].args[0])


class JarInputTest(unittest.TestCase):
    def test_status_does_not_prompt(self):
        with mock.patch("builtins.input") as ask:
            self.assertEqual(ra.get_jars_input("status", "h", {}), [])
        ask.assert_not_called()

    def test_prompt_parses_space_separated_names(self):
        with (
            mock.patch.object(ra, "_extract_available_jars", return_value=set()),
            mock.patch.object(ra, "_display_jars_list"),
            mock.patch.object(ra, "safe_print"),
            mock.patch("builtins.input", return_value="a.jar b.jar"),
        ):
            self.assertEqual(ra.get_jars_input("start", "h", {}), ["a.jar", "b.jar"])

    def test_empty_prompt_means_all(self):
        with (
            mock.patch.object(ra, "_extract_available_jars", return_value=set()),
            mock.patch.object(ra, "_display_jars_list"),
            mock.patch.object(ra, "safe_print"),
            mock.patch("builtins.input", return_value=""),
        ):
            self.assertEqual(ra.get_jars_input("stop", "h", {}), [])


class PromptTest(unittest.TestCase):
    def test_user_choice_mapping(self):
        with mock.patch.object(ra, "safe_print"):
            with mock.patch("builtins.input", return_value="4"):
                self.assertEqual(ra._get_user_choice(), "quit")
            with mock.patch("builtins.input", return_value="5"):
                self.assertIsNone(ra._get_user_choice())
            for answer, expected in (("1", "start"), ("2", "stop"), ("3", "status")):
                with mock.patch("builtins.input", return_value=answer):
                    self.assertEqual(ra._get_user_choice(), expected)

    def test_target_input_is_stripped(self):
        with mock.patch.object(ra, "safe_print"), mock.patch("builtins.input", return_value=" a "):
            self.assertEqual(ra._get_target_input(), "a")


class ExecuteAnsibleTest(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch("common.ansible_ops.get_ansible_bin", return_value="ansible-playbook"),
            mock.patch("common.ansible_ops.get_inventory_file", return_value="/opt/hosts"),
            mock.patch("common.ansible_ops.get_ansible_env", return_value={"K": "V"}),
            mock.patch("modules.deploy.config.JAR_PLAYBOOK", "/opt/jar.yml"),
            mock.patch("common.framework_config.get", return_value=90),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_batch_command_and_extra_vars(self):
        with (
            mock.patch.object(
                ra.utils, "run_command", return_value=(True, "raw-output", "")
            ) as runner,
            mock.patch.object(ra, "extract_task_block", return_value="filtered"),
        ):
            ok, output = ra._execute_ansible("start", "cluster_a", ["a.jar"], batch_mode=True)
        self.assertTrue(ok)
        self.assertEqual(output, "filtered")
        cmd = runner.call_args.args[0]
        self.assertEqual(cmd[0], "ansible-playbook")
        self.assertEqual(cmd[1], "/opt/jar.yml")
        extra = json.loads(cmd[5])
        self.assertEqual(
            extra, {"svc_action": "start", "target": "cluster_a", "target_jars": ["a.jar"]}
        )
        self.assertEqual(cmd[6:], ["-l", "cluster_a"])
        self.assertEqual(runner.call_args.kwargs["timeout"], 90)

    def test_no_jars_omits_target_jars(self):
        with (
            mock.patch.object(ra.utils, "run_command", return_value=(True, "", "")) as runner,
            mock.patch.object(ra, "extract_task_block", return_value="x"),
        ):
            ra._execute_ansible("status", "a", [], batch_mode=True)
        extra = json.loads(runner.call_args.args[0][5])
        self.assertNotIn("target_jars", extra)

    def test_invalid_jar_never_runs_ansible(self):
        with mock.patch.object(ra.utils, "run_command") as runner:
            with self.assertRaises(ra.utils.ValidationError):
                ra._execute_ansible("start", "a", ["bad name"], batch_mode=True)
        runner.assert_not_called()

    def test_interactive_cancel(self):
        with (
            mock.patch("builtins.input", return_value="n"),
            mock.patch.object(ra, "safe_print") as printer,
            mock.patch.object(ra.utils, "run_command") as runner,
        ):
            ok, output = ra._execute_ansible("stop", "a", [])
        self.assertFalse(ok)
        self.assertEqual(output, "用户取消")
        runner.assert_not_called()
        self.assertIn("执行命令", printer.call_args.args[0])

    def test_failure_returns_stderr_without_filtering(self):
        with (
            mock.patch.object(ra.utils, "run_command", return_value=(False, "stdout", "stderr")),
            mock.patch.object(ra, "extract_task_block") as extract,
        ):
            ok, output = ra._execute_ansible("stop", "a", [], batch_mode=True)
        self.assertFalse(ok)
        self.assertEqual(output, "stderr")
        extract.assert_not_called()


class BatchModeTest(unittest.TestCase):
    def _args(self, target="a", action="status", yes=False, jars=None):
        return argparse.Namespace(target=target, action=action, jars=jars, yes=yes)

    def test_unresolved_target_raises(self):
        with mock.patch.object(ra, "parse_ip_input", return_value=""):
            with self.assertRaises(ra.utils.ValidationError) as ctx:
                ra._run_batch_mode(self._args(), {}, mock.MagicMock())
        self.assertIn("目标解析失败", str(ctx.exception))

    def test_stop_requires_yes(self):
        with (
            mock.patch.object(ra, "parse_ip_input", return_value="a"),
            mock.patch.object(ra, "_execute_ansible") as execute,
        ):
            with self.assertRaises(ra.utils.ValidationError) as ctx:
                ra._run_batch_mode(self._args(action="stop"), {}, mock.MagicMock())
        self.assertIn("--yes", str(ctx.exception))
        execute.assert_not_called()

    def test_success_payload(self):
        fmt = mock.MagicMock()
        fmt.output_result.return_value = 0
        with (
            mock.patch.object(ra, "parse_ip_input", return_value="cluster_a"),
            mock.patch.object(ra, "_execute_ansible", return_value=(True, "ok")),
            mock.patch.object(ra, "_validate_jars"),
        ):
            ra._run_batch_mode(self._args(), {}, fmt)
        payload = fmt.success.call_args.kwargs["data"]
        self.assertEqual(payload["target"], "cluster_a")
        self.assertTrue(payload["success"])
        fmt.error.assert_not_called()

    def test_failure_uses_last_output_line_and_exits(self):
        fmt = mock.MagicMock()
        fmt.output_result.return_value = 1
        with (
            mock.patch.object(ra, "parse_ip_input", return_value="a"),
            mock.patch.object(ra, "_execute_ansible", return_value=(False, "line1\nboom")),
            mock.patch.object(ra, "_validate_jars"),
        ):
            with self.assertRaises(SystemExit) as ctx:
                ra._run_batch_mode(self._args(action="start"), {}, fmt)
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("boom", fmt.error.call_args.args[0])
        self.assertFalse(fmt.success.called)


class InteractiveModeTest(unittest.TestCase):
    def _run(
        self, choices, target="a", parse="a", jars=None, execute=(True, "ok"), stdin_isatty=True
    ):
        with (
            mock.patch.object(ra._sys, "stdin") as stdin,
            mock.patch.object(ra, "_get_user_choice", side_effect=choices),
            mock.patch.object(ra, "_get_target_input", return_value=target),
            mock.patch.object(ra, "parse_ip_input", return_value=parse),
            mock.patch.object(ra, "get_jars_input", return_value=jars or []),
            mock.patch.object(ra, "_execute_ansible", return_value=execute) as execute_call,
            mock.patch("builtins.input", return_value="q"),
            mock.patch.object(ra, "safe_print") as printer,
        ):
            stdin.isatty.return_value = stdin_isatty
            ra._run_interactive_mode({})
        return execute_call, printer

    def test_non_tty_is_rejected(self):
        with mock.patch.object(ra._sys, "stdin") as stdin:
            stdin.isatty.return_value = False
            with self.assertRaises(ra.utils.ValidationError) as ctx:
                ra._run_interactive_mode({})
        self.assertIn("需要终端", str(ctx.exception))

    def test_one_action_then_quit(self):
        execute, printer = self._run(["status", "quit"])
        execute.assert_called_once()
        text = "\n".join(str(call.args[0]) for call in printer.call_args_list)
        self.assertIn("[当前操作]: STATUS", text)
        self.assertIn("ok", text)

    def test_invalid_choice_reprompts(self):
        _execute, printer = self._run([None, "quit"])
        text = "\n".join(str(call.args[0]) for call in printer.call_args_list)
        self.assertIn("无效选择", text)

    def test_empty_target_continues(self):
        execute, _ = self._run(["status", "quit"], target="")
        execute.assert_not_called()

    def test_unresolved_target_is_rejected(self):
        execute, printer = self._run(["status", "quit"], parse="")
        execute.assert_not_called()
        text = "\n".join(str(call.args[0]) for call in printer.call_args_list)
        self.assertIn("解析失败", text)

    def test_execution_failure_is_reported(self):
        _execute, printer = self._run(["start", "quit"], execute=(False, "boom"))
        text = "\n".join(str(call.args[0]) for call in printer.call_args_list)
        self.assertIn("执行失败", text)
        self.assertIn("boom", text)

    def test_eof_and_runtime_exception_exit_loop(self):
        with (
            mock.patch.object(ra._sys, "stdin") as stdin,
            mock.patch.object(ra, "_get_user_choice", side_effect=EOFError),
        ):
            stdin.isatty.return_value = True
            ra._run_interactive_mode({})
        with (
            mock.patch.object(ra._sys, "stdin") as stdin,
            mock.patch.object(ra, "_get_user_choice", side_effect=[RuntimeError("x"), "quit"]),
            mock.patch.object(ra, "safe_print") as printer,
        ):
            stdin.isatty.return_value = True
            ra._run_interactive_mode({})
        self.assertIn("运行时异常", printer.call_args.args[0])


class MainTest(unittest.TestCase):
    def _run(self, argv):
        fmt = mock.MagicMock()
        with (
            mock.patch.object(sys, "argv", ["run_ansible.py", *argv]),
            mock.patch.object(ra, "get_inventory_data", return_value={}),
            mock.patch("common.output.create_formatter", return_value=fmt),
            mock.patch.object(ra, "_run_batch_mode") as batch,
            mock.patch.object(ra, "_run_interactive_mode") as interactive,
            mock.patch("common.utils.safe_print"),
        ):
            try:
                ra.main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, batch, interactive

    def test_batch_missing_action_or_target_fails_fast(self):
        code, batch, _ = self._run(["--batch", "--action", "start"])
        self.assertEqual(code, 2)
        batch.assert_not_called()

    def test_batch_valid_dispatches(self):
        code, batch, interactive = self._run(
            ["--batch", "--action", "start", "--target", "a", "--jars", "a.jar"]
        )
        self.assertEqual(code, 0)
        batch.assert_called_once()
        interactive.assert_not_called()

    def test_interactive_is_default(self):
        code, batch, interactive = self._run([])
        self.assertEqual(code, 0)
        interactive.assert_called_once()
        batch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
