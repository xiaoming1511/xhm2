# -*- coding: utf-8 -*-
"""beifen_rollback（JAR 回滚）关键路径测试。

SSH 全部 mock：
- 备份列表解析（glob 展开、非法时间戳、空输出）；
- 单文件恢复命令与结果；
- list-only 输出；
- 每台主机只恢复每个 JAR 的最新备份；
- 回滚入口对不可达主机、list-only、成功/失败计数的处理。
"""

import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.deploy.beifen import beifen_rollback as rb


class DefaultBaseTest(unittest.TestCase):
    def test_uses_deploy_config(self):
        with mock.patch("modules.deploy.config.DEFAULT_DEPLOY_BASE", "/opt/base"):
            self.assertEqual(rb._get_default_deploy_base(), "/opt/base")


class ListBackupsTest(unittest.TestCase):
    def test_invalid_timestamp_warns_and_returns_empty(self):
        with (
            mock.patch.object(rb, "run_remote_command") as remote,
            mock.patch.object(rb, "safe_print") as printer,
        ):
            self.assertEqual(rb._list_backups("h", "/app", "u", "not-a-ts"), [])
        remote.assert_not_called()
        self.assertIn("非法的时间戳", printer.call_args.args[0])

    def test_command_failure_and_empty_output(self):
        with mock.patch.object(rb, "run_remote_command", return_value=(False, "")):
            self.assertEqual(rb._list_backups("h", "/app", "u"), [])
        with mock.patch.object(rb, "run_remote_command", return_value=(True, "  \n")):
            self.assertEqual(rb._list_backups("h", "/app", "u"), [])

    def test_parses_names_timestamps_and_basenames(self):
        output = "/app/a.jar_20240101120000\n/app/b.jar_20240101120001\n"
        with mock.patch.object(rb, "run_remote_command", return_value=(True, output)) as remote:
            backups = rb._list_backups("h", "/app/", "u")
        self.assertEqual(
            backups,
            [
                {"jar": "a.jar", "timestamp": "20240101120000", "file": "a.jar_20240101120000"},
                {"jar": "b.jar", "timestamp": "20240101120001", "file": "b.jar_20240101120001"},
            ],
        )
        cmd = remote.call_args.args[1]
        self.assertIn("*.jar_2*", cmd)
        self.assertIn("/app/*.jar_2*", cmd)

    def test_timestamp_filter_is_applied_unquoted(self):
        with mock.patch.object(rb, "run_remote_command", return_value=(True, "")) as remote:
            rb._list_backups("h", "/app", "u", "20240101")
        self.assertIn("*.jar_20240101*", remote.call_args.args[1])


class RestoreTest(unittest.TestCase):
    def test_restore_single_success_and_failure(self):
        with mock.patch.object(rb, "run_remote_command", return_value=(True, "OK")) as remote:
            self.assertTrue(rb._restore_single("h", "/app/", "a.jar", "a.jar_20240101", "u"))
        cmd = remote.call_args.args[1]
        self.assertIn("/app/a.jar_20240101", cmd)
        self.assertIn("/app/a.jar ", cmd)
        with mock.patch.object(rb, "run_remote_command", return_value=(True, "no-marker")):
            self.assertFalse(rb._restore_single("h", "/app", "a.jar", "bak", "u"))
        with mock.patch.object(rb, "run_remote_command", return_value=(False, "cp failed")):
            self.assertFalse(rb._restore_single("h", "/app", "a.jar", "bak", "u"))

    def test_list_only_prints_backups_per_host(self):
        with (
            mock.patch.object(
                rb,
                "_list_backups",
                side_effect=[
                    [],
                    [{"file": "a.jar_20240101", "timestamp": "20240101", "jar": "a.jar"}],
                ],
            ),
            mock.patch.object(rb, "safe_print") as printer,
        ):
            rb._list_only(["1.1.1.1", "1.1.1.2"], {"1.1.1.1": "h1"}, "/app", "u")
        text = "\n".join(str(call.args[0]) for call in printer.call_args_list)
        self.assertIn("h1 (1.1.1.1)", text)
        self.assertIn("(无可用备份)", text)
        self.assertIn("a.jar_20240101", text)


