#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""``xhm remote``（``xhm/remote_cmd.py``）关键路径测试。

补齐的是登记表/args 解析之外真正落地执行的那一段：

1. ``--help`` / 未知子命令的文案与退出码；
2. ansible-playbook 定位（配置路径不可执行时必须明确报错，不静默降级）；
3. 命令构造：清单 ``-i``、extra vars JSON（含引号/分号原样传递）、
   ``-e`` 打印脱敏（口令等不进终端/流水线日志）；
4. 执行前校验：playbook/清单/可执行文件缺失时返回 1 且不启动子进程；
5. 环境与超时：TTY 下打开 ANSI 颜色、``playbook_timeout`` 非法值回落 600。

所有外部边界（ansible 路径、配置文件、子进程）均 mock；playbook 与清单
文件用 tempfile 临时创建并清理，不触网、不依赖本机 ansible。
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import xhm.remote_cmd as remote_cmd


class _TtyStringIO(io.StringIO):
    """``isatty()`` 为 True 的 stdout 替身（模拟交互终端）。"""

    def isatty(self):
        return True


def _capture_run(argv):
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = remote_cmd.run(list(argv))
    return rc, out.getvalue(), err.getvalue()


class HelpAndUnknownSubcommandTest(unittest.TestCase):
    def test_no_arguments_prints_usage_and_exits_2(self):
        rc, out, _err = _capture_run([])
        self.assertEqual(rc, 2)
        self.assertIn("远程操作（经 ansible-playbook 执行）", out)
        self.assertIn("xhm remote cmd", out)

    def test_help_variants_exit_0(self):
        for argv in (["-h"], ["--help"], ["help"]):
            with self.subTest(argv=argv):
                rc, out, _err = _capture_run(argv)
                self.assertEqual(rc, 0)
                self.assertIn("远程操作（经 ansible-playbook 执行）", out)

    def test_unknown_subcommand_reports_name_and_usage(self):
        rc, out, err = _capture_run(["nope"])
        self.assertEqual(rc, 2)
        self.assertIn("未知子命令: nope", err)
        # 未知子命令的用法提示与错误一起走 stderr
        self.assertIn("远程操作（经 ansible-playbook 执行）", err)
        self.assertEqual(out, "")


class ResolvePlaybookTest(unittest.TestCase):
    def test_executable_configured_bin_is_returned(self):
        with (
            mock.patch(
                "common.ansible_ops.get_ansible_bin", return_value="/opt/ansible-playbook"
            ) as get_bin,
            mock.patch("common.ansible_ops.is_executable", return_value=True) as executable,
        ):
            self.assertEqual(remote_cmd._resolve_ansible_playbook(), "/opt/ansible-playbook")
        get_bin.assert_called_once_with("playbook")
        executable.assert_called_once_with("/opt/ansible-playbook")

    def test_non_executable_configured_bin_returns_none(self):
        with (
            mock.patch("common.ansible_ops.get_ansible_bin", return_value="/nope/ansible-playbook"),
            mock.patch("common.ansible_ops.is_executable", return_value=False),
        ):
            self.assertIsNone(remote_cmd._resolve_ansible_playbook())


