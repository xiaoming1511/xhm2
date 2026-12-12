# -*- coding: utf-8 -*-
"""beifen（JAR 增量部署 CLI）关键路径测试。

inventory / 文件系统 / 部署子模块全部 mock 或使用临时目录：
- 参数解析（部署 / dry-run / 回滚 / --timestamp）；
- 更新目录校验、禁用主机过滤与目标解析；
- 分发计划输出、文件锁与 dry-run；
- 部署主流程的早退分支与退出码。
"""

import datetime
import os
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.deploy.beifen import beifen


class DefaultsAndDelegatesTest(unittest.TestCase):
    def test_default_update_dir(self):
        with (
            mock.patch("modules.deploy.config.UPDATE_BASE", "/app/update"),
            mock.patch.object(beifen, "format_timestamp", return_value="20260101"),
        ):
            self.assertEqual(beifen._default_update_dir(), "/app/update/V20260101")

    def test_module_delegates(self):
        checksum = beifen._get_checksum()
        self.assertTrue(hasattr(checksum, "get_local_md5"))
        self.assertIs(beifen._get_checksum(), checksum)
        self.assertTrue(hasattr(beifen._get_deploy(), "deploy_by_jar"))
        self.assertTrue(hasattr(beifen._get_rollback(), "rollback_execute"))

    def test_md5_forwarding(self):
        fake = SimpleNamespace(
            get_local_md5=mock.Mock(return_value="a"),
            get_remote_md5=mock.Mock(return_value="b"),
        )
        with mock.patch.object(beifen, "_get_checksum", return_value=fake):
            self.assertEqual(beifen.get_local_md5("/tmp/a.jar"), "a")
            self.assertEqual(beifen.get_remote_md5("h", "/p", "u"), "b")
        fake.get_local_md5.assert_called_once_with("/tmp/a.jar")
        fake.get_remote_md5.assert_called_once_with("h", "/p", "u")

    def test_remote_user_from_common_config(self):
        with mock.patch("common.config.DEFAULT_REMOTE_USER", "deployer"):
            self.assertEqual(beifen._remote_user(), "deployer")


