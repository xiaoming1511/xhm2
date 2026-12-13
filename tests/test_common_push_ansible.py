# -*- coding: utf-8 -*-
"""文件推送与 Ansible 操作封装的关键路径测试。

推送：本地复制/SCP 的成功、源缺失、目录创建失败、传输失败、chmod 失败，
管理器错误隔离与日志落盘。Ansible：playbook 注册表、可执行文件/环境、
命令行拼装、退出码透传、清理参数安全校验。子进程与 SSH 全部 mock。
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

from common import ansible_ops, push


class LocalCopyChannelTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_push_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.src = os.path.join(self.work, "report.txt")
        with open(self.src, "w", encoding="utf-8") as handle:
            handle.write("data")

    def test_validate_empty_dir(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertFalse(push.LocalCopyChannel("").validate())
        self.assertIn("目标目录为空", out.getvalue())
        self.assertTrue(push.LocalCopyChannel(self.work).validate())

    def test_missing_source(self):
        result = push.LocalCopyChannel(self.work).push(os.path.join(self.work, "no.txt"))
        self.assertFalse(result.success)
        self.assertIn("源文件不存在", result.message)

    def test_copy_success_applies_mode_to_copy_only(self):
        dest = os.path.join(self.work, "out")
        result = push.LocalCopyChannel(dest, file_mode=0o750).push(self.src)
        self.assertTrue(result.success, result.message)
        self.assertEqual(result.channel, "local")
        self.assertEqual(result.message, os.path.join(dest, "report.txt"))
        if os.name != "nt":
            self.assertEqual(os.stat(os.path.join(dest, "report.txt")).st_mode & 0o777, 0o750)
            self.assertNotEqual(os.stat(self.src).st_mode & 0o777, 0o750)

    def test_ensure_dir_failure(self):
        out = io.StringIO()
        with (
            mock.patch.object(push, "ensure_dir", side_effect=OSError("deny")),
            redirect_stdout(out),
        ):
            result = push.LocalCopyChannel("/x").push(self.src)
        self.assertFalse(result.success)
        self.assertIn("创建目录失败", result.message)

    def test_copy_failure(self):
        with mock.patch.object(push, "run_command", return_value=(False, "", "cp error")):
            result = push.LocalCopyChannel(self.work).push(self.src)
        self.assertFalse(result.success)
        self.assertIn("cp error", result.message)

    def test_chmod_failure_is_partial_success(self):
        dest = os.path.join(self.work, "out")
        with mock.patch.object(push.os, "chmod", side_effect=OSError("deny")):
            result = push.LocalCopyChannel(dest, file_mode=0o644).push(self.src)
        self.assertTrue(result.success)
        self.assertIn("chmod 失败", result.message)


class ScpChannelTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_scp_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.src = os.path.join(self.work, "report.txt")
        with open(self.src, "w", encoding="utf-8") as handle:
            handle.write("data")

    def test_validate(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertFalse(push.ScpChannel("", "/x").validate())
            self.assertFalse(push.ScpChannel("h", "").validate())
        self.assertTrue(push.ScpChannel("h", "/x").validate())

    def test_ssh_user(self):
        with mock.patch.object(push, "get_ssh_user", return_value="default"):
            self.assertEqual(push.ScpChannel("h", "/x")._ssh_user(), "default")
            self.assertEqual(push.ScpChannel("h", "/x", user="me")._ssh_user(), "me")

    def test_missing_source(self):
        result = push.ScpChannel("h", "/x").push("/no/such")
        self.assertFalse(result.success)

    def _patched(self, remote_results, scp_result=(True, "", "")):
        return mock.patch.multiple(
            push,
            run_remote_command=mock.Mock(side_effect=remote_results),
            run_scp_command=mock.Mock(return_value=scp_result),
        )

    def test_success_with_mode_sets_remote_permissions(self):
        channel = push.ScpChannel("h1", "/dest/", file_mode=0o755, user="u")
        remote = mock.Mock(side_effect=[(True, ""), (True, "")])
        with (
            mock.patch.object(push, "run_remote_command", remote),
            mock.patch.object(push, "run_scp_command", return_value=(True, "", "")),
        ):
            result = channel.push(self.src)
        self.assertTrue(result.success, result.message)
        self.assertEqual(result.message, "h1:/dest/report.txt")
        remote_calls = remote.call_args_list
        self.assertIn("mkdir -p /dest", remote_calls[0].args[1])
        self.assertIn("chmod 755 /dest/report.txt", remote_calls[1].args[1])

    def test_success_without_mode_skips_chmod(self):
        remote = mock.Mock(return_value=(True, ""))
        with (
            mock.patch.object(push, "run_remote_command", remote),
            mock.patch.object(push, "run_scp_command", return_value=(True, "", "")),
        ):
            result = push.ScpChannel("h", "/dest").push(self.src)
        self.assertTrue(result.success)
        self.assertEqual(remote.call_count, 1)

    def test_mkdir_failure(self):
        with (
            mock.patch.object(push, "run_remote_command", return_value=(False, "denied")),
            mock.patch.object(push, "run_scp_command") as scp,
        ):
            result = push.ScpChannel("h", "/dest").push(self.src)
        self.assertFalse(result.success)
        self.assertIn("远程目录创建失败: denied", result.message)
        scp.assert_not_called()

    def test_scp_failure(self):
        with (
            mock.patch.object(push, "run_remote_command", return_value=(True, "")),
            mock.patch.object(push, "run_scp_command", return_value=(False, "", "net down")),
        ):
            result = push.ScpChannel("h", "/dest").push(self.src)
        self.assertFalse(result.success)
        self.assertIn("SCP 推送失败: net down", result.message)

    def test_chmod_failure(self):
        with (
            mock.patch.object(
                push, "run_remote_command", side_effect=[(True, ""), (False, "deny")]
            ),
            mock.patch.object(push, "run_scp_command", return_value=(True, "", "")),
        ):
            result = push.ScpChannel("h", "/dest", file_mode=0o644).push(self.src)
        self.assertFalse(result.success)
        self.assertIn("远程设置权限失败", result.message)


class _Channel(push.PushChannel):
    def __init__(self, name, result=None, error=None, validate=True):
        self._name = name
        self._result = result or push.PushResult(True, name, "ok")
        self._error = error
        self._validate = validate

    @property
    def name(self):
        return self._name

    def validate(self):
        return self._validate

    def push(self, local_path, file_mode=None):
        if self._error:
            raise self._error
        return self._result


class PushManagerTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_mgr_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def test_add_duplicate_and_list(self):
        mgr = push.PushManager([_Channel("a")])
        out = io.StringIO()
        with redirect_stdout(out):
            mgr.add_channel(_Channel("a"))
            mgr.add_channel(_Channel("b"))
        self.assertEqual(mgr.list_channels(), ["a", "b"])
        self.assertIn("渠道名重复", out.getvalue())
        self.assertIsNotNone(mgr.get_channel("b"))
        self.assertIsNone(mgr.get_channel("missing"))

    def test_push_all_and_push_to(self):
        mgr = push.PushManager([_Channel("a"), _Channel("b")])
        results = mgr.push_all("f.txt")
        self.assertEqual([r.channel for r in results], ["a", "b"])
        self.assertTrue(mgr.push_to("a", "f.txt").success)

    def test_push_to_missing_channel(self):
        mgr = push.PushManager([])
        result = mgr.push_to("nope", "f.txt")
        self.assertFalse(result.success)
        self.assertEqual(result.channel, "nope")
        self.assertIn("渠道不存在", result.message)

    def test_validation_failure_and_exception_isolation(self):
        mgr = push.PushManager(
            [_Channel("invalid", validate=False), _Channel("boom", error=RuntimeError("kaboom"))]
        )
        out = io.StringIO()
        with redirect_stdout(out):
            first, second = mgr.push_all("f.txt")
        self.assertFalse(first.success)
        self.assertIn("渠道配置校验失败", first.message)
        self.assertFalse(second.success)
        self.assertIn("异常: kaboom", second.message)
        self.assertIn("kaboom", out.getvalue())

    def test_log_file_written_and_failure_tolerated(self):
        log = os.path.join(self.work, "push.log")
        mgr = push.PushManager([_Channel("a")], log_file=log)
        with redirect_stdout(io.StringIO()):
            mgr.push_all("f.txt")
        with open(log, encoding="utf-8") as handle:
            content = handle.read()
        self.assertIn("[A] OK: ok", content)

        out = io.StringIO()
        with (
            mock.patch.object(push, "write_text", side_effect=OSError("full")),
            redirect_stdout(out),
        ):
            mgr.push_all("f.txt")
        self.assertIn("日志写入失败", out.getvalue())

    def test_push_file_convenience(self):
        results = push.push_file("f.txt", [_Channel("a"), _Channel("b")])
        self.assertEqual(len(results), 2)


class PlaybookRegistryTest(unittest.TestCase):
    def test_register_and_lookup(self):
        self.assertIn("command", ansible_ops.available_playbook_ops())
        self.assertEqual(
            ansible_ops.get_playbook_op_path("command"),
            ansible_ops.get_playbook_path("remote_command.yml"),
        )
        self.assertEqual(ansible_ops.get_playbook_op_path("unknown"), "")

        with self.assertRaises(ValueError):
            ansible_ops.register_playbook("", "x.yml")
        with self.assertRaises(ValueError):
            ansible_ops.register_playbook("command", "x.yml")
        name = "custom-op"
        ansible_ops.register_playbook(name, "custom.yml", replace=True)
        self.addCleanup(ansible_ops.PLAYBOOK_FILES.pop, name, None)
        self.assertEqual(ansible_ops.PLAYBOOK_FILES[name], "custom.yml")

    def test_is_executable(self):
        self.assertFalse(ansible_ops.is_executable(""))
        self.assertTrue(ansible_ops.is_executable(sys.executable))
        self.assertFalse(ansible_ops.is_executable("/nonexistent/bin"))
        with mock.patch.object(ansible_ops.shutil, "which", return_value="/bin/x"):
            self.assertTrue(ansible_ops.is_executable("x"))

    def test_get_ansible_bin(self):
        with (
            mock.patch.object(ansible_ops, "get_config", return_value="/custom/pb"),
            mock.patch.object(ansible_ops, "is_executable", return_value=True),
        ):
            self.assertEqual(ansible_ops.get_ansible_bin("playbook"), "/custom/pb")
        with (
            mock.patch.object(ansible_ops, "get_config", return_value=""),
            mock.patch.object(ansible_ops, "is_executable", return_value=False),
        ):
            self.assertEqual(ansible_ops.get_ansible_bin("inventory"), "ansible-inventory")
        with (
            mock.patch.object(ansible_ops, "get_config", side_effect=ValueError("bad")),
            mock.patch.object(ansible_ops, "is_executable", return_value=False),
        ):
            self.assertEqual(ansible_ops.get_ansible_bin(), "ansible-playbook")

    def test_utf8_locale(self):
        self.assertTrue(ansible_ops._is_utf8_locale("en_US.UTF-8"))
        self.assertTrue(ansible_ops._is_utf8_locale("C.utf8"))
        self.assertFalse(ansible_ops._is_utf8_locale("zh_CN.GBK"))

    def test_get_ansible_env_forces_locale_and_config(self):
        work = tempfile.mkdtemp(prefix="xhm_test_ansible_env_")
        self.addCleanup(shutil.rmtree, work, True)
        os.makedirs(os.path.join(work, "ansible"))
        cfg = os.path.join(work, "ansible", "ansible.cfg")
        open(cfg, "w", encoding="utf-8").close()
        with mock.patch("common.paths.get_repo_root", return_value=work):
            env = ansible_ops.get_ansible_env({"LC_ALL": "zh_CN.GBK", "PATH": "/bin"})
        self.assertEqual(env["LC_ALL"], "C.UTF-8")
        self.assertEqual(env["LANG"], "C.UTF-8")
        self.assertEqual(env["ANSIBLE_CONFIG"], cfg)
        self.assertEqual(env["PATH"], "/bin")
        with mock.patch("common.paths.get_repo_root", return_value=work):
            env2 = ansible_ops.get_ansible_env({"LC_ALL": "C.UTF-8"})
        self.assertEqual(env2["LC_ALL"], "C.UTF-8")

    def test_get_ansible_env_without_cfg_does_not_set_config(self):
        """仓库没有 ansible/ansible.cfg 时不设置 ANSIBLE_CONFIG。"""
        work = tempfile.mkdtemp(prefix="xhm_test_ansible_env_nocfg_")
        self.addCleanup(shutil.rmtree, work, True)
        with mock.patch("common.paths.get_repo_root", return_value=work):
            env = ansible_ops.get_ansible_env({"LC_ALL": "C.UTF-8", "PATH": "/bin"})
        self.assertEqual(env["LC_ALL"], "C.UTF-8")
        self.assertEqual(env["PATH"], "/bin")
        self.assertNotIn("ANSIBLE_CONFIG", env)

    def test_get_inventory_file_delegates(self):
        with (
            mock.patch(
                "common.inventory_parser.resolve_inventory_file", return_value="/inv/hosts.yml"
            ),
            mock.patch("common.paths.get_inventory_base", return_value="/inv"),
        ):
            self.assertEqual(ansible_ops.get_inventory_file(), "/inv/hosts.yml")

    def test_allow_missing_inventory(self):
        with mock.patch.object(ansible_ops, "get_config", return_value=True):
            self.assertTrue(ansible_ops._allow_missing_inventory())
        with mock.patch.object(ansible_ops, "get_config", return_value=" yes "):
            self.assertTrue(ansible_ops._allow_missing_inventory())
        with mock.patch.object(ansible_ops, "get_config", return_value="no"):
            self.assertFalse(ansible_ops._allow_missing_inventory())
        with mock.patch.object(ansible_ops, "get_config", side_effect=ValueError("bad")):
            self.assertFalse(ansible_ops._allow_missing_inventory())


class PlaybookBuildTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_pb_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.playbook = os.path.join(self.work, "pb.yml")
        open(self.playbook, "w", encoding="utf-8").close()
        self.inventory = os.path.join(self.work, "hosts.yml")
        open(self.inventory, "w", encoding="utf-8").close()

    def _build(self, extra=None, check=False, diff=False, limit=None, quiet=True, exe=True):
        with (
            mock.patch.object(ansible_ops, "get_ansible_bin", return_value="ansible-playbook"),
            mock.patch.object(ansible_ops, "is_executable", return_value=exe),
            mock.patch.object(ansible_ops, "get_inventory_file", return_value=self.inventory),
        ):
            return ansible_ops._build_playbook_cmd(
                self.playbook, extra or {}, check, diff, limit, quiet
            )

    def test_full_command(self):
        cmd, error = self._build(
            {"target": "h", "cmd": "echo hi"}, check=True, diff=True, limit="h"
        )
        self.assertEqual(error, "")
        self.assertEqual(cmd[0], "ansible-playbook")
        self.assertIn("-i", cmd)
        self.assertIn("-l", cmd)
        self.assertIn("--check", cmd)
        self.assertIn("--diff", cmd)
        self.assertIn("-e", cmd)
        self.assertIn("echo hi", cmd[cmd.index("-e") + 1])

    def test_missing_executable(self):
        out = io.StringIO()
        with redirect_stdout(out):
            cmd, error = self._build(exe=False, quiet=False)
        self.assertIsNone(cmd)
        self.assertIn("未找到 ansible 可执行文件", error)
        self.assertIn("未找到 ansible 可执行文件", out.getvalue())

    def test_missing_executable_quiet_suppresses_warning(self):
        out = io.StringIO()
        with redirect_stdout(out):
            cmd, error = self._build(exe=False, quiet=True)
        self.assertIsNone(cmd)
        self.assertIn("未找到 ansible 可执行文件", error)
        self.assertEqual(out.getvalue(), "")

    def test_playbook_timeout(self):
        self.assertEqual(ansible_ops._playbook_timeout(5), 5)
        with mock.patch.object(ansible_ops, "get_config", return_value="9"):
            self.assertEqual(ansible_ops._playbook_timeout(None), 9)
        with mock.patch.object(ansible_ops, "get_config", side_effect=ValueError("bad")):
            self.assertEqual(ansible_ops._playbook_timeout(None), 600)


class DisplayAndRunTest(unittest.TestCase):
    def test_display_cmd_masks_sensitive_values(self):
        cmd = ["ansible-playbook", "pb", "-e", '{"config_line": "password=x", "x": "1"}']
        extra = {"config_line": "password=x", "x": "1"}
        with mock.patch("common.framework_config.redact_config", side_effect=lambda d: d):
            text = ansible_ops._display_cmd(cmd, extra)
        self.assertIn("***", text)
        self.assertNotIn("password=x", text)

    def test_display_cmd_mask_failure_still_hides_values(self):
        cmd = ["ansible-playbook", "pb", "-e", '{"secret": "x"}']
        with mock.patch("common.framework_config.redact_config", side_effect=RuntimeError("boom")):
            text = ansible_ops._display_cmd(cmd, {"secret": "x"})
        self.assertIn("***", text)
        self.assertNotIn("x", text.split("-e ")[1])

    def test_display_cmd_without_extra_var_token(self):
        """命令行没有 -e 时循环正常走完，原样回显整条命令。"""
        cmd = ["ansible-playbook", "pb.yml"]
        with mock.patch("common.framework_config.redact_config", side_effect=lambda d: d) as redact:
            text = ansible_ops._display_cmd(cmd, {})
        self.assertEqual(text, "ansible-playbook pb.yml")
        redact.assert_called_once_with({})

    def test_display_cmd_mask_failure_without_extra_var_token(self):
        """脱敏失败且命令行没有 -e 时也不改动命令（无敏感值可打码）。"""
        cmd = ["ansible-playbook", "pb.yml"]
        with mock.patch("common.framework_config.redact_config", side_effect=RuntimeError("boom")):
            text = ansible_ops._display_cmd(cmd, {})
        self.assertEqual(text, "ansible-playbook pb.yml")

    def test_run_playbook_missing_file(self):
        out = io.StringIO()
        with (
            mock.patch.object(ansible_ops, "get_playbook_op_path", return_value="/no/such.yml"),
            redirect_stdout(out),
        ):
            rc, _stdout, stderr = ansible_ops._run_playbook("command", {})
        self.assertEqual(rc, -1)
        self.assertIn("playbook not found", stderr)
        self.assertIn("Playbook 不存在", out.getvalue())

    def test_run_playbook_quiet_missing_file_does_not_print(self):
        out = io.StringIO()
        with (
            mock.patch.object(ansible_ops, "get_playbook_op_path", return_value="/no/such.yml"),
            redirect_stdout(out),
        ):
            rc, _stdout, _stderr = ansible_ops._run_playbook("command", {}, quiet=True)
        self.assertEqual(rc, -1)
        self.assertEqual(out.getvalue(), "")

    def test_run_playbook_success_verbose(self):
        work = tempfile.mkdtemp(prefix="xhm_test_run_pb_")
        self.addCleanup(shutil.rmtree, work, True)
        pb = os.path.join(work, "pb.yml")
        open(pb, "w", encoding="utf-8").close()
        out = io.StringIO()
        with (
            mock.patch.object(ansible_ops, "get_playbook_op_path", return_value=pb),
            mock.patch.object(ansible_ops, "get_ansible_bin", return_value="ansible-playbook"),
            mock.patch.object(ansible_ops, "is_executable", return_value=True),
            mock.patch.object(ansible_ops, "get_inventory_file", return_value=""),
            mock.patch.object(ansible_ops, "_allow_missing_inventory", return_value=True),
            mock.patch.object(ansible_ops, "run_command_rc", return_value=(2, "out", "err")),
            mock.patch.dict(os.environ, {"XHM_VERBOSE": "1"}),
            redirect_stdout(out),
        ):
            rc, stdout, stderr = ansible_ops._run_playbook("command", {"target": "h"})
        self.assertEqual((rc, stdout, stderr), (2, "out", "err"))
        self.assertIn("[执行]", out.getvalue())

    def test_run_playbook_checked_uses_stderr_fallback(self):
        with mock.patch.object(ansible_ops, "_run_playbook", return_value=(3, "", "unreachable")):
            ok, out = ansible_ops.run_playbook_checked("command", {})
        self.assertFalse(ok)
        self.assertEqual(out, "unreachable")

    def test_run_playbook_checked_keeps_stdout_when_present(self):
        """有 stdout 时不做 stderr 兜底，原样返回 stdout。"""
        with mock.patch.object(
            ansible_ops, "_run_playbook", return_value=(0, "payload", "ignored")
        ):
            ok, out = ansible_ops.run_playbook_checked("command", {})
        self.assertTrue(ok)
        self.assertEqual(out, "payload")

    def test_run_playbook_without_verbose_does_not_print_command(self):
        """未设置 XHM_VERBOSE=1 时不打印执行命令行。"""
        work = tempfile.mkdtemp(prefix="xhm_test_run_pb_quiet_")
        self.addCleanup(shutil.rmtree, work, True)
        pb = os.path.join(work, "pb.yml")
        open(pb, "w", encoding="utf-8").close()
        inventory = os.path.join(work, "hosts.yml")
        open(inventory, "w", encoding="utf-8").close()
        out = io.StringIO()
        with (
            mock.patch.object(ansible_ops, "get_playbook_op_path", return_value=pb),
            mock.patch.object(ansible_ops, "get_ansible_bin", return_value="ansible-playbook"),
            mock.patch.object(ansible_ops, "is_executable", return_value=True),
            mock.patch.object(ansible_ops, "get_inventory_file", return_value=inventory),
            mock.patch.object(ansible_ops, "run_command_rc", return_value=(0, "out", "err")),
            mock.patch.dict(os.environ, {"XHM_VERBOSE": "0"}),
            redirect_stdout(out),
        ):
            rc, stdout, stderr = ansible_ops._run_playbook("command", {"target": "h"})
        self.assertEqual((rc, stdout, stderr), (0, "out", "err"))
        self.assertEqual(out.getvalue(), "")

    def test_operation_wrappers_build_extra_vars(self):
        with mock.patch.object(
            ansible_ops, "run_playbook_checked", return_value=(True, "")
        ) as checked:
            ansible_ops.run_command_on("h", "ls", workdir="/tmp", quiet=True)
            extra = checked.call_args.args[1]
            self.assertEqual(extra, {"target": "h", "cmd": "ls", "workdir": "/tmp"})
            self.assertTrue(checked.call_args.kwargs["quiet"])

        with mock.patch.object(
            ansible_ops, "run_playbook_checked", return_value=(True, "")
        ) as checked:
            ansible_ops.modify_config(
                "h", "/app.conf", line="a=1", block="b", regexp="r", mode="add"
            )
            extra = checked.call_args.args[1]
            self.assertEqual(extra["config_line"], "a=1")
            self.assertEqual(extra["config_block"], "b")
            self.assertEqual(extra["config_regexp"], "r")
            self.assertEqual(extra["config_mode"], "add")
            self.assertEqual(extra["config_backup"], "yes")

    def test_modify_config_without_optional_fields_omits_keys(self):
        """line/block/regexp 都未提供时不写入对应 extra vars 键。"""
        with mock.patch.object(
            ansible_ops, "run_playbook_checked", return_value=(True, "")
        ) as checked:
            ansible_ops.modify_config("h", "/app.conf")
        extra = checked.call_args.args[1]
        self.assertEqual(
            extra,
            {
                "target": "h",
                "config_path": "/app.conf",
                "config_mode": "replace",
                "config_backup": "yes",
            },
        )
        self.assertNotIn("config_line", extra)
        self.assertNotIn("config_block", extra)
        self.assertNotIn("config_regexp", extra)


class CleanValidationTest(unittest.TestCase):
    def test_could_expand_to_log(self):
        self.assertTrue(ansible_ops._could_expand_to_log("lo*"))
        self.assertTrue(ansible_ops._could_expand_to_log("*.lo?"))
        self.assertTrue(ansible_ops._could_expand_to_log("/data/lo*/app"))
        self.assertFalse(ansible_ops._could_expand_to_log("/data/app/*.txt"))
        self.assertFalse(ansible_ops._could_expand_to_log("/data/app"))

    def test_shell_metachar_rejection(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertIsNotNone(ansible_ops._reject_shell_metachars("/tmp/a;rm"))
            self.assertIsNotNone(ansible_ops._reject_shell_metachars("/tmp/a\nb"))
            self.assertIsNone(ansible_ops._reject_shell_metachars(None, "", "/tmp/*.tmp"))
        self.assertIn("安全拦截", out.getvalue())

    def test_validate_clean_args(self):
        self.assertIsNotNone(ansible_ops.validate_clean_args(path="/tmp/a;b"))
        self.assertIsNotNone(ansible_ops.validate_clean_args(path="/var/logs/x"))
        self.assertIsNone(ansible_ops.validate_clean_args(path="/tmp/x", pattern="*.tmp"))


if __name__ == "__main__":
    unittest.main()