class RunPlaybookTest(unittest.TestCase):
    """``_run_playbook``：命令构造、校验、脱敏、环境与超时。"""

    def setUp(self):
        self.workdir = tempfile.mkdtemp(prefix="xhm_remote_cmd_")
        self.addCleanup(shutil.rmtree, self.workdir, True)
        self.playbook = os.path.join(self.workdir, "remote_command.yml")
        self.inventory = os.path.join(self.workdir, "hosts.yml")

    def _make(self, path, exists):
        if exists:
            with open(path, "w", encoding="utf-8"):
                pass
        return path

    def _call(
        self,
        *,
        extra_vars=None,
        playbook_exists=True,
        inventory_exists=True,
        binary="/opt/ansible-playbook",
        timeout_cfg=600,
        stream_rc=0,
        tty=False,
    ):
        playbook = self._make(self.playbook, playbook_exists)
        inventory = self._make(self.inventory, inventory_exists)
        op = SimpleNamespace(playbook="command")
        out = _TtyStringIO() if tty else io.StringIO()
        err = io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch("common.ansible_ops.get_playbook_op_path", return_value=playbook)
            )
            stack.enter_context(
                mock.patch("common.ansible_ops.get_inventory_file", return_value=inventory)
            )
            stack.enter_context(
                mock.patch(
                    "common.ansible_ops.get_ansible_bin", return_value="/opt/ansible-playbook"
                )
            )
            stack.enter_context(
                mock.patch(
                    "common.ansible_ops.get_ansible_env",
                    side_effect=lambda: {"LC_ALL": "C.UTF-8"},
                )
            )
            stack.enter_context(mock.patch("common.framework_config.get", return_value=timeout_cfg))
            stack.enter_context(
                mock.patch.object(remote_cmd, "_resolve_ansible_playbook", return_value=binary)
            )
            stream = stack.enter_context(
                mock.patch("common.utils.run_command_streaming", return_value=stream_rc)
            )
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            rc = remote_cmd._run_playbook(
                op, {"target": "jar_a"} if extra_vars is None else extra_vars
            )
        return {
            "rc": rc,
            "out": out.getvalue(),
            "err": err.getvalue(),
            "stream": stream,
            "playbook": playbook,
            "inventory": inventory,
        }

    def test_builds_inventory_and_json_extra_vars(self):
        result = self._call(extra_vars={"target": "jar_a", "cmd": "echo hi"})
        self.assertEqual(result["rc"], 0)
        self.assertEqual(result["err"], "")
        cmd = result["stream"].call_args.args[0]
        self.assertEqual(cmd[:4], ["/opt/ansible-playbook", self.playbook, "-i", self.inventory])
        self.assertEqual(cmd[4], "-e")
        self.assertEqual(json.loads(cmd[5]), {"target": "jar_a", "cmd": "echo hi"})
        self.assertTrue(result["out"].startswith("[*] "))

    def test_quotes_and_semicolons_survive_in_extra_vars_json(self):
        shell_cmd = 'sh -c "export X=1; echo $X"'
        result = self._call(extra_vars={"target": "jar_a", "cmd": shell_cmd})
        cmd = result["stream"].call_args.args[0]
        self.assertEqual(json.loads(cmd[5])["cmd"], shell_cmd)
        # 打印的 -e JSON 里也保留原始载荷（无敏感键，不脱敏）
        self.assertIn("export X=1; echo $X", result["out"])

    def test_sensitive_values_redacted_in_display_but_kept_for_execution(self):
        extra = {"target": "jar_a", "cmd": "echo hi", "password": "s3cret"}
        result = self._call(extra_vars=extra)
        self.assertNotIn("s3cret", result["out"])
        self.assertIn("***", result["out"])
        # 真正交给 ansible 的 JSON 仍是真实值（否则远程认证会失败）
        executed = json.loads(result["stream"].call_args.args[0][5])
        self.assertEqual(executed["password"], "s3cret")

    def test_env_and_default_timeout_passed_to_streaming(self):
        result = self._call()
        kwargs = result["stream"].call_args.kwargs
        self.assertNotIn("ANSIBLE_FORCE_COLOR", kwargs["env"])
        self.assertEqual(kwargs["timeout"], 600)
        self.assertEqual(kwargs["env"]["LC_ALL"], "C.UTF-8")

    def test_tty_enables_ansi_force_color(self):
        result = self._call(tty=True)
        self.assertEqual(result["stream"].call_args.kwargs["env"]["ANSIBLE_FORCE_COLOR"], "1")

    def test_numeric_timeout_string_is_used(self):
        result = self._call(timeout_cfg="120")
        self.assertEqual(result["stream"].call_args.kwargs["timeout"], 120)

    def test_invalid_timeout_falls_back_to_600(self):
        for bad in ("10m", None, object()):
            with self.subTest(bad=repr(bad)):
                self.playbook = os.path.join(self.workdir, "remote_command.yml")
                result = self._call(timeout_cfg=bad)
                self.assertEqual(result["stream"].call_args.kwargs["timeout"], 600)

    def test_streaming_exit_code_is_returned(self):
        result = self._call(stream_rc=7)
        self.assertEqual(result["rc"], 7)

    def test_missing_playbook_returns_1_without_subprocess(self):
        result = self._call(playbook_exists=False)
        self.assertEqual(result["rc"], 1)
        self.assertIn("playbook 不存在", result["err"])
        self.assertIn(self.playbook, result["err"])
        result["stream"].assert_not_called()

    def test_missing_ansible_binary_returns_1_without_subprocess(self):
        result = self._call(binary=None)
        self.assertEqual(result["rc"], 1)
        self.assertIn("找不到 ansible-playbook", result["err"])
        self.assertIn("framework.yaml ansible.playbook_bin=/opt/ansible-playbook", result["err"])
        result["stream"].assert_not_called()

    def test_missing_inventory_returns_1_without_subprocess(self):
        result = self._call(inventory_exists=False)
        self.assertEqual(result["rc"], 1)
        self.assertIn("清单文件不存在", result["err"])
        self.assertIn(self.inventory, result["err"])
        result["stream"].assert_not_called()