class CliParsingTest(unittest.TestCase):
    def test_cli_tokens_extracts_timestamp_and_ignores_flags(self):
        args, ts = beifen._parse_cli_tokens(
            ["--json", "--dry-run", "a", "--timestamp", "20240101", "--rollback", "b"]
        )
        self.assertEqual(args, ["a", "b"])
        self.assertEqual(ts, "20240101")

    def test_cli_tokens_missing_timestamp_value_exits(self):
        with mock.patch.object(beifen, "safe_print") as printer:
            with self.assertRaises(SystemExit) as ctx:
                beifen._parse_cli_tokens(["--timestamp"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("--timestamp 需要指定值", printer.call_args.args[0])

    def test_parse_args_deploy_forms(self):
        with mock.patch.object(sys, "argv", ["beifen.py"]), mock.patch.object(beifen, "safe_print"):
            with self.assertRaises(SystemExit) as ctx:
                beifen._parse_args()
        self.assertEqual(ctx.exception.code, 2)

        with (
            mock.patch.object(sys, "argv", ["beifen.py", "a"]),
            mock.patch.object(beifen, "_default_update_dir", return_value="/def"),
        ):
            self.assertEqual(beifen._parse_args()[:2], ("/def", "a"))

        with mock.patch.object(sys, "argv", ["beifen.py", "/upd", "a", "--dry-run", "--json"]):
            parsed = beifen._parse_args()
        self.assertEqual(parsed, ("/upd", "a", True, True, False, False, None))

    def test_parse_args_rollback_forms(self):
        with (
            mock.patch.object(sys, "argv", ["beifen.py", "--rollback"]),
            mock.patch.object(beifen, "safe_print"),
        ):
            with self.assertRaises(SystemExit) as ctx:
                beifen._parse_args()
        self.assertEqual(ctx.exception.code, 2)

        with mock.patch.object(
            sys, "argv", ["beifen.py", "--rollback", "--list", "--timestamp", "1", "grp", "--json"]
        ):
            parsed = beifen._parse_args()
        self.assertEqual(parsed, (None, "grp", True, False, True, True, "1"))

    def test_parse_args_rejects_rollback_with_dry_run(self):
        with (
            mock.patch.object(sys, "argv", ["beifen.py", "--rollback", "--dry-run", "grp"]),
            mock.patch.object(beifen, "safe_print"),
        ):
            with self.assertRaises(SystemExit) as ctx:
                beifen._parse_args()
        self.assertEqual(ctx.exception.code, 2)


class InventoryTargetTest(unittest.TestCase):
    def test_filter_enabled_hosts(self):
        raw = {
            "hosts_addr_map": {"h1": "1.1.1.1", "h2": "1.1.1.2", "h3": "1.1.1.3"},
            "hosts_enabled": {"h2": False, "h3": True},
        }
        with mock.patch.object(beifen, "safe_print") as printer:
            self.assertEqual(
                beifen._filter_enabled_hosts(["1.1.1.1", "1.1.1.2", "1.1.1.3"], raw),
                ["1.1.1.1", "1.1.1.3"],
            )
        self.assertIn("已禁用", printer.call_args.args[0])

    def test_resolve_target_ips(self):
        with (
            mock.patch.object(beifen, "parse_ips", return_value=["1.1.1.1"]) as parse,
            mock.patch.object(
                beifen, "_filter_enabled_hosts", return_value=["1.1.1.1"]
            ) as filter_enabled,
        ):
            self.assertEqual(beifen._resolve_target_ips("grp", {"raw": 1}), ["1.1.1.1"])
        parse.assert_called_once_with("grp")
        filter_enabled.assert_called_once_with(["1.1.1.1"], {"raw": 1})

    def test_lock_key_is_order_independent(self):
        one = beifen._beifen_lock_key(["2.2.2.2", "1.1.1.1"])
        two = beifen._beifen_lock_key(["1.1.1.1", "2.2.2.2"])
        self.assertEqual(one, two)
        self.assertTrue(one.startswith("beifen:hosts:"))
        self.assertNotEqual(one, beifen._beifen_lock_key(["1.1.1.1"]))


class UpdateDirTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_beifen_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def test_missing_dir_raises(self):
        with self.assertRaises(beifen.XhmError) as ctx:
            beifen._validate_update_dir(os.path.join(self.work, "missing"))
        self.assertIn("更新目录不存在", str(ctx.exception))

    def test_dir_without_jars_raises(self):
        with self.assertRaises(beifen.XhmError) as ctx:
            beifen._validate_update_dir(self.work)
        self.assertIn("未找到 JAR", str(ctx.exception))

    def test_collects_jar_files_only(self):
        for name in ("a.jar", "b.jar", "note.txt"):
            with open(os.path.join(self.work, name), "w", encoding="utf-8") as handle:
                handle.write("x")
        self.assertEqual(sorted(beifen._validate_update_dir(self.work)), ["a.jar", "b.jar"])


class LogPlanTest(unittest.TestCase):
    def test_distribution_plan_uses_hostnames(self):
        fmt = mock.MagicMock()
        raw = {"hosts_addr_map": {"h1": "1.1.1.1", "h2": "1.1.1.2"}}
        beifen._log_distribution_plan(fmt, {"a.jar": ["1.1.1.1", "1.1.1.2"]}, raw)
        fmt.info.assert_any_call("分发计划:")
        fmt.info.assert_any_call("  a.jar -> h1, h2 [2台]")


class DeployPhaseTest(unittest.TestCase):
    def _run(self, lock="/tmp/lock", counts=(1, 2, 0)):
        fmt = mock.MagicMock()
        fmt.json_mode = True
        deploy_mod = mock.MagicMock()
        deploy_mod.deploy_by_jar.return_value = counts
        with (
            mock.patch.object(beifen, "acquire_lock", return_value=lock) as acquire,
            mock.patch.object(beifen, "release_lock") as release,
            mock.patch.object(beifen, "format_timestamp", return_value="20260101120000"),
            mock.patch.object(beifen, "_output_deploy_result") as output,
        ):
            beifen._run_deploy_phase(
                deploy_mod,
                {"a.jar": ["1.1.1.1"]},
                "/upd",
                {},
                "u",
                fmt,
                datetime.datetime.now(),
                ["1.1.1.1"],
            )
        return fmt, deploy_mod, acquire, release, output

    def test_lock_failure_reports_error_without_deploying(self):
        fmt, deploy_mod, _acquire, _release, output = self._run(lock=None)
        self.assertTrue(fmt.error.called)
        deploy_mod.deploy_by_jar.assert_not_called()
        output.assert_not_called()

    def test_success_deploys_with_timestamp_and_releases_lock(self):
        _fmt, deploy_mod, acquire, release, output = self._run()
        acquire.assert_called_once()
        deploy_mod.deploy_by_jar.assert_called_once_with(
            {"a.jar": ["1.1.1.1"]}, "/upd", {}, "u", "20260101120000"
        )
        release.assert_called_once_with("/tmp/lock")
        output.assert_called_once()


class MainDeployTest(unittest.TestCase):
    def _run(
        self,
        raw=None,
        validate=None,
        targets=None,
        jar_map=None,
        dry_run=False,
        validate_error=None,
        resolve_error=None,
    ):
        fmt = mock.MagicMock()
        fmt.json_mode = False
        fmt.output_result.return_value = 0
        deploy_mod = mock.MagicMock()
        deploy_mod.build_jar_hosts_map.return_value = (
            {"a.jar": ["1.1.1.1"]} if jar_map is None else jar_map
        )
        validate_kwargs = (
            {"side_effect": validate_error}
            if validate_error
            else {"return_value": validate if validate is not None else ["a.jar"]}
        )
        resolve_kwargs = (
            {"side_effect": resolve_error}
            if resolve_error
            else {"return_value": ["1.1.1.1"] if targets is None else targets}
        )
        with (
            mock.patch.object(beifen, "create_formatter", return_value=fmt),
            mock.patch.object(
                beifen,
                "get_raw_inventory",
                return_value=raw
                if raw is not None
                else {"group_vars": {"jar": {"deploy_base": "/opt"}}},
            ),
            mock.patch.object(beifen, "_validate_update_dir", **validate_kwargs) as validate_call,
            mock.patch.object(beifen, "_remote_user", return_value="u"),
            mock.patch.object(beifen, "_resolve_target_ips", **resolve_kwargs),
            mock.patch.object(beifen, "_get_deploy", return_value=deploy_mod),
            mock.patch.object(beifen, "_log_distribution_plan"),
            mock.patch.object(beifen, "_run_deploy_phase") as phase,
        ):
            try:
                beifen._main_deploy("/upd", "grp", False, dry_run)
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, fmt, deploy_mod, phase, validate_call

    def test_missing_jar_group_config_reports_error(self):
        code, fmt, _deploy, phase, _validate = self._run(raw={})
        self.assertEqual(code, 0)
        self.assertTrue(fmt.error.called)
        phase.assert_not_called()

    def test_invalid_update_dir_reports_error(self):
        code, fmt, _deploy, phase, _validate = self._run(
            validate_error=beifen.XhmError("更新目录不存在: /upd")
        )
        self.assertEqual(code, 0)
        self.assertTrue(fmt.error.called)
        self.assertIn("更新目录不存在", fmt.error.call_args.args[0])
        phase.assert_not_called()

    def test_target_resolution_error_and_empty_targets(self):
        code, fmt, _deploy, phase, _validate = self._run(resolve_error=ValueError("bad target"))
        self.assertEqual(code, 0)
        self.assertIn("目标解析失败", fmt.error.call_args.args[0])

        code, fmt, _deploy, phase, _validate = self._run(targets=[])
        self.assertEqual(code, 0)
        self.assertTrue(fmt.error.called)
        phase.assert_not_called()

    def test_no_jar_matches_reports_error(self):
        code, fmt, _deploy, phase, _validate = self._run(jar_map={})
        self.assertEqual(code, 0)
        self.assertIn("未匹配到目标主机", fmt.error.call_args.args[0])
        phase.assert_not_called()

    def test_dry_run_skips_deploy_phase(self):
        code, fmt, deploy_mod, phase, _validate = self._run(dry_run=True)
        self.assertEqual(code, 0)
        phase.assert_not_called()
        deploy_mod.build_jar_hosts_map.assert_called_once()
        self.assertTrue(fmt.success.called)
        self.assertIn("Dry-run", fmt.success.call_args.args[0])

    def test_normal_deploy_calls_phase(self):
        code, _fmt, _deploy, phase, _validate = self._run()
        self.assertEqual(code, 0)
        phase.assert_called_once()


class MainDispatchTest(unittest.TestCase):
    def test_main_dispatches_rollback_and_deploy(self):
        parsed_deploy = ("/upd", "grp", False, True, False, False, None)
        parsed_rollback = (None, "grp", True, False, True, True, "1")
        with (
            mock.patch.object(beifen, "_parse_args", return_value=parsed_deploy),
            mock.patch.object(beifen, "_main_deploy") as deploy,
            mock.patch.object(beifen, "_main_rollback") as rollback,
        ):
            beifen.main()
        deploy.assert_called_once_with("/upd", "grp", False, True)
        rollback.assert_not_called()

        with (
            mock.patch.object(beifen, "_parse_args", return_value=parsed_rollback),
            mock.patch.object(beifen, "_main_deploy") as deploy,
            mock.patch.object(beifen, "_main_rollback") as rollback,
        ):
            beifen.main()
        rollback.assert_called_once_with("grp", True, True, "1")
        deploy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