class RestoreAllTest(unittest.TestCase):
    def test_no_backups_skips_host(self):
        with (
            mock.patch.object(rb, "_list_backups", return_value=[]),
            mock.patch.object(rb, "safe_print") as printer,
        ):
            self.assertEqual(rb._restore_all(["1.1.1.1"], {}, "/app", "u"), (0, 0))
        self.assertIn("无可用备份", printer.call_args.args[0])

    def test_restores_latest_backup_per_jar(self):
        backups = [
            {"jar": "a.jar", "timestamp": "20240101", "file": "a.jar_20240101"},
            {"jar": "a.jar", "timestamp": "20240102", "file": "a.jar_20240102"},
            {"jar": "b.jar", "timestamp": "20240101", "file": "b.jar_20240101"},
        ]
        with (
            mock.patch.object(rb, "_list_backups", return_value=backups),
            mock.patch.object(rb, "_restore_single", return_value=True) as restore,
            mock.patch.object(rb, "safe_print"),
        ):
            restored, fail = rb._restore_all(["1.1.1.1"], {"1.1.1.1": "h1"}, "/app", "u")

        self.assertEqual((restored, fail), (2, 0))
        restored_files = [call.args[3] for call in restore.call_args_list]
        self.assertEqual(restored_files, ["a.jar_20240102", "b.jar_20240101"])

    def test_failed_restore_is_counted(self):
        backups = [{"jar": "a.jar", "timestamp": "20240101", "file": "a.jar_20240101"}]
        with (
            mock.patch.object(rb, "_list_backups", return_value=backups),
            mock.patch.object(rb, "_restore_single", return_value=False),
            mock.patch.object(rb, "safe_print"),
        ):
            self.assertEqual(rb._restore_all(["1.1.1.1"], {}, "/app", "u"), (0, 1))


class RollbackExecuteTest(unittest.TestCase):
    def _raw(self):
        return {
            "hosts_addr_map": {"h1": "1.1.1.1"},
            "group_vars": {"jar": {"deploy_base": "/opt/app"}},
        }

    def test_no_reachable_hosts_returns_zero(self):
        deploy = mock.MagicMock()
        deploy._check_ssh_batch.return_value = {"1.1.1.1": False}
        with (
            mock.patch.object(rb, "_deploy_mod", deploy),
            mock.patch.object(rb, "safe_print") as printer,
        ):
            self.assertEqual(rb.rollback_execute(["1.1.1.1"], self._raw(), "u"), (0, 0))
        self.assertIn("SSH 全部不可达", printer.call_args.args[0])

    def test_list_only_uses_group_vars_base(self):
        deploy = mock.MagicMock()
        deploy._check_ssh_batch.return_value = {"1.1.1.1": True}
        with (
            mock.patch.object(rb, "_deploy_mod", deploy),
            mock.patch.object(rb, "_list_only") as list_only,
            mock.patch.object(rb, "safe_print"),
        ):
            self.assertEqual(
                rb.rollback_execute(["1.1.1.1"], self._raw(), "u", list_only=True), (0, 0)
            )
        list_only.assert_called_once_with(["1.1.1.1"], {"1.1.1.1": "h1"}, "/opt/app", "u", None)

    def test_restore_counts_are_returned(self):
        deploy = mock.MagicMock()
        deploy._check_ssh_batch.return_value = {"1.1.1.1": True}
        with (
            mock.patch.object(rb, "_deploy_mod", deploy),
            mock.patch.object(rb, "_restore_all", return_value=(3, 1)) as restore,
            mock.patch.object(rb, "safe_print"),
        ):
            self.assertEqual(rb.rollback_execute(["1.1.1.1"], self._raw(), "u"), (3, 1))
        restore.assert_called_once_with(["1.1.1.1"], {"1.1.1.1": "h1"}, "/opt/app", "u", None)

    def test_default_deploy_base_when_group_vars_missing(self):
        deploy = mock.MagicMock()
        deploy._check_ssh_batch.return_value = {"1.1.1.1": True}
        raw = {"hosts_addr_map": {}, "group_vars": {}}
        with (
            mock.patch.object(rb, "_deploy_mod", deploy),
            mock.patch.object(rb, "_get_default_deploy_base", return_value="/default"),
            mock.patch.object(rb, "_list_only") as list_only,
            mock.patch.object(rb, "safe_print"),
        ):
            rb.rollback_execute(["1.1.1.1"], raw, "u", list_only=True)
        self.assertEqual(list_only.call_args.args[2], "/default")


if __name__ == "__main__":
    unittest.main()
