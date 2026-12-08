# -*- coding: utf-8 -*-
"""``tests/smoke/prod_smoke_readonly.py`` 护栏单测。

全部 mock 外部调用：不启动 SSH、不连接任何 Nacos、不发起网络请求。
覆盖拒绝分支、参数校验、命令白名单与日志不泄露口令。
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tests.smoke import prod_smoke_readonly as prod


def _run_main(env, argv):
    """在隔离的 env 下运行 main，返回 (退出码, stdout, stderr)。"""
    stdout, stderr = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, env, clear=True):
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = prod.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


class ParseHostsTest(unittest.TestCase):
    def test_empty_values(self):
        self.assertEqual(prod.parse_hosts(None), [])
        self.assertEqual(prod.parse_hosts(""), [])
        self.assertEqual(prod.parse_hosts(" , ,"), [])

    def test_strips_and_preserves_order(self):
        self.assertEqual(prod.parse_hosts(" b , a ,b "), ["b", "a", "b"])


class RefusalTest(unittest.TestCase):
    """三道闸门任一不满足都必须拒绝，且不调用任何外部检查。"""

    def _assert_refused(self, env, confirm):
        with mock.patch.object(prod, "run_remote_command") as ssh:
            with mock.patch.object(prod.nacos, "_login_nacos") as login:
                code, _out, err = _run_main(env, ["--confirm-hosts", confirm])
        self.assertEqual(code, prod.REFUSED)
        self.assertIn("拒绝执行生产只读 smoke", err)
        ssh.assert_not_called()
        login.assert_not_called()
        return err

    def test_requires_explicit_opt_in(self):
        err = self._assert_refused(
            {"XHM_PROD_HOSTS": "10.0.0.1", "XHM_PROD_SMOKE": "0"},
            "10.0.0.1",
        )
        self.assertIn("XHM_PROD_SMOKE 未设置为 1", err)

    def test_requires_explicit_hosts(self):
        err = self._assert_refused({"XHM_PROD_SMOKE": "1"}, "")
        self.assertIn("XHM_PROD_HOSTS 为空或未设置", err)

    def test_confirm_must_match_exactly(self):
        env = {"XHM_PROD_SMOKE": "1", "XHM_PROD_HOSTS": "10.0.0.1,10.0.0.2"}
        err = self._assert_refused(env, "10.0.0.1")
        self.assertIn("--confirm-hosts 与 XHM_PROD_HOSTS 清单不一致", err)

    def test_confirm_superset_is_rejected(self):
        env = {"XHM_PROD_SMOKE": "1", "XHM_PROD_HOSTS": "10.0.0.1"}
        err = self._assert_refused(env, "10.0.0.1,10.0.0.2")
        self.assertIn("不一致", err)

    def test_no_builtin_default_hosts(self):
        # 只设置开关、不提供任何目标时，绝不能从内置默认值继续。
        targets, reason = prod.resolve_targets({"XHM_PROD_SMOKE": "1"}, "")
        self.assertIsNone(targets)
        self.assertIsNotNone(reason)


class AllowedRunTest(unittest.TestCase):
    """通过护栏后只调用白名单只读命令。"""

    def setUp(self):
        self.ssh_calls = []
        self.login_calls = []
        self.query_calls = []

        def fake_ssh(host, command, timeout=60):
            self.ssh_calls.append((host, command, timeout))
            return True, "ok"

        def fake_login(hosts):
            self.login_calls.append(list(hosts))
            return "test-token", "{}:8848".format(hosts[0])

        def fake_query(addr, token, app):
            self.query_calls.append((addr, token, app))
            return app, ["192.0.2.1"], False

        self._patchers = [
            mock.patch.object(prod, "run_remote_command", side_effect=fake_ssh),
            mock.patch.object(prod.nacos, "_login_nacos", side_effect=fake_login),
            mock.patch.object(prod.nacos, "_query_one_app", side_effect=fake_query),
        ]
        for patcher in self._patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_success_runs_only_readonly_whitelist(self):
        env = {
            "XHM_PROD_SMOKE": "1",
            "XHM_PROD_HOSTS": "10.0.0.1,10.0.0.2",
            "XHM_PROD_NACOS_APPS": "app1,app2",
            "NACOS_PASS": "top-secret-password",
        }
        code, out, err = _run_main(env, ["--confirm-hosts", "10.0.0.1,10.0.0.2"])

        self.assertEqual(code, prod.OK, out + err)
        self.assertEqual(
            [call[1] for call in self.ssh_calls],
            ["true", "uname -a"] * 2,
        )
        self.assertTrue(all(call[2] == prod.SSH_TIMEOUT for call in self.ssh_calls))
        self.assertEqual(self.login_calls, [["10.0.0.1"], ["10.0.0.2"]])
        self.assertEqual(
            [call[2] for call in self.query_calls],
            ["app1", "app2", "app1", "app2"],
        )
        self.assertNotIn("top-secret-password", out + err)
        self.assertNotIn("test-token", out + err)

    def test_ssh_failure_makes_exit_code_one(self):
        prod.run_remote_command.side_effect = lambda *args, **kwargs: (False, "boom")
        env = {"XHM_PROD_SMOKE": "1", "XHM_PROD_HOSTS": "10.0.0.1", "NACOS_PASS": "x"}
        code, out, _err = _run_main(env, ["--confirm-hosts", "10.0.0.1"])
        self.assertEqual(code, prod.FAILED)
        self.assertIn("失败", out)

    def test_missing_apps_skips_query_but_still_checks_ssh(self):
        env = {"XHM_PROD_SMOKE": "1", "XHM_PROD_HOSTS": "10.0.0.1", "NACOS_PASS": "x"}
        code, out, _err = _run_main(env, ["--confirm-hosts", "10.0.0.1"])
        self.assertEqual(code, prod.OK)
        self.assertEqual(self.query_calls, [])
        self.assertIn("跳过实例查询", out)

    def test_login_failure_is_reported_without_secret(self):
        prod.nacos._login_nacos.side_effect = lambda hosts: (None, None)
        env = {
            "XHM_PROD_SMOKE": "1",
            "XHM_PROD_HOSTS": "10.0.0.1",
            "NACOS_PASS": "never-print-me",
        }
        code, out, _err = _run_main(env, ["--confirm-hosts", "10.0.0.1"])
        self.assertEqual(code, prod.FAILED)
        self.assertIn("nacos-login: 失败", out)
        self.assertNotIn("never-print-me", out)


class ReadonlyCommandWhitelistTest(unittest.TestCase):
    def test_commands_are_readonly(self):
        commands = [command for _label, command in prod.ssh_readonly_commands()]
        self.assertEqual(commands, ["true", "uname -a"])
        for command in commands:
            for forbidden in ("rm ", ">", "sudo", "systemctl", "mv ", "dd "):
                self.assertNotIn(forbidden, command)


if __name__ == "__main__":
    unittest.main()
