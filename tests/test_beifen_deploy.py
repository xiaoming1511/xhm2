#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""modules/deploy/beifen/beifen_deploy.py 单测：路由映射、SSH 预检、部署与回滚。

远程命令、scp/rsync、ansible 清单全部 mock；不连接任何主机。
"""

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from modules.deploy.beifen import beifen_deploy as bd


class DelegateTest(unittest.TestCase):
    def test_default_deploy_base_comes_from_deploy_config(self):
        from modules.deploy.config import DEFAULT_DEPLOY_BASE

        self.assertEqual(bd._get_default_deploy_base(), DEFAULT_DEPLOY_BASE)

    def test_parallel_workers_comes_from_deploy_config(self):
        from modules.deploy.config import PARALLEL_MAX_WORKERS

        self.assertEqual(bd._get_parallel_max_workers(), PARALLEL_MAX_WORKERS)

    def test_checksum_module_loads(self):
        module = bd._get_checksum()
        self.assertTrue(hasattr(module, "deploy_jar_to_remote"))
        self.assertTrue(hasattr(module, "process_backup_and_md5_check"))
        self.assertIs(bd._get_checksum(), module)

    def test_deploy_jar_to_remote_forwards(self):
        fake = SimpleNamespace(deploy_jar_to_remote=mock.Mock(return_value=(True, "ok")))
        with mock.patch.object(bd, "_get_checksum", return_value=fake):
            result = bd.deploy_jar_to_remote("1.1.1.1", "/app", "/tmp/a.jar", "a.jar", "u")
        self.assertEqual(result, (True, "ok"))
        fake.deploy_jar_to_remote.assert_called_once_with(
            "1.1.1.1", "/app", "/tmp/a.jar", "a.jar", "u"
        )

    def test_process_backup_and_md5_check_forwards(self):
        fake = SimpleNamespace(process_backup_and_md5_check=mock.Mock(return_value="BACKUP_DONE"))
        with mock.patch.object(bd, "_get_checksum", return_value=fake):
            result = bd.process_backup_and_md5_check(
                "1.1.1.1", "/app", "a.jar", "/tmp/a.jar", "u", "20260101"
            )
        self.assertEqual(result, "BACKUP_DONE")
        fake.process_backup_and_md5_check.assert_called_once_with(
            "1.1.1.1", "/app", "a.jar", "/tmp/a.jar", "u", "20260101"
        )


class SmallHelpersTest(unittest.TestCase):
    def test_apps_to_jars(self):
        self.assertEqual(bd._apps_to_jars(None), [])
        self.assertEqual(bd._apps_to_jars("not-a-list"), [])
        apps = [{"jar": "a.jar"}, {"jar": ""}, {"other": 1}, "string", {"jar": "b.jar"}]
        self.assertEqual(bd._apps_to_jars(apps), ["a.jar", "b.jar"])

    def test_dedupe_keeps_first_occurrence_order(self):
        self.assertEqual(bd._dedupe(["b", "a", "b", "c", "a"]), ["b", "a", "c"])
        self.assertEqual(bd._dedupe([]), [])

    def test_as_bool(self):
        self.assertTrue(bd._as_bool(True))
        self.assertFalse(bd._as_bool(False))
        for text in ("1", "true", "TRUE", " yes ", "on"):
            self.assertTrue(bd._as_bool(text), text)
        for text in ("0", "false", "no", "off", "random", ""):
            self.assertFalse(bd._as_bool(text), text)
        self.assertTrue(bd._as_bool(2))
        self.assertFalse(bd._as_bool(0))
        self.assertFalse(bd._as_bool([]))


class RoleJarsMapTest(unittest.TestCase):
    def test_builds_map_and_skips_empty_roles(self):
        def fake_yaml(path):
            if "role_a" in path:
                return {"apps_base": [{"jar": "a.jar"}, {"jar": None}, "junk"]}
            return {"apps_base": []}

        with (
            mock.patch.object(bd, "discover_role_group_names", return_value=["role_a", "role_b"]),
            mock.patch.object(bd, "_yaml_load", side_effect=fake_yaml) as loader,
        ):
            result = bd._build_role_jars_map()
        self.assertEqual(result, {"role_a": ["a.jar"]})
        self.assertEqual(loader.call_count, 2)
        self.assertEqual(
            loader.call_args_list[0].args[0],
            os.path.join(bd.ANSIBLE_GROUP_VARS_DIR, "role_a.yml"),
        )

    def test_none_apps_base(self):
        with (
            mock.patch.object(bd, "discover_role_group_names", return_value=["role_x"]),
            mock.patch.object(bd, "_yaml_load", return_value={"apps_base": None}),
        ):
            self.assertEqual(bd._build_role_jars_map(), {})


class RawInventoryRoutingTest(unittest.TestCase):
    def test_get_scope_hostnames(self):
        raw = {"hosts_addr_map": {"h1": "1.1.1.1", "h2": "2.2.2.2"}}
        scope, mapping = bd._get_scope_hostnames(["1.1.1.1", "3.3.3.3"], raw)
        self.assertEqual(scope, {"h1"})
        self.assertEqual(mapping, raw["hosts_addr_map"])

    def test_get_scope_hostnames_without_map(self):
        scope, mapping = bd._get_scope_hostnames(["1.1.1.1"], {})
        self.assertEqual(scope, set())
        self.assertEqual(mapping, {})

    def test_emergency_jars_disabled(self):
        self.assertEqual(bd._get_emergency_jars({}), set())
        self.assertEqual(
            bd._get_emergency_jars({"group_vars": {"jar": {"emergency_enabled": False}}}),
            set(),
        )

    def test_emergency_jars_enabled_string_truthy(self):
        raw = {
            "group_vars": {
                "jar": {
                    "emergency_enabled": "yes",
                    "emergency_apps": [{"jar": "e.jar"}, {"jar": "f.jar"}],
                }
            }
        }
        self.assertEqual(bd._get_emergency_jars(raw), {"e.jar", "f.jar"})

    def test_emergency_jars_invalid_apps(self):
        raw = {"group_vars": {"jar": {"emergency_enabled": True, "emergency_apps": "not-a-list"}}}
        self.assertEqual(bd._get_emergency_jars(raw), set())

    def test_build_role_host_map_filters_scope_and_target(self):
        role_jars = {"r1": ["a.jar"], "r2": ["b.jar"]}
        aliases = {"r1": ["h1", "h2", "h3"]}
        hosts_addr_map = {"h1": "1.1.1.1", "h2": "2.2.2.2"}
        result = bd._build_role_host_map(
            role_jars, aliases, hosts_addr_map, {"h1", "h2"}, {"1.1.1.1"}
        )
        self.assertEqual(result, {"r1": ["1.1.1.1"], "r2": []})

    def test_build_host_extra_jars(self):
        host_vars = {
            "h1": {"apps_extra": [{"jar": "x.jar"}]},
            "h2": {"apps_extra": []},
            "h3": {},
        }
        self.assertEqual(bd._build_host_extra_jars(host_vars), {"h1": ["x.jar"]})

    def test_match_jar_hosts_merges_role_and_host_extra(self):
        matched = bd._match_jar_hosts(
            "j.jar",
            {"r": ["j.jar"]},
            {"r": ["1.1.1.1"]},
            {"h1": ["j.jar"], "h2": ["j.jar"]},
            {"h1": "2.2.2.2", "h2": "3.3.3.3"},
            {"1.1.1.1", "2.2.2.2"},
        )
        self.assertEqual(matched, ["1.1.1.1", "2.2.2.2"])

    def test_match_jar_hosts_dedupes(self):
        matched = bd._match_jar_hosts(
            "j.jar",
            {"r": ["j.jar"]},
            {"r": ["1.1.1.1"]},
            {"h1": ["j.jar"]},
            {"h1": "1.1.1.1"},
            {"1.1.1.1"},
        )
        self.assertEqual(matched, ["1.1.1.1"])


class BuildJarHostsMapTest(unittest.TestCase):
    def setUp(self):
        self.raw = {
            "hosts_addr_map": {"h1": "1.1.1.1"},
            "host_vars": {"h1": {"apps_extra": [{"jar": "extra.jar"}]}},
            "group_vars": {
                "jar": {"emergency_enabled": True, "emergency_apps": [{"jar": "em.jar"}]}
            },
        }
        self.patches = [
            mock.patch.object(bd, "_build_role_jars_map", return_value={"role": ["role.jar"]}),
            mock.patch.object(bd, "load_ansible_aliases", return_value={"role": ["h1"]}),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_routing(self):
        with mock.patch.object(bd, "safe_print") as printer:
            result = bd.build_jar_hosts_map(
                ["1.1.1.1", "2.2.2.2"],
                ["em.jar", "role.jar", "extra.jar", "none.jar"],
                self.raw,
            )
        self.assertEqual(result["em.jar"], ["1.1.1.1", "2.2.2.2"])
        self.assertEqual(result["role.jar"], ["1.1.1.1"])
        self.assertEqual(result["extra.jar"], ["1.1.1.1"])
        self.assertNotIn("none.jar", result)
        self.assertTrue(
            any("none.jar 未匹配到目标主机" in call.args[0] for call in printer.call_args_list)
        )

    def test_emergency_disabled(self):
        raw = dict(self.raw)
        raw["group_vars"] = {}
        result = bd.build_jar_hosts_map(["1.1.1.1"], ["em.jar"], raw)
        self.assertEqual(result, {})


class SshCheckTest(unittest.TestCase):
    def test_single_ssh(self):
        with mock.patch.object(bd, "run_remote_command", return_value=(True, "OK")) as remote:
            self.assertEqual(bd._check_single_ssh("1.1.1.1", "u"), ("1.1.1.1", True))
        remote.assert_called_once_with("1.1.1.1", "echo 'OK'", user="u", timeout=10)

    def test_batch_success_failure_and_exception(self):
        def fake_check(host_ip, remote_user):
            if host_ip == "2.2.2.2":
                raise RuntimeError("kaboom")
            return host_ip, host_ip != "3.3.3.3"

        with (
            mock.patch.object(bd, "_check_single_ssh", side_effect=fake_check),
            mock.patch.object(bd, "_get_parallel_max_workers", return_value=2),
            mock.patch.object(bd, "safe_print"),
        ):
            reachable = bd._check_ssh_batch(["1.1.1.1", "2.2.2.2", "3.3.3.3"], "u")
        self.assertEqual(reachable, {"1.1.1.1": True, "2.2.2.2": False, "3.3.3.3": False})


class RestoreFromBackupTest(unittest.TestCase):
    def _restore(self, remote_result):
        with mock.patch.object(bd, "run_remote_command", return_value=remote_result) as remote:
            status = bd._restore_from_backup("1.1.1.1", "/app/a.jar_bak", "/app/a.jar", "u")
        cmd = remote.call_args.args[1]
        self.assertIn("[ ! -f /app/a.jar_bak ]", cmd)
        self.assertIn("cp -f /app/a.jar_bak /app/a.jar", cmd)
        return status

    def test_ssh_failure_is_worst_case(self):
        self.assertEqual(self._restore((False, "denied")), "RESTORE_FAILED")

    def test_no_backup(self):
        self.assertEqual(self._restore((True, "NO_BACKUP\n")), "NO_BACKUP")

    def test_restored(self):
        self.assertEqual(self._restore((True, "OK\n")), "OK")

    def test_unexpected_output(self):
        self.assertEqual(self._restore((True, "what?")), "RESTORE_FAILED")


class RestoreAfterFailedUploadTest(unittest.TestCase):
    def test_messages_and_paths(self):
        cases = {
            "OK": "已回滚到备份版本",
            "NO_BACKUP": "备份文件不存在",
            "RESTORE_FAILED": "备份存在但回滚失败",
        }
        for restored, needle in cases.items():
            with (
                self.subTest(restored=restored),
                mock.patch.object(bd, "_restore_from_backup", return_value=restored) as restore,
            ):
                note = bd._restore_after_failed_upload("1.1.1.1", "/app/", "a.jar", "20260101", "u")
            self.assertIn(needle, note)
            restore.assert_called_once_with("1.1.1.1", "/app/a.jar_20260101", "/app/a.jar", "u")


class DeploySingleToHostTest(unittest.TestCase):
    def _call(self):
        return bd._deploy_single_to_host("1.1.1.1", "/app", "a.jar", "/tmp/a.jar", "u", "ts")

    def test_backup_error(self):
        with mock.patch.object(bd, "process_backup_and_md5_check", return_value="ERROR"):
            self.assertEqual(self._call(), ("FAIL", "a.jar", "处理失败"))

    def test_skip(self):
        with mock.patch.object(bd, "process_backup_and_md5_check", return_value="SKIP"):
            self.assertEqual(self._call(), ("SKIP", "a.jar", None))

    def test_upload_success(self):
        with (
            mock.patch.object(bd, "process_backup_and_md5_check", return_value="BACKUP_DONE"),
            mock.patch.object(bd, "deploy_jar_to_remote", return_value=(True, "")),
        ):
            self.assertEqual(self._call(), ("OK", "a.jar", None))

    def test_upload_failure_after_backup_rolls_back(self):
        with (
            mock.patch.object(bd, "process_backup_and_md5_check", return_value="BACKUP_DONE"),
            mock.patch.object(bd, "deploy_jar_to_remote", return_value=(False, "scp failed")),
            mock.patch.object(
                bd, "_restore_after_failed_upload", return_value="；已回滚"
            ) as restore,
        ):
            status, jar, msg = self._call()
        self.assertEqual((status, jar), ("FAIL", "a.jar"))
        self.assertIn("scp failed", msg)
        self.assertIn("已回滚", msg)
        restore.assert_called_once_with("1.1.1.1", "/app", "a.jar", "ts", "u")

    def test_upload_failure_without_backup_has_no_rollback_note(self):
        with (
            mock.patch.object(bd, "process_backup_and_md5_check", return_value="FRESH"),
            mock.patch.object(bd, "deploy_jar_to_remote", return_value=(False, "")),
            mock.patch.object(bd, "_restore_after_failed_upload") as restore,
        ):
            self.assertEqual(self._call(), ("FAIL", "a.jar", ""))
        restore.assert_not_called()

    def test_exception_before_backup_has_no_rollback(self):
        with (
            mock.patch.object(bd, "process_backup_and_md5_check", side_effect=RuntimeError("boom")),
            mock.patch.object(bd, "_restore_after_failed_upload") as restore,
        ):
            self.assertEqual(self._call(), ("FAIL", "a.jar", "boom"))
        restore.assert_not_called()

    def test_exception_after_backup_rolls_back(self):
        with (
            mock.patch.object(bd, "process_backup_and_md5_check", return_value="BACKUP_DONE"),
            mock.patch.object(bd, "deploy_jar_to_remote", side_effect=RuntimeError("kaboom")),
            mock.patch.object(
                bd, "_restore_after_failed_upload", return_value="；回滚提示"
            ) as restore,
        ):
            status, _, msg = self._call()
        self.assertEqual(status, "FAIL")
        self.assertIn("kaboom", msg)
        self.assertIn("回滚提示", msg)
        restore.assert_called_once()


class CountResultTest(unittest.TestCase):
    def test_ok(self):
        with mock.patch.object(bd, "safe_print") as printer:
            counters = bd._count_result("OK", None, "a.jar", "1.1.1.1", 1, 2, 3)
        self.assertEqual(counters, (2, 2, 3))
        self.assertIn("上传成功", printer.call_args.args[0])

    def test_skip(self):
        with mock.patch.object(bd, "safe_print") as printer:
            counters = bd._count_result("SKIP", None, "a.jar", "1.1.1.1", 1, 2, 3)
        self.assertEqual(counters, (1, 3, 3))
        self.assertIn("跳过", printer.call_args.args[0])

    def test_fail_with_message(self):
        with mock.patch.object(bd, "safe_print") as printer:
            counters = bd._count_result("FAIL", "boom", "a.jar", "1.1.1.1", 1, 2, 3)
        self.assertEqual(counters, (1, 2, 4))
        self.assertIn("boom", printer.call_args.args[0])

    def test_fail_default_message(self):
        with mock.patch.object(bd, "safe_print") as printer:
            bd._count_result("FAIL", "", "a.jar", "1.1.1.1", 0, 0, 0)
        self.assertIn("部署失败", printer.call_args.args[0])


class DeploySingleJarDistributionTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="xhm_dist_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmpdir, ignore_errors=True))

    def _touch_jar(self, name="a.jar"):
        path = os.path.join(self.tmpdir, name)
        open(path, "w").close()
        return path

    def _call(self, host_ips, reachable, dry_run=False):
        return bd._deploy_single_jar_distribution(
            "a.jar",
            host_ips,
            self.tmpdir,
            "/app",
            reachable,
            dry_run,
            "u",
            "ts",
        )

    def test_missing_local_jar_counts_every_host(self):
        with mock.patch.object(bd, "safe_print") as printer:
            result = self._call(["1.1.1.1", "2.2.2.2"], {"1.1.1.1": True})
        self.assertEqual(result, (0, 0, 2))
        self.assertIn("本地文件不存在", printer.call_args.args[0])

    def test_all_hosts_unreachable(self):
        self._touch_jar()
        with mock.patch.object(bd, "safe_print"):
            result = self._call(["1.1.1.1", "2.2.2.2"], {"1.1.1.1": False})
        self.assertEqual(result, (0, 0, 2))

    def test_dry_run(self):
        self._touch_jar()
        with (
            mock.patch.object(bd, "safe_print") as printer,
            mock.patch.object(bd, "_deploy_single_to_host") as deploy,
        ):
            result = self._call(["1.1.1.1", "2.2.2.2"], {"1.1.1.1": True}, dry_run=True)
        self.assertEqual(result, (1, 0, 1))
        deploy.assert_not_called()
        joined = "\n".join(call.args[0] for call in printer.call_args_list)
        self.assertIn("[DRY-RUN]", joined)
        self.assertIn("主机不可达", joined)

    def test_mixed_statuses(self):
        self._touch_jar()
        statuses = {
            "1.1.1.1": ("OK", "a.jar", None),
            "2.2.2.2": ("SKIP", "a.jar", None),
            "3.3.3.3": ("FAIL", "a.jar", "boom"),
        }
        with (
            mock.patch.object(
                bd, "_deploy_single_to_host", side_effect=lambda ip, *a: statuses[ip]
            ),
            mock.patch.object(bd, "safe_print"),
        ):
            result = self._call(list(statuses), dict.fromkeys(statuses, True))
        self.assertEqual(result, (1, 1, 1))

    def test_future_exception_counted_as_failure(self):
        self._touch_jar()
        with (
            mock.patch.object(
                bd, "_deploy_single_to_host", side_effect=RuntimeError("thread boom")
            ),
            mock.patch.object(bd, "safe_print"),
        ):
            result = self._call(["1.1.1.1"], {"1.1.1.1": True})
        self.assertEqual(result, (0, 0, 1))


class DeployByJarTest(unittest.TestCase):
    JAR_HOSTS = {"a.jar": ["1.1.1.1"], "b.jar": ["2.2.2.2"]}

    def test_dry_run_uses_configured_deploy_base(self):
        raw = {"group_vars": {"jar": {"deploy_base": "/opt/deploy"}}}
        with mock.patch.object(
            bd, "_deploy_single_jar_distribution", side_effect=[(1, 0, 0), (2, 1, 0)]
        ) as deploy:
            result = bd.deploy_by_jar(self.JAR_HOSTS, "/tmp/update", raw, "u", "ts", dry_run=True)
        self.assertEqual(result, (3, 1, 0))
        for call in deploy.call_args_list:
            self.assertEqual(call.args[3], "/opt/deploy")
            self.assertTrue(all(call.args[4].values()))

    def test_default_deploy_base_and_ssh_precheck(self):
        raw = {"group_vars": {}}
        with (
            mock.patch.object(
                bd, "_get_default_deploy_base", return_value="/default/base"
            ) as default_base,
            mock.patch.object(
                bd, "_check_ssh_batch", return_value={"1.1.1.1": True, "2.2.2.2": False}
            ) as check,
            mock.patch.object(
                bd, "_deploy_single_jar_distribution", return_value=(0, 0, 0)
            ) as deploy,
        ):
            result = bd.deploy_by_jar(self.JAR_HOSTS, "/tmp/update", raw, "u", "ts")
        self.assertEqual(result, (0, 0, 0))
        default_base.assert_called_once_with()
        check.assert_called_once_with(["1.1.1.1", "2.2.2.2"], "u")
        self.assertEqual(deploy.call_args_list[0].args[3], "/default/base")


if __name__ == "__main__":
    unittest.main(verbosity=2)