class RunIntegrationTest(unittest.TestCase):
    """从 ``run()`` 走到 ``_run_playbook``：extra vars 组装 + 审计收尾。"""

    def test_cmd_subcommand_builds_extra_vars_and_audits(self):
        workdir = tempfile.mkdtemp(prefix="xhm_remote_run_")
        self.addCleanup(shutil.rmtree, workdir, True)
        playbook = os.path.join(workdir, "remote_command.yml")
        inventory = os.path.join(workdir, "hosts.yml")
        for path in (playbook, inventory):
            with open(path, "w", encoding="utf-8"):
                pass
        out = io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch("common.ansible_ops.get_playbook_op_path", return_value=playbook)
            )
            stack.enter_context(
                mock.patch("common.ansible_ops.get_inventory_file", return_value=inventory)
            )
            stack.enter_context(
                mock.patch(
                    "common.ansible_ops.get_ansible_bin", return_value="/opt/ansible-playbook"
                )
            )
            stack.enter_context(
                mock.patch("common.ansible_ops.get_ansible_env", return_value={"LC_ALL": "C.UTF-8"})
            )
            stack.enter_context(mock.patch("common.framework_config.get", return_value=600))
            stack.enter_context(
                mock.patch.object(
                    remote_cmd, "_resolve_ansible_playbook", return_value="/opt/ansible-playbook"
                )
            )
            stack.enter_context(
                mock.patch("common.host_target.normalize_host_token", side_effect=lambda t: t)
            )
            stream = stack.enter_context(
                mock.patch("common.utils.run_command_streaming", return_value=0)
            )
            audit = stack.enter_context(mock.patch("common.audit.log_audit"))
            stack.enter_context(contextlib.redirect_stdout(out))
            rc = remote_cmd.run(["cmd", "jar_a", "echo hi"])
        self.assertEqual(rc, 0)
        executed = json.loads(stream.call_args.args[0][5])
        self.assertEqual(executed, {"target": "jar_a", "cmd": "echo hi"})
        self.assertTrue(out.getvalue().startswith("[*] "))
        kwargs = audit.call_args.kwargs
        self.assertEqual(kwargs["action"], "remote.cmd")
        self.assertEqual(kwargs["target"], "jar_a")
        self.assertTrue(kwargs["ok"])
        self.assertEqual(kwargs["detail"], "rc=0")


class NormalizeTargetsTest(unittest.TestCase):
    def test_only_target_keys_are_normalized(self):
        def fake(token):
            return {"10.0.0.1": "host1", "10.0.0.2": "host2"}.get(token, token)

        with mock.patch("common.host_target.normalize_host_token", side_effect=fake):
            resolved = remote_cmd._normalize_targets(
                {
                    "target": "10.0.0.1",
                    "src_host": "10.0.0.2",
                    "dest_host": "group",
                    "cmd": "10.0.0.1",
                }
            )
        self.assertEqual(resolved["target"], "host1")
        self.assertEqual(resolved["src_host"], "host2")
        self.assertEqual(resolved["dest_host"], "group")
        self.assertEqual(resolved["cmd"], "10.0.0.1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
