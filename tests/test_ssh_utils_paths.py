#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""``common/ssh_utils.py`` 关键路径测试。

覆盖：

1. OpenSSH 能力探测：accept-new 版本判定、过低版本/探测失败的警告文案与
   严格校验回退；scp 是否走 SFTP。
2. 命令构造：ssh/scp 选项顺序、端口/用户/密钥相关参数、quiet/batch/
   strict 主机密钥模式、路径含空格与 shell 元字符的引号处理。
3. ControlPath：目录创建与权限、失败原因透传、rsync ``-e`` 选项串。
4. 执行边界：``run_command`` 全 mock——成功、非零退出、启动失败、超时
   由底层返回；``XHM_DEBUG`` 失败诊断。
5. 凭据安全：口令只经 stdin 传递，不出现在构造出的命令行文本里。
6. 目标参数校验：以 ``-`` 开头的 host/user、空白/控制字符、含 ``@`` 等非法
   目标被拒绝且不启动子进程；合法主机名/IPv6/中文别名不受影响。

所有外部边界（ssh 版本探测、子进程、文件系统）均 mock 或用 tempfile；
不联网、不裸 sleep、不依赖本机 sshd。
"""

import os
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import ssh_utils
from common.exceptions import SSHConnectionError


class _ModuleStateMixin(unittest.TestCase):
    """保存/恢复 ssh_utils 的模块级缓存与默认用户。"""

    def setUp(self):
        self._saved = (
            ssh_utils._SSH_ACCEPT_NEW,
            ssh_utils._SCP_SFTP,
            ssh_utils.DEFAULT_USER,
        )

    def tearDown(self):
        (
            ssh_utils._SSH_ACCEPT_NEW,
            ssh_utils._SCP_SFTP,
            ssh_utils.DEFAULT_USER,
        ) = self._saved


def _patch_version(text, ok=True):
    return mock.patch.object(ssh_utils, "run_command", return_value=(ok, text, ""))


class OpenSshDetectionTest(_ModuleStateMixin):
    def setUp(self):
        super().setUp()
        ssh_utils._SSH_ACCEPT_NEW = None
        ssh_utils._SCP_SFTP = None

    def test_recent_openssh_supports_accept_new(self):
        with _patch_version("OpenSSH_8.9p1 Ubuntu-3ubuntu0.1, OpenSSL 3.0.2"):
            self.assertTrue(ssh_utils._ssh_supports_accept_new())
        self.assertTrue(ssh_utils._host_key_checking_mode() == "accept-new")

    def test_windows_style_version_is_parsed(self):
        with _patch_version("OpenSSH_for_Windows_8.1p1, LibreSSL 3.0.2"):
            self.assertTrue(ssh_utils._ssh_supports_accept_new())

    def test_old_openssh_falls_back_to_strict_and_warns(self):
        printed = []
        with (
            _patch_version("OpenSSH_7.4p1, OpenSSL 1.0.2k"),
            mock.patch.object(ssh_utils, "safe_print", side_effect=printed.append),
        ):
            self.assertFalse(ssh_utils._ssh_supports_accept_new())
        joined = "\n".join(printed)
        self.assertIn("SSH 版本低于 7.6", joined)
        self.assertIn("ssh-keyscan -H <host> >> ~/.ssh/known_hosts", joined)
        self.assertEqual(ssh_utils._host_key_checking_mode(), "yes")

    def test_unparseable_probe_warns_and_stays_strict(self):
        printed = []
        with (
            _patch_version("bash: ssh: command not found", ok=False),
            mock.patch.object(ssh_utils, "safe_print", side_effect=printed.append),
        ):
            self.assertFalse(ssh_utils._ssh_supports_accept_new())
        self.assertIn("无法探测本机 OpenSSH 版本", "\n".join(printed))

    def test_probe_result_is_cached(self):
        with mock.patch.object(ssh_utils, "run_command", return_value=(True, "", "OpenSSH_9.0p1")):
            self.assertTrue(ssh_utils._ssh_supports_accept_new())
            self.assertTrue(ssh_utils._ssh_supports_accept_new())
            self.assertEqual(ssh_utils.run_command.call_count, 1)

    def test_scp_uses_sftp_on_recent_openssh(self):
        with _patch_version("OpenSSH_9.0p1"):
            self.assertTrue(ssh_utils._scp_uses_sftp())

    def test_scp_uses_legacy_on_old_openssh_and_on_probe_failure(self):
        ssh_utils._SCP_SFTP = None
        with _patch_version("OpenSSH_8.9p1"):
            self.assertFalse(ssh_utils._scp_uses_sftp())
        ssh_utils._SCP_SFTP = None
        with _patch_version("not a version", ok=False):
            self.assertFalse(ssh_utils._scp_uses_sftp())

    def test_explicit_host_key_modes(self):
        self.assertEqual(ssh_utils._host_key_checking_mode_for(True), "yes")
        self.assertEqual(ssh_utils._host_key_checking_mode_for(False), "no")
        ssh_utils._SSH_ACCEPT_NEW = True
        self.assertEqual(ssh_utils._host_key_checking_mode_for(None), "accept-new")


class ControlDirTest(_ModuleStateMixin):
    def setUp(self):
        super().setUp()
        self._work = tempfile.mkdtemp(prefix="xhm_ssh_ctl_")
        self.addCleanup(shutil.rmtree, self._work, True)

    def test_path_without_directory_is_rejected(self):
        self.assertEqual(
            ssh_utils._ensure_control_dir("xhm_socket"),
            "ControlPath 无目录部分或含通配符",
        )

    def test_wildcard_in_parent_is_rejected(self):
        self.assertEqual(
            ssh_utils._ensure_control_dir("/tmp/%h/xhm_%p_%r"),
            "ControlPath 无目录部分或含通配符",
        )

    def test_directory_is_created_with_owner_only_permissions(self):
        target = os.path.join(self._work, "controlmasters", "xhm_%h_%p_%r")
        self.assertIsNone(ssh_utils._ensure_control_dir(target))
        parent = os.path.dirname(target)
        self.assertTrue(os.path.isdir(parent))
        self.assertEqual(stat.S_IMODE(os.stat(parent).st_mode), 0o700)

    def test_makedirs_failure_reason_is_returned(self):
        with mock.patch.object(ssh_utils.os, "makedirs", side_effect=OSError("permission denied")):
            reason = ssh_utils._ensure_control_dir(os.path.join(self._work, "denied", "sock"))
        self.assertEqual(reason, "permission denied")


class ControlMasterOptionsTest(_ModuleStateMixin):
    def setUp(self):
        super().setUp()
        self._work = tempfile.mkdtemp(prefix="xhm_ssh_cmo_")
        self.addCleanup(shutil.rmtree, self._work, True)

    def test_returns_reuse_options(self):
        path = os.path.join(self._work, "cm", "xhm_%h_%p_%r")
        options = ssh_utils.control_master_options(path)
        self.assertEqual(
            options,
            [
                "-o",
                "ControlMaster=auto",
                "-o",
                "ControlPersist=300s",
                "-o",
                "ControlPath={}".format(path),
            ],
        )

    def test_unavailable_directory_warns_and_disables_reuse(self):
        printed = []
        with (
            mock.patch.object(ssh_utils, "_ensure_control_dir", return_value="disk full"),
            mock.patch.object(ssh_utils, "safe_print", side_effect=printed.append),
        ):
            options = ssh_utils.control_master_options("/tmp/x/sock")
        self.assertEqual(options, [])
        self.assertIn(
            "无法创建 ControlPath 目录（disk full），本次连接禁用连接复用", "\n".join(printed)
        )

    def test_quiet_suppresses_warning(self):
        printed = []
        with (
            mock.patch.object(ssh_utils, "_ensure_control_dir", return_value="disk full"),
            mock.patch.object(ssh_utils, "safe_print", side_effect=printed.append),
        ):
            options = ssh_utils.control_master_options("/tmp/x/sock", quiet=True)
        self.assertEqual(options, [])
        self.assertEqual(printed, [])


class RsyncSshOptionTest(_ModuleStateMixin):
    def test_option_string_contains_reuse_and_check_mode(self):
        with (
            mock.patch.object(ssh_utils, "_host_key_checking_mode", return_value="accept-new"),
            mock.patch.object(ssh_utils, "_ensure_control_dir", return_value=None),
        ):
            opt = ssh_utils.build_rsync_ssh_e_option(connect_timeout=9)
        self.assertIn(
            "ssh -o BatchMode=yes -o ConnectTimeout=9 -o StrictHostKeyChecking=accept-new",
            opt,
        )
        self.assertIn("ControlMaster=auto", opt)
        self.assertIn("ControlPath=", opt)

    def test_control_path_with_space_is_quoted(self):
        path = os.path.join(tempfile.gettempdir(), "a b", "xhm_%h")
        with (
            mock.patch.object(ssh_utils, "_host_key_checking_mode", return_value="accept-new"),
            mock.patch.object(ssh_utils, "_ensure_control_dir", return_value=None),
            mock.patch.object(ssh_utils, "DEFAULT_CONTROL_PATH", path),
        ):
            opt = ssh_utils.build_rsync_ssh_e_option()
        self.assertIn("ControlPath={}".format(ssh_utils.shlex.quote(path)), opt)
        self.assertIn("'", opt)

    def test_unavailable_directory_degrades_to_plain_ssh(self):
        printed = []
        with (
            mock.patch.object(ssh_utils, "_host_key_checking_mode", return_value="yes"),
            mock.patch.object(ssh_utils, "_ensure_control_dir", return_value="read-only"),
            mock.patch.object(ssh_utils, "safe_print", side_effect=printed.append),
        ):
            opt = ssh_utils.build_rsync_ssh_e_option()
        self.assertNotIn("ControlMaster", opt)
        self.assertIn("StrictHostKeyChecking=yes", opt)
        self.assertIn(
            "ControlPath 目录不可用（read-only），rsync 退回逐连接握手", "\n".join(printed)
        )


class BuildSshCommandTest(_ModuleStateMixin):
    def setUp(self):
        super().setUp()
        ssh_utils._SSH_ACCEPT_NEW = True
        ssh_utils.DEFAULT_USER = "wasadmin"
        self._ctl = mock.patch.object(ssh_utils, "_ensure_control_dir", return_value=None)
        self._ctl.start()
        self.addCleanup(self._ctl.stop)

    def test_default_option_order(self):
        cmd = ssh_utils.build_ssh_command(
            "10.0.0.1", "echo hi", user="root", connect_timeout=7, control_path="/tmp/cp"
        )
        self.assertEqual(
            cmd,
            [
                "ssh",
                "-o",
                "ConnectTimeout=7",
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=accept-new",
                "-o",
                "ControlMaster=auto",
                "-o",
                "ControlPersist=300s",
                "-o",
                "ControlPath=/tmp/cp",
                "root@10.0.0.1",
                "echo hi",
            ],
        )

    def test_quiet_batch_strict_and_no_control_master(self):
        cmd = ssh_utils.build_ssh_command(
            "h1",
            "uptime",
            user="u",
            quiet=True,
            batch_mode=False,
            strict_host_key_checking=False,
            control_master=False,
        )
        self.assertEqual(cmd[0:2], ["ssh", "-q"])
        self.assertIn("BatchMode=no", cmd)
        self.assertIn("StrictHostKeyChecking=no", cmd)
        self.assertFalse(any(part.startswith("Control") for part in cmd))
        self.assertEqual(cmd[-2:], ["u@h1", "uptime"])

    def test_explicit_strict_mode(self):
        cmd = ssh_utils.build_ssh_command("h1", "x", user="u", strict_host_key_checking=True)
        self.assertIn("StrictHostKeyChecking=yes", cmd)

    def test_default_user_is_resolved_from_module_state(self):
        cmd = ssh_utils.build_ssh_command("h1", "x")
        self.assertEqual(cmd[-2], "wasadmin@h1")

    def test_empty_default_user_falls_back_to_config(self):
        ssh_utils.DEFAULT_USER = ""
        with mock.patch.object(ssh_utils, "get_ssh_user", return_value="fromcfg"):
            cmd = ssh_utils.build_ssh_command("h1", "x")
        self.assertEqual(cmd[-2], "fromcfg@h1")

    def test_remote_command_stays_one_argv_element(self):
        command = "echo 'a b'; rm -rf /tmp/x && true"
        cmd = ssh_utils.build_ssh_command("h1", command, user="u")
        self.assertEqual(cmd[-1], command)

    def test_no_user_means_bare_host(self):
        with mock.patch.object(ssh_utils, "_resolve_user", return_value=""):
            cmd = ssh_utils.build_ssh_command("h1", "x")
        self.assertEqual(cmd[-2], "h1")


class RunRemoteCommandTest(_ModuleStateMixin):
    def setUp(self):
        super().setUp()
        ssh_utils._SSH_ACCEPT_NEW = True
        ssh_utils.DEFAULT_USER = "wasadmin"
        self._ctl = mock.patch.object(ssh_utils, "_ensure_control_dir", return_value=None)
        self._ctl.start()
        self.addCleanup(self._ctl.stop)

    def test_success_returns_stdout(self):
        with mock.patch.object(ssh_utils, "run_command", return_value=(True, "hello", "")) as run:
            ok, out = ssh_utils.run_remote_command(
                "h1", "echo hello", timeout=12, stdin_data="secret"
            )
        self.assertEqual((ok, out), (True, "hello"))
        run.assert_called_once()
        _args, kwargs = run.call_args
        self.assertEqual(kwargs["timeout"], 12)
        self.assertEqual(kwargs["stdin_data"], "secret")

    def test_nonzero_exit_returns_stderr(self):
        with mock.patch.object(ssh_utils, "run_command", return_value=(False, "ignored", "boom")):
            self.assertEqual(ssh_utils.run_remote_command("h1", "false"), (False, "boom"))

    def test_nonzero_exit_without_stderr_returns_stdout(self):
        with mock.patch.object(ssh_utils, "run_command", return_value=(False, "partial", "")):
            self.assertEqual(ssh_utils.run_remote_command("h1", "false"), (False, "partial"))

    def test_debug_env_prints_diagnostics(self):
        printed = []
        env = {"XHM_DEBUG": "1"}
        with (
            mock.patch.object(ssh_utils, "run_command", return_value=(False, "OUT", "AUTH")),
            mock.patch.object(ssh_utils, "safe_print", side_effect=printed.append),
            mock.patch.dict(os.environ, env, clear=False),
        ):
            self.assertEqual(ssh_utils.run_remote_command("h1", "x", user="u"), (False, "AUTH"))
        joined = "\n".join(printed)
        self.assertIn("[DEBUG] SSH 失败 host=h1, user=u, stderr=AUTH, stdout=OUT", joined)

    def test_no_debug_output_without_env(self):
        printed = []
        with (
            mock.patch.object(ssh_utils, "run_command", return_value=(False, "", "AUTH")),
            mock.patch.object(ssh_utils, "safe_print", side_effect=printed.append),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            ssh_utils.run_remote_command("h1", "x", user="u")
        self.assertEqual(printed, [])

    def test_password_travels_via_stdin_not_argv(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["stdin"] = kwargs.get("stdin_data")
            return True, "", ""

        password = "P@ssw0rd-with space"
        with mock.patch.object(ssh_utils, "run_command", side_effect=fake_run):
            ssh_utils.run_remote_command("h1", "mysql -u root", user="u", stdin_data=password)
        self.assertEqual(captured["stdin"], password)
        self.assertNotIn(password, " ".join(captured["cmd"]))


class RunScpCommandTest(_ModuleStateMixin):
    def setUp(self):
        super().setUp()
        ssh_utils._SSH_ACCEPT_NEW = True
        ssh_utils._SCP_SFTP = False
        ssh_utils.DEFAULT_USER = "wasadmin"
        self._ctl = mock.patch.object(ssh_utils, "_ensure_control_dir", return_value=None)
        self._ctl.start()
        self.addCleanup(self._ctl.stop)

    def _run(self, local, remote, **kwargs):
        captured = {}

        def fake_run(cmd, **run_kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = run_kwargs
            return True, "out", "err"

        with mock.patch.object(ssh_utils, "run_command", side_effect=fake_run):
            result = ssh_utils.run_scp_command(local, remote, **kwargs)
        return captured, result

    def test_legacy_protocol_quotes_remote_path(self):
        captured, result = self._run("a.txt", "/tmp/a b.txt", host="10.0.0.1", user="root")
        cmd = captured["cmd"]
        self.assertEqual(result, (True, "out", "err"))
        self.assertEqual(cmd[0], "scp")
        self.assertIn("-o", cmd)
        self.assertIn("BatchMode=yes", cmd)
        self.assertIn("StrictHostKeyChecking=accept-new", cmd)
        self.assertIn("ControlMaster=auto", cmd)
        self.assertEqual(cmd[-2:], ["a.txt", "root@10.0.0.1:'/tmp/a b.txt'"])
        self.assertEqual(captured["kwargs"]["timeout"], 60)

    def test_sftp_protocol_keeps_remote_path_verbatim(self):
        ssh_utils._SCP_SFTP = True
        captured, _result = self._run("a.txt", "/tmp/a b.txt", host="h", user="u")
        self.assertEqual(captured["cmd"][-1], "u@h:/tmp/a b.txt")

    def test_legacy_protocol_quotes_shell_metacharacters(self):
        captured, _result = self._run("a.txt", "/tmp/$(rm -rf).txt", host="h", user="u")
        self.assertEqual(captured["cmd"][-1], "u@h:'/tmp/$(rm -rf).txt'")

    def test_local_copy_without_host_has_no_control_options(self):
        captured, _result = self._run("a.txt", "/tmp/a.txt")
        cmd = captured["cmd"]
        self.assertEqual(cmd[-2:], ["a.txt", "/tmp/a.txt"])
        self.assertFalse(any("Control" in part for part in cmd))

    def test_recursive_and_preserve_permissions_flags(self):
        captured, _result = self._run("src", "/dst", recursive=True, preserve_perms=True)
        cmd = captured["cmd"]
        self.assertEqual(cmd[1:3], ["-r", "-p"])

    def test_default_user_is_used_when_omitted(self):
        captured, _result = self._run("a", "/b", host="h")
        self.assertEqual(captured["cmd"][-1], "wasadmin@h:/b")


class SshTargetValidationTest(_ModuleStateMixin):
    """host/user 目标校验：拒绝选项形态与非法字符，不误伤合法主机名/IPv6/别名。

    覆盖参数注入形态：user 为空时 host 单独成为 argv 元素、user 本身以 ``-``
    开头时拼出的 ``user@host`` 也以 ``-`` 开头，都会被 OpenSSH 当选项解析。
    """

    def setUp(self):
        super().setUp()
        ssh_utils._SSH_ACCEPT_NEW = True
        ssh_utils._SCP_SFTP = False
        ssh_utils.DEFAULT_USER = "wasadmin"
        self._ctl = mock.patch.object(ssh_utils, "_ensure_control_dir", return_value=None)
        self._ctl.start()
        self.addCleanup(self._ctl.stop)

    def test_rejects_option_like_or_malformed_hosts(self):
        for host in ("-oProxyCommand=sh -c id", "-", "  ", "host\nname", "u@host"):
            with self.subTest(host=host):
                with self.assertRaises(SSHConnectionError) as ctx:
                    ssh_utils._validate_ssh_target(host, "wasadmin")
                # 消息必须带上非法值（repr 转义控制字符，便于日志定位）
                self.assertIn(repr(host), str(ctx.exception))

    def test_rejects_option_like_or_malformed_users(self):
        for user in ("-oProxyCommand=sh", "u@h", "u:h", "u/h", "u h"):
            with self.subTest(user=user):
                with self.assertRaises(SSHConnectionError) as ctx:
                    ssh_utils._validate_ssh_target("h1", user)
                self.assertIn(repr(user), str(ctx.exception))

    def test_accepts_legal_hosts(self):
        for host in (
            "h1",
            "web-01.prod.example.com",
            "10.0.0.1",
            "::1",
            "2001:db8::1",
            "[2001:db8::1]",
            "应用服务器_1",
        ):
            with self.subTest(host=host):
                ssh_utils._validate_ssh_target(host, "wasadmin")

    def test_accepts_legal_users_and_empty_user(self):
        for user in ("wasadmin", "deploy.user-1", "deploy_user", ""):
            with self.subTest(user=user):
                ssh_utils._validate_ssh_target("h1", user)

    def test_empty_user_requires_valid_host(self):
        # 空 user 时 host 会单独成为 argv 元素，仍须过 host 规则
        with self.assertRaises(SSHConnectionError):
            ssh_utils._validate_ssh_target("-oProxyCommand=sh -c id", "")

    def test_build_ssh_command_rejects_illegal_targets(self):
        with self.assertRaises(SSHConnectionError):
            ssh_utils.build_ssh_command("-oProxyCommand=sh -c id", "id")
        with self.assertRaises(SSHConnectionError):
            ssh_utils.build_ssh_command("h1", "id", user="-oProxyCommand=sh")

    def test_build_ssh_command_legal_ipv6_stays_user_at_host(self):
        cmd = ssh_utils.build_ssh_command("::1", "uptime", user="deploy.user-1")
        self.assertEqual(cmd[-2], "deploy.user-1@::1")
        self.assertEqual(cmd[-1], "uptime")

    def test_build_ssh_command_bracketed_ipv6_is_accepted(self):
        cmd = ssh_utils.build_ssh_command("[2001:db8::1]", "x", user="wasadmin")
        self.assertEqual(cmd[-2], "wasadmin@[2001:db8::1]")

    def test_build_ssh_command_empty_user_keeps_bare_host(self):
        with mock.patch.object(ssh_utils, "_resolve_user", return_value=""):
            cmd = ssh_utils.build_ssh_command("::1", "x")
        self.assertEqual(cmd[-2], "::1")

    def test_run_remote_command_rejects_without_spawning(self):
        bad_host = "-oProxyCommand=sh -c id"
        with mock.patch.object(ssh_utils, "run_command") as run:
            result = ssh_utils.run_remote_command(bad_host, "id")
        self.assertFalse(result[0])
        self.assertIn(repr(bad_host), result[1])
        run.assert_not_called()

    def test_run_remote_command_rejects_illegal_user_without_spawning(self):
        bad_user = "-oProxyCommand=sh"
        with mock.patch.object(ssh_utils, "run_command") as run:
            result = ssh_utils.run_remote_command("h1", "id", user=bad_user)
        self.assertFalse(result[0])
        self.assertIn(repr(bad_user), result[1])
        run.assert_not_called()

    def test_run_scp_command_rejects_without_spawning(self):
        with mock.patch.object(ssh_utils, "run_command") as run:
            result = ssh_utils.run_scp_command("a.txt", "/tmp/a.txt", host="u@host", user="u")
        self.assertEqual(result[:2], (False, ""))
        self.assertIn(repr("u@host"), result[2])
        run.assert_not_called()


class QuoteHelpersTest(unittest.TestCase):
    def test_shell_quote_handles_spaces_and_metacharacters(self):
        self.assertEqual(ssh_utils.shell_quote("a b"), "'a b'")
        self.assertEqual(ssh_utils.shell_quote("$(x)"), "'$(x)'")
        self.assertEqual(ssh_utils.shell_quote(123), "123")

    def test_cmd_to_str_quotes_each_element(self):
        self.assertEqual(
            ssh_utils.cmd_to_str(["ssh", "-o", "x y", "root@h", "echo a"]),
            "ssh -o 'x y' root@h 'echo a'",
        )


class RefreshRuntimeConfigTest(_ModuleStateMixin):
    def test_refresh_updates_default_user(self):
        with mock.patch.object(ssh_utils, "get_ssh_user", return_value="newuser"):
            ssh_utils.refresh_runtime_config()
        self.assertEqual(ssh_utils.DEFAULT_USER, "newuser")

    def test_resolve_user_precedence(self):
        ssh_utils.DEFAULT_USER = "module-user"
        self.assertEqual(ssh_utils._resolve_user("explicit"), "explicit")
        self.assertEqual(ssh_utils._resolve_user(None), "module-user")
        ssh_utils.DEFAULT_USER = ""
        with mock.patch.object(ssh_utils, "get_ssh_user", return_value="cfg-user"):
            self.assertEqual(ssh_utils._resolve_user(None), "cfg-user")


class TargetTypeGuardTest(unittest.TestCase):
    """非 str 目标按 ``SSHConnectionError`` 失败，而非 AttributeError/TypeError。

    静默 ``str()`` 强转会让 ``123`` 被当成合法主机名接受，比显式报错更危险。
    """

    def test_non_str_host_raises_connection_error(self):
        for bad in (None, 123, b"host", 3.5):
            with self.subTest(host=bad):
                with self.assertRaises(SSHConnectionError) as ctx:
                    ssh_utils.validate_ssh_target(bad, "u")
                message = str(ctx.exception)
                self.assertIn(repr(bad), message)
                self.assertIn(type(bad).__name__, message)

    def test_non_str_truthy_user_raises_connection_error(self):
        for bad in (123, b"u", 3.5):
            with self.subTest(user=bad):
                with self.assertRaises(SSHConnectionError) as ctx:
                    ssh_utils.validate_ssh_target("h1", bad)
                message = str(ctx.exception)
                self.assertIn(repr(bad), message)
                self.assertIn(type(bad).__name__, message)

    def test_falsy_non_str_user_falls_back_to_current_user(self):
        # None / 0 表示回退当前用户：保持既有 `not user` 语义，不因类型报错
        for user in (None, 0):
            with self.subTest(user=user):
                ssh_utils.validate_ssh_target("h1", user)

    def test_legal_str_targets_are_unchanged(self):
        for host, user in (
            ("h1", ""),
            ("h1", "u"),
            ("::1", ""),
            ("[2001:db8::1]", "deploy.user-1"),
            ("应用服务器_1", ""),
        ):
            with self.subTest(host=host, user=user):
                ssh_utils.validate_ssh_target(host, user)


if __name__ == "__main__":
    unittest.main()
