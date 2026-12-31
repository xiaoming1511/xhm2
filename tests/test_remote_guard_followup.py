# -*- coding: utf-8 -*-
"""远程清理/归档 guard 后续遗留项回归测试。

覆盖 PR #1 评审剩余的六项：

1. archive ``remove_source=true`` 非交互必须显式 ``--yes``（不再自动 confirm）；
2. ``all`` / ``*`` / 通配符目标必须显式 ``--yes``（交互环境同样要求），
   并在清单可解析时校验目标主机数上限；
3. guard 拒绝、参数错误也写审计（动作/目标/原因/退出码，敏感参数脱敏）；
4. clean/archive 删除目标命中 ``.ssh`` / ``.bashrc`` / ``.profile`` /
   ``.netrc`` 等用户级敏感路径时拒绝（与 remote_config.yml 黑名单对齐）；
5. clean 目录+模式（``clean_dir=... clean_pattern=...``）可从 CLI 使用，
   ``clean_path`` 与 ``clean_dir`` 混用时显式拒绝；
6. ``--yes`` / ``-y`` 只对带 guard 的子命令、只在选项区剥离，
   ``remote cmd host echo --yes`` 不再少一个参数。
"""

import io
import os
import sys
import unittest
from contextlib import ExitStack, redirect_stderr
from unittest import mock

import yaml

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import xhm.remote_cmd as remote_cmd
from common import remote_ops
from common.remote_ops import (
    DENY_EXACT_PATHS,
    DENY_SYSTEM_PREFIXES,
    DENY_SYSTEM_SUBPATHS,
    REJECT_REASON_KEY,
    _denied_transfer_path,
    _is_sensitive_path,
    _target_host_count,
    apply_archive_guard,
    apply_clean_guard,
    apply_transfer_guard,
    get_remote_op,
    is_broadcast_target,
)

_PLAYBOOK_DIR = os.path.join(_ROOT, "ansible", "playbook")


def _call_guard(guard, extra, argv, *, isatty=False, input_value=None, count=(1, ""), stderr=None):
    """在受控环境里调用 guard；默认把清单主机数固定为 1 台。"""
    captured = stderr if stderr is not None else io.StringIO()
    with ExitStack() as stack:
        stack.enter_context(mock.patch("sys.stdin.isatty", return_value=isatty))
        stack.enter_context(redirect_stderr(captured))
        stack.enter_context(mock.patch.object(remote_ops, "_target_host_count", return_value=count))
        if input_value is not None:
            stack.enter_context(mock.patch("builtins.input", return_value=input_value))
        rc = guard(extra, argv)
    return rc, captured.getvalue()


def _clean_extra(**overrides):
    extra = {"target": "jar_a", "clean_path": "/tmp/*.tmp"}
    extra.update(overrides)
    return extra


def _archive_extra(**overrides):
    extra = {
        "target": "jara1",
        "src": "/tmp/old_data",
        "dest": "/tmp/old_data.tar.gz",
        "remove_source": "true",
    }
    extra.update(overrides)
    return extra


class ArchiveGuardTest(unittest.TestCase):
    """遗留项 1：archive remove_source 的确认策略与 clean 对齐。"""

    def test_non_interactive_without_yes_refuses(self):
        extra = _archive_extra()
        rc, stderr = _call_guard(apply_archive_guard, extra, ["archive", "jara1"])
        self.assertEqual(rc, 2)
        self.assertNotIn("confirm", extra)
        self.assertIn("--yes", stderr)
        self.assertIn(REJECT_REASON_KEY, extra)

    def test_non_interactive_with_yes_confirms(self):
        extra = _archive_extra()
        rc, _stderr = _call_guard(
            apply_archive_guard, extra, ["archive", "jara1", "--yes"], isatty=False
        )
        self.assertIsNone(rc)
        self.assertEqual(extra["confirm"], "true")
        self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_interactive_yes_keeps_playbook_pause(self):
        """交互环境的前置确认不写 confirm=true，保留 playbook 逐台 pause。"""
        extra = _archive_extra()
        rc, _stderr = _call_guard(
            apply_archive_guard, extra, ["archive", "jara1"], isatty=True, input_value="YES"
        )
        self.assertIsNone(rc)
        self.assertEqual(extra["confirm"], "false")

    def test_interactive_cancel_rejected(self):
        extra = _archive_extra()
        rc, stderr = _call_guard(
            apply_archive_guard, extra, ["archive", "jara1"], isatty=True, input_value="no"
        )
        self.assertEqual(rc, 2)
        self.assertNotIn("confirm", extra)
        self.assertIn("取消", stderr)

    def test_remove_source_false_is_not_destructive(self):
        extra = _archive_extra(remove_source="false")
        rc, _stderr = _call_guard(apply_archive_guard, extra, ["archive", "jara1"], isatty=False)
        self.assertIsNone(rc)
        self.assertNotIn("confirm", extra)

    def test_remove_source_t_variant_requires_yes(self):
        """Ansible bool 的 t 简写不能被当成「不用删」。"""
        extra = _archive_extra(remove_source="t")
        rc, stderr = _call_guard(apply_archive_guard, extra, ["archive", "jara1"], isatty=False)
        self.assertEqual(rc, 2)
        self.assertIn("--yes", stderr)

    def test_home_exact_source_rejected(self):
        extra = _archive_extra(src="/home")
        rc, stderr = _call_guard(apply_archive_guard, extra, ["archive", "jara1", "--yes"])
        self.assertEqual(rc, 2)
        self.assertIn("系统/顶层", stderr)

    def test_relative_source_rejected(self):
        extra = _archive_extra(src="relative/path")
        rc, stderr = _call_guard(apply_archive_guard, extra, ["archive", "jara1", "--yes"])
        self.assertEqual(rc, 2)
        self.assertIn("绝对路径", stderr)

    def test_log_source_rejected(self):
        extra = _archive_extra(src="/data/logs")
        rc, stderr = _call_guard(apply_archive_guard, extra, ["archive", "jara1", "--yes"])
        self.assertEqual(rc, 2)
        self.assertIn("log", stderr)

    def test_sensitive_source_rejected(self):
        for src in (
            "/home/app/.ssh/authorized_keys",
            "/home/app/.bashrc",
            "/home/app/.profile",
            "/home/app/.netrc",
            "/home/app/.my.cnf",
        ):
            with self.subTest(src=src):
                extra = _archive_extra(src=src)
                rc, stderr = _call_guard(apply_archive_guard, extra, ["archive", "jara1", "--yes"])
                self.assertEqual(rc, 2)
                self.assertIn("敏感路径", stderr)

    def test_broadcast_target_requires_yes_without_remove_source(self):
        extra = _archive_extra(target="all", remove_source="false")
        rc, stderr = _call_guard(apply_archive_guard, extra, ["archive", "all"], isatty=True)
        self.assertEqual(rc, 2)
        self.assertIn("--yes", stderr)

    def test_broadcast_target_with_yes_allowed(self):
        extra = _archive_extra(target="all", remove_source="false")
        rc, _stderr = _call_guard(
            apply_archive_guard, extra, ["archive", "all", "--yes"], count=(2, "")
        )
        self.assertIsNone(rc)


class BroadcastTargetTest(unittest.TestCase):
    """遗留项 2：all/* 与通配符目标必须显式 --yes。"""

    def test_detection(self):
        for target in (
            "all",
            "ALL",
            "*",
            "all:!monitor",
            "!monitor",
            "!monitor:!log",
            "&monitor",
            "jar*",
            "jar?",
            "jara1,all",
        ):
            with self.subTest(target=target):
                self.assertTrue(is_broadcast_target(target))
        for target in ("", None, "jar_a", "jara1", "10.108.232.134", "jara1,!monitor"):
            with self.subTest(target=target):
                self.assertFalse(is_broadcast_target(target))

    def test_clean_all_interactive_still_requires_yes(self):
        extra = _clean_extra(target="all")
        rc, stderr = _call_guard(
            apply_clean_guard, extra, ["clean", "all", "/tmp/*.tmp"], isatty=True
        )
        self.assertEqual(rc, 2)
        self.assertIn("--yes", stderr)

    def test_clean_star_interactive_requires_yes(self):
        extra = _clean_extra(target="*")
        rc, stderr = _call_guard(
            apply_clean_guard, extra, ["clean", "*", "/tmp/*.tmp"], isatty=True
        )
        self.assertEqual(rc, 2)
        self.assertIn("--yes", stderr)

    def test_clean_wildcard_requires_yes(self):
        extra = _clean_extra(target="jar*")
        rc, stderr = _call_guard(
            apply_clean_guard, extra, ["clean", "jar*", "/tmp/*.tmp"], isatty=True
        )
        self.assertEqual(rc, 2)
        self.assertIn("--yes", stderr)

    def test_clean_all_with_yes_allowed(self):
        extra = _clean_extra(target="all")
        rc, _stderr = _call_guard(
            apply_clean_guard,
            extra,
            ["clean", "all", "/tmp/*.tmp", "--yes"],
            isatty=False,
            count=(2, ""),
        )
        self.assertIsNone(rc)
        self.assertEqual(extra["confirm"], "true")

    def test_normal_group_interactive_keeps_pause(self):
        extra = _clean_extra(target="jar_a")
        rc, _stderr = _call_guard(
            apply_clean_guard, extra, ["clean", "jar_a", "/tmp/*.tmp"], isatty=True
        )
        self.assertIsNone(rc)
        self.assertEqual(extra["confirm"], "false")


class SensitivePathTest(unittest.TestCase):
    """遗留项 4：/home 下的用户级敏感路径禁止删除。"""

    def test_clean_sensitive_paths_rejected(self):
        for path in (
            "/home/app/.ssh/authorized_keys",
            "/home/app/.ssh",
            "/home/app/.bashrc",
            "/home/app/.bash_profile",
            "/home/app/.profile",
            "/home/app/.netrc",
            "/home/app/.my.cnf",
        ):
            with self.subTest(path=path):
                extra = _clean_extra(clean_path=path)
                rc, stderr = _call_guard(apply_clean_guard, extra, ["clean", "jar_a", "--yes"])
                self.assertEqual(rc, 2)
                self.assertIn("敏感路径", stderr)

    def test_clean_sensitive_dir_rejected(self):
        extra = _clean_extra(clean_path=None, clean_dir="/home/app/.ssh", clean_pattern="*.tmp")
        rc, stderr = _call_guard(apply_clean_guard, extra, ["clean", "jar_a", "--yes"])
        self.assertEqual(rc, 2)
        self.assertIn("敏感路径", stderr)

    def test_clean_normal_home_subdir_allowed(self):
        extra = _clean_extra(clean_path="/home/app/cache/*.tmp")
        rc, _stderr = _call_guard(apply_clean_guard, extra, ["clean", "jar_a", "--yes"])
        self.assertIsNone(rc)

    def test_sensitive_detection_avoids_substring_false_positive(self):
        self.assertTrue(_is_sensitive_path("/home/app/.ssh/id_rsa"))
        self.assertTrue(_is_sensitive_path("/home/app/.ssh/"))
        self.assertFalse(_is_sensitive_path("/home/app/.sshrc"))
        self.assertFalse(_is_sensitive_path("/home/app/my.ssh"))
        self.assertFalse(_is_sensitive_path("/home/app/.profile.bak"))


class CleanCliSemanticsTest(unittest.TestCase):
    """遗留项 5：clean_path / clean_dir 二选一与目录+模式。"""

    def test_dir_pattern_mode_passes(self):
        extra = _clean_extra(clean_path=None, clean_dir="/tmp/cache/", clean_pattern="*.tmp")
        rc, _stderr = _call_guard(
            apply_clean_guard,
            extra,
            ["clean", "jar_a", "clean_dir=/tmp/cache/", "clean_pattern=*.tmp", "--yes"],
        )
        self.assertIsNone(rc)
        self.assertEqual(extra["confirm"], "true")

    def test_dir_mode_interactive_keeps_pause(self):
        extra = _clean_extra(clean_path=None, clean_dir="/tmp/cache/", clean_pattern="*.tmp")
        rc, _stderr = _call_guard(
            apply_clean_guard, extra, ["clean", "jar_a", "clean_dir=/tmp/cache/"], isatty=True
        )
        self.assertIsNone(rc)
        self.assertEqual(extra["confirm"], "false")

    def test_mixed_path_and_dir_rejected(self):
        extra = _clean_extra(clean_dir="/tmp/cache", clean_pattern="*.tmp")
        rc, stderr = _call_guard(apply_clean_guard, extra, ["clean", "jar_a", "/tmp/x", "--yes"])
        self.assertEqual(rc, 2)
        self.assertIn("二选一", stderr)

    def test_missing_both_rejected(self):
        extra = {"target": "jar_a"}
        rc, stderr = _call_guard(apply_clean_guard, extra, ["clean", "jar_a", "--yes"])
        self.assertEqual(rc, 2)
        self.assertIn("clean_path", stderr)

    def test_pattern_without_dir_rejected(self):
        extra = _clean_extra(clean_pattern="*.tmp")
        rc, stderr = _call_guard(apply_clean_guard, extra, ["clean", "jar_a", "--yes"])
        self.assertEqual(rc, 2)
        self.assertIn("clean_dir", stderr)

    def test_age_without_dir_rejected(self):
        extra = _clean_extra(clean_age_days="7")
        rc, stderr = _call_guard(apply_clean_guard, extra, ["clean", "jar_a", "--yes"])
        self.assertEqual(rc, 2)
        self.assertIn("clean_age_days", stderr)

    def test_system_and_dangerous_subpaths_rejected_early(self):
        """CLI 层复用系统目录/危险子路径判定，playbook 之前就拒。"""
        for path in ("/etc/passwd", "/var/spool/cron/root", "/var/spool/at/jobs/x"):
            with self.subTest(clean_path=path):
                extra = _clean_extra(clean_path=path)
                rc, stderr = _call_guard(
                    apply_clean_guard, extra, ["clean", "jar_a", path, "--yes"]
                )
                self.assertEqual(rc, 2)
                self.assertIn("禁止删除系统目录", stderr)
                self.assertIn(REJECT_REASON_KEY, extra)

    def test_normal_clean_paths_allowed(self):
        for path in ("/tmp/*.tmp", "/var/tmp/x"):
            with self.subTest(clean_path=path):
                extra = _clean_extra(clean_path=path)
                rc, _stderr = _call_guard(
                    apply_clean_guard, extra, ["clean", "jar_a", path, "--yes"]
                )
                self.assertIsNone(rc)
                self.assertNotIn(REJECT_REASON_KEY, extra)


class CleanCliRunTest(unittest.TestCase):
    """遗留项 5/6：从 run() 走完整 payload 解析。"""

    def _run(self, argv, *, isatty=False):
        stderr = io.StringIO()
        with ExitStack() as stack:
            run_mock = stack.enter_context(
                mock.patch.object(remote_cmd, "_run_playbook", return_value=0)
            )
            audit_mock = stack.enter_context(mock.patch("common.audit.log_audit"))
            stack.enter_context(mock.patch("sys.stdin.isatty", return_value=isatty))
            stack.enter_context(
                mock.patch.object(remote_ops, "_target_host_count", return_value=(1, ""))
            )
            stack.enter_context(redirect_stderr(stderr))
            rc = remote_cmd.run(list(argv))
        return rc, run_mock, audit_mock, stderr.getvalue()

    def test_dir_pattern_from_cli(self):
        rc, run_mock, audit_mock, _stderr = self._run(
            ["clean", "jar_a", "clean_dir=/tmp/cache", "clean_pattern=*.tmp", "--yes"]
        )
        self.assertEqual(rc, 0)
        extra_vars = run_mock.call_args[0][1]
        self.assertEqual(extra_vars["clean_dir"], "/tmp/cache")
        self.assertEqual(extra_vars["clean_pattern"], "*.tmp")
        self.assertEqual(extra_vars["confirm"], "true")
        self.assertNotIn("clean_path", extra_vars)
        self.assertTrue(audit_mock.call_args.kwargs["ok"])

    def test_mixed_path_and_dir_from_cli_rejected(self):
        rc, run_mock, audit_mock, stderr = self._run(
            ["clean", "jar_a", "/tmp/x", "clean_dir=/tmp/y", "--yes"]
        )
        self.assertEqual(rc, 2)
        run_mock.assert_not_called()
        self.assertIn("二选一", stderr)
        kwargs = audit_mock.call_args.kwargs
        self.assertEqual(kwargs["action"], "remote.clean")
        self.assertFalse(kwargs["ok"])

    def test_extra_positional_from_cli_rejected(self):
        rc, run_mock, audit_mock, stderr = self._run(
            ["clean", "jar_a", "/tmp/a", "/tmp/b", "--yes"]
        )
        self.assertEqual(rc, 2)
        run_mock.assert_not_called()
        self.assertIn("位置参数过多", stderr)
        self.assertIn("参数校验失败", audit_mock.call_args.kwargs["detail"])

    def test_empty_clean_dir_rejected(self):
        rc, run_mock, _audit_mock, stderr = self._run(["clean", "jar_a", "clean_dir=", "--yes"])
        self.assertEqual(rc, 2)
        run_mock.assert_not_called()
        self.assertIn("必须提供", stderr)

    def test_min_args_still_audited(self):
        rc, run_mock, audit_mock, _stderr = self._run(["clean"])
        self.assertEqual(rc, 2)
        run_mock.assert_not_called()
        self.assertEqual(audit_mock.call_args.kwargs["action"], "remote.clean")
        self.assertFalse(audit_mock.call_args.kwargs["ok"])

    def test_trailing_yes_not_treated_as_path(self):
        rc, run_mock, _audit_mock, _stderr = self._run(["clean", "jar_a", "/tmp/x", "--yes"])
        self.assertEqual(rc, 0)
        extra_vars = run_mock.call_args[0][1]
        self.assertEqual(extra_vars["clean_path"], "/tmp/x")
        self.assertEqual(extra_vars["confirm"], "true")

    def test_leading_yes_stripped(self):
        rc, run_mock, _audit_mock, _stderr = self._run(["clean", "--yes", "jar_a", "/tmp/x"])
        self.assertEqual(rc, 0)
        extra_vars = run_mock.call_args[0][1]
        self.assertEqual(extra_vars["clean_path"], "/tmp/x")
        self.assertEqual(extra_vars["confirm"], "true")

    def test_interactive_without_yes_keeps_pause(self):
        rc, run_mock, _audit_mock, _stderr = self._run(["clean", "jar_a", "/tmp/x"], isatty=True)
        self.assertEqual(rc, 0)
        self.assertEqual(run_mock.call_args[0][1]["confirm"], "false")


class YesFlagPassThroughTest(unittest.TestCase):
    """遗留项 6：不带 guard 的子命令不得剥离 --yes/-y。"""

    def _run(self, argv):
        with ExitStack() as stack:
            run_mock = stack.enter_context(
                mock.patch.object(remote_cmd, "_run_playbook", return_value=0)
            )
            stack.enter_context(mock.patch("common.audit.log_audit"))
            stack.enter_context(mock.patch("sys.stdin.isatty", return_value=False))
            stack.enter_context(redirect_stderr(io.StringIO()))
            rc = remote_cmd.run(list(argv))
        return rc, run_mock

    def test_cmd_keeps_trailing_yes(self):
        rc, run_mock = self._run(["cmd", "jar_a", "echo", "--yes"])
        self.assertEqual(rc, 0)
        self.assertEqual(run_mock.call_args[0][1]["cmd"], "echo --yes")

    def test_cmd_keeps_short_y(self):
        rc, run_mock = self._run(["cmd", "jar_a", "echo", "-y"])
        self.assertEqual(rc, 0)
        self.assertEqual(run_mock.call_args[0][1]["cmd"], "echo -y")

    def test_cmd_keeps_yes_in_middle(self):
        rc, run_mock = self._run(["cmd", "jar_a", "echo", "--yes", "payload"])
        self.assertEqual(rc, 0)
        self.assertEqual(run_mock.call_args[0][1]["cmd"], "echo --yes payload")


class AuditTest(unittest.TestCase):
    """遗留项 3：guard 拒绝/参数错误写审计，且不记录敏感参数。"""

    def _run(self, argv, *, isatty=False):
        stderr = io.StringIO()
        with ExitStack() as stack:
            run_mock = stack.enter_context(
                mock.patch.object(remote_cmd, "_run_playbook", return_value=0)
            )
            audit_mock = stack.enter_context(mock.patch("common.audit.log_audit"))
            stack.enter_context(mock.patch("sys.stdin.isatty", return_value=isatty))
            stack.enter_context(
                mock.patch.object(remote_ops, "_target_host_count", return_value=(1, ""))
            )
            stack.enter_context(redirect_stderr(stderr))
            rc = remote_cmd.run(list(argv))
        return rc, run_mock, audit_mock, stderr.getvalue()

    def test_guard_rejection_is_audited(self):
        rc, run_mock, audit_mock, _stderr = self._run(
            ["clean", "jar_a", "/home/app/.ssh/authorized_keys", "--yes"]
        )
        self.assertEqual(rc, 2)
        run_mock.assert_not_called()
        kwargs = audit_mock.call_args.kwargs
        self.assertEqual(kwargs["action"], "remote.clean")
        self.assertEqual(kwargs["target"], "jar_a")
        self.assertFalse(kwargs["ok"])
        self.assertIn("guard 拒绝", kwargs["detail"])
        self.assertIn("rc=2", kwargs["detail"])
        self.assertIn("敏感路径", kwargs["detail"])

    def test_archive_cancel_is_audited(self):
        stderr = io.StringIO()
        with ExitStack() as stack:
            run_mock = stack.enter_context(
                mock.patch.object(remote_cmd, "_run_playbook", return_value=0)
            )
            audit_mock = stack.enter_context(mock.patch("common.audit.log_audit"))
            stack.enter_context(mock.patch("sys.stdin.isatty", return_value=True))
            stack.enter_context(mock.patch("builtins.input", return_value="no"))
            stack.enter_context(
                mock.patch.object(remote_ops, "_target_host_count", return_value=(1, ""))
            )
            stack.enter_context(redirect_stderr(stderr))
            rc = remote_cmd.run(
                ["archive", "jara1", "/tmp/old", "/tmp/old.tar.gz", "remove_source=true"]
            )
        self.assertEqual(rc, 2)
        run_mock.assert_not_called()
        kwargs = audit_mock.call_args.kwargs
        self.assertEqual(kwargs["action"], "remote.archive")
        self.assertFalse(kwargs["ok"])
        self.assertIn("取消", kwargs["detail"])
        self.assertIn("rc=2", kwargs["detail"])

    def test_empty_target_is_audited(self):
        rc, run_mock, audit_mock, stderr = self._run(["cmd", "", "echo", "hi"])
        self.assertEqual(rc, 2)
        run_mock.assert_not_called()
        self.assertIn("不能为空", stderr)
        kwargs = audit_mock.call_args.kwargs
        self.assertEqual(kwargs["action"], "remote.cmd")
        self.assertFalse(kwargs["ok"])
        self.assertIn("非法 target", kwargs["detail"])
        self.assertIn("rc=2", kwargs["detail"])

    def test_guard_rejection_redacts_sensitive_vars(self):
        # clean 只接受白名单 k=v（F1）；敏感键脱敏由 _audit_remote 的
        # redact_config 覆盖，这里直接驱动审计入口验证打码。
        with mock.patch("common.audit.log_audit") as audit_mock:
            remote_cmd._audit_remote(
                "clean",
                {"target": "all", "clean_path": "/tmp/x", "token": "SECRET-VALUE"},
                2,
                detail="guard 拒绝 (rc=2)",
            )
        kwargs = audit_mock.call_args.kwargs
        self.assertNotIn("SECRET-VALUE", kwargs["command"])
        self.assertIn("***", kwargs["command"])

    def test_execution_audit_redacts_sensitive_vars(self):
        with mock.patch("common.audit.log_audit") as audit_mock:
            remote_cmd._audit_remote(
                "clean",
                {
                    "target": "jar_a",
                    "clean_path": "/tmp/x",
                    "confirm": "true",
                    "token": "SECRET-VALUE",
                },
                0,
            )
        kwargs = audit_mock.call_args.kwargs
        self.assertTrue(kwargs["ok"])
        self.assertNotIn("SECRET-VALUE", kwargs["command"])
        self.assertIn("***", kwargs["command"])

    def test_audit_failure_does_not_block(self):
        stderr = io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(remote_cmd, "_run_playbook", return_value=0))
            stack.enter_context(
                mock.patch("common.audit.log_audit", side_effect=RuntimeError("disk full"))
            )
            stack.enter_context(mock.patch("sys.stdin.isatty", return_value=False))
            stack.enter_context(
                mock.patch.object(remote_ops, "_target_host_count", return_value=(1, ""))
            )
            stack.enter_context(redirect_stderr(stderr))
            rc = remote_cmd.run(["clean", "jar_a", "/tmp/x", "--yes"])
        self.assertEqual(rc, 0)
        self.assertIn("审计写入失败", stderr.getvalue())


class TargetCountTest(unittest.TestCase):
    """遗留项 2：清单可解析时校验目标数量上限；解析不出则 fail-closed 拒绝。"""

    _FAKE_INVENTORY = {
        "hosts": ["h1", "h2", "h3"],
        "hosts_by_group": {
            "g1": [{"name": "h1"}, {"name": "h2"}],
            "g2": [{"name": "h3"}],
        },
        "hosts_addr_map": {"h1": "10.0.0.1", "h2": "10.0.0.2", "h3": "10.0.0.3"},
    }

    def test_counts_from_inventory(self):
        with mock.patch(
            "common.inventory_utils.get_raw_inventory", return_value=self._FAKE_INVENTORY
        ):
            self.assertEqual(_target_host_count("g1"), (2, ""))
            self.assertEqual(_target_host_count("all"), (3, ""))
            self.assertEqual(_target_host_count("*"), (3, ""))
            self.assertEqual(_target_host_count("g*"), (3, ""))
            self.assertEqual(_target_host_count("10.0.0.2"), (1, ""))

    def test_single_host_group_and_comma_lists(self):
        """单主机、单组、逗号/冒号列表都按并集计数，重复主机只算一次。"""
        with mock.patch(
            "common.inventory_utils.get_raw_inventory", return_value=self._FAKE_INVENTORY
        ):
            # 单主机（名字 / IP 两种写法）
            self.assertEqual(_target_host_count("h1"), (1, ""))
            self.assertEqual(_target_host_count("10.0.0.3"), (1, ""))
            # 单组
            self.assertEqual(_target_host_count("g2"), (1, ""))
            # 逗号列表：h1 + g2(h3) = 2，重复的 h1 不重复计数
            self.assertEqual(_target_host_count("h1,g2"), (2, ""))
            self.assertEqual(_target_host_count("h1,h1"), (1, ""))
            # 冒号仍是并集分隔符；`&` 是交集前缀、`!` 是排除前缀，但按
            # Ansible split_host_pattern 只在**段首**生效。`g1&h3` / `h1!h2`
            # 整段是一个字面主机名，解析不到 fail-closed 拒绝（见
            # test_remote_guard_bypass 的复核表与差分测试）。
            self.assertEqual(_target_host_count("g1:g2"), (3, ""))
            count, warning = _target_host_count("g1&h3")
            self.assertIsNone(count)
            self.assertIn("无法在清单中解析", warning)
            self.assertIn("g1&h3", warning)
            count, warning = _target_host_count("h1!h2")
            self.assertIsNone(count)
            self.assertIn("无法在清单中解析", warning)
            self.assertIn("h1!h2", warning)

    def test_all_and_wildcard_variants(self):
        """all / * / 组通配 / 主机通配都展开为并集。"""
        with mock.patch(
            "common.inventory_utils.get_raw_inventory", return_value=self._FAKE_INVENTORY
        ):
            self.assertEqual(_target_host_count("ALL"), (3, ""))
            self.assertEqual(_target_host_count("*"), (3, ""))
            self.assertEqual(_target_host_count("h*"), (3, ""))
            self.assertEqual(_target_host_count("g?"), (3, ""))

    def test_empty_target_returns_zero_without_touching_inventory(self):
        """空目标直接返回 0，不读取清单。"""
        with mock.patch(
            "common.inventory_utils.get_raw_inventory", side_effect=AssertionError("不应读清单")
        ):
            self.assertEqual(_target_host_count(None), (0, ""))
            self.assertEqual(_target_host_count(""), (0, ""))
            self.assertEqual(_target_host_count("   "), (0, ""))

    def test_mixed_unknown_token_reports_all_unknown(self):
        """列表中含未知 token 时整体返回 None，并在提示里列出未知项。"""
        with mock.patch(
            "common.inventory_utils.get_raw_inventory", return_value=self._FAKE_INVENTORY
        ):
            count, warning = _target_host_count("h1,ghost,other")
        self.assertIsNone(count)
        self.assertIn("ghost", warning)
        self.assertIn("other", warning)

    def test_unknown_target_reports_none_for_caller_to_reject(self):
        """函数层仍返回 (None, 原因)，由 guard 层 fail-closed 拒绝。"""
        with mock.patch(
            "common.inventory_utils.get_raw_inventory", return_value=self._FAKE_INVENTORY
        ):
            count, warning = _target_host_count("no-such-host")
        self.assertIsNone(count)
        self.assertIn("无法在清单中解析", warning)

    def test_inventory_failure_reports_instead_of_crashing(self):
        with mock.patch("common.inventory_utils.get_raw_inventory", side_effect=OSError("boom")):
            count, warning = _target_host_count("g1")
        self.assertIsNone(count)
        self.assertIn("清单解析失败", warning)

    def test_limit_rejects_too_many_targets(self):
        extra = _clean_extra()
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "2"}):
            rc, stderr = _call_guard(
                apply_clean_guard, extra, ["clean", "jar_a", "--yes"], count=(3, "")
            )
        self.assertEqual(rc, 2)
        self.assertIn("上限", stderr)

    def test_limit_zero_disables_check(self):
        extra = _clean_extra()
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "0"}):
            rc, _stderr = _call_guard(
                apply_clean_guard, extra, ["clean", "jar_a", "--yes"], count=(999, "")
            )
        self.assertIsNone(rc)

    def test_unresolvable_count_rejected_fail_closed(self):
        """guard 收到 None + 原因必须拒绝，不再「警告后继续」放行。"""
        extra = _clean_extra()
        rc, stderr = _call_guard(
            apply_clean_guard,
            extra,
            ["clean", "jar_a", "--yes"],
            count=(None, "目标无法在清单中解析（typo），无法确认目标主机数，拒绝执行"),
        )
        self.assertEqual(rc, 2)
        self.assertIn("无法在清单中解析", stderr)
        self.assertIn(REJECT_REASON_KEY, extra)
        self.assertNotEqual(extra.get("confirm"), "true")


class PlaybookGuardTest(unittest.TestCase):
    """playbook 侧的第二道闸：YAML 可解析且断言存在。"""

    def _load(self, name):
        path = os.path.join(_PLAYBOOK_DIR, name)
        with open(path, "r", encoding="utf-8") as handle:
            return yaml.safe_load(handle)

    def test_clean_playbook_parses_and_has_guard(self):
        docs = self._load("remote_clean.yml")
        self.assertIsInstance(docs, list)
        text = yaml.safe_dump(docs, allow_unicode=True)
        self.assertIn("_sensitive_path_re", text)
        self.assertIn("二选一", text)

    def test_archive_playbook_parses_and_has_guard(self):
        docs = self._load("remote_archive.yml")
        self.assertIsInstance(docs, list)
        text = yaml.safe_dump(docs, allow_unicode=True)
        self.assertIn("_sensitive_path_re", text)
        # 删源 assert 的系统根子路径与 /var/spool/(cron|at) 前缀匹配不能丢。
        self.assertIn("/var/spool/(cron|at)", text)
        self.assertIn("(/etc|/usr|/bin", text)


class TransferGuardTest(unittest.TestCase):
    """copy/fetch 安全 guard：广播目标必须 --yes、敏感路径拒绝。"""

    def test_copy_and_fetch_registered_with_transfer_guard(self):
        self.assertIs(get_remote_op("copy").guard, apply_transfer_guard)
        self.assertIs(get_remote_op("fetch").guard, apply_transfer_guard)

    def test_copy_src_broadcast_without_yes_rejected(self):
        extra = {
            "src_host": "all",
            "src_path": "/tmp/app.jar",
            "dest_host": "jar_a",
            "dest_path": "/projects/",
        }
        rc, stderr = _call_guard(
            apply_transfer_guard,
            extra,
            ["copy", "all", "/tmp/app.jar", "jar_a", "/projects/"],
        )
        self.assertEqual(rc, 2)
        self.assertIn("--yes", stderr)
        self.assertIn("广播范围", stderr)
        self.assertIn(REJECT_REASON_KEY, extra)

    def test_copy_dest_broadcast_without_yes_rejected(self):
        extra = {
            "src_host": "jara1",
            "src_path": "/tmp/app.jar",
            "dest_host": "jar*",
            "dest_path": "/projects/",
        }
        rc, stderr = _call_guard(
            apply_transfer_guard,
            extra,
            ["copy", "jara1", "/tmp/app.jar", "jar*", "/projects/"],
        )
        self.assertEqual(rc, 2)
        self.assertIn("--yes", stderr)
        self.assertIn(REJECT_REASON_KEY, extra)

    def test_copy_broadcast_with_yes_allowed(self):
        extra = {
            "src_host": "all",
            "src_path": "/tmp/app.jar",
            "dest_host": "jar_a",
            "dest_path": "/projects/",
        }
        rc, _stderr = _call_guard(
            apply_transfer_guard,
            extra,
            ["copy", "all", "/tmp/app.jar", "jar_a", "/projects/", "--yes"],
        )
        self.assertIsNone(rc)
        self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_fetch_broadcast_without_yes_rejected(self):
        extra = {
            "src_host": "all",
            "src_path": "/data/app.log",
            "dest": "local",
            "dest_path": "/tmp/app.log",
        }
        rc, stderr = _call_guard(
            apply_transfer_guard, extra, ["fetch", "all", "/data/app.log", "/tmp/app.log"]
        )
        self.assertEqual(rc, 2)
        self.assertIn("--yes", stderr)
        self.assertIn(REJECT_REASON_KEY, extra)

    def test_fetch_broadcast_with_yes_allowed(self):
        extra = {
            "src_host": "all",
            "src_path": "/data/app.log",
            "dest": "local",
            "dest_path": "/tmp/app.log",
        }
        rc, _stderr = _call_guard(
            apply_transfer_guard,
            extra,
            ["fetch", "all", "/data/app.log", "/tmp/app.log", "--yes"],
        )
        self.assertIsNone(rc)
        self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_copy_local_src_is_not_broadcast(self):
        extra = {
            "src_host": "local",
            "src_path": "/tmp/app.jar",
            "dest_host": "jar_a",
            "dest_path": "/projects/",
        }
        rc, _stderr = _call_guard(
            apply_transfer_guard, extra, ["copy", "local", "/tmp/app.jar", "jar_a", "/projects/"]
        )
        self.assertIsNone(rc)
        self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_copy_normal_single_host_allowed(self):
        extra = {
            "src_host": "jara1",
            "src_path": "/tmp/app.jar",
            "dest_host": "jarb1",
            "dest_path": "/projects/",
        }
        rc, _stderr = _call_guard(
            apply_transfer_guard,
            extra,
            ["copy", "jara1", "/tmp/app.jar", "jarb1", "/projects/"],
        )
        self.assertIsNone(rc)
        self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_sensitive_dest_paths_rejected(self):
        for path in ("/root/.ssh", "/root/.bashrc", "/home/x/.my.cnf", "/home/x/.netrc"):
            with self.subTest(path=path):
                extra = {
                    "src_host": "jara1",
                    "src_path": "/tmp/app.jar",
                    "dest_host": "jarb1",
                    "dest_path": path,
                }
                rc, stderr = _call_guard(
                    apply_transfer_guard, extra, ["copy", "jara1", "/tmp/app.jar", "jarb1", path]
                )
                self.assertEqual(rc, 2)
                self.assertIn("敏感", stderr)
                self.assertIn(REJECT_REASON_KEY, extra)

    def test_sensitive_src_path_rejected(self):
        extra = {
            "src_host": "jara1",
            "src_path": "/home/app/.ssh/id_rsa",
            "dest_host": "jarb1",
            "dest_path": "/projects/",
        }
        rc, stderr = _call_guard(
            apply_transfer_guard,
            extra,
            ["copy", "jara1", "/home/app/.ssh/id_rsa", "jarb1", "/projects/"],
        )
        self.assertEqual(rc, 2)
        self.assertIn("敏感", stderr)

    def test_fetch_sensitive_dest_path_rejected(self):
        extra = {
            "src_host": "jara1",
            "src_path": "/data/app.log",
            "dest": "local",
            "dest_path": "/home/x/.ssh/id_rsa",
        }
        rc, stderr = _call_guard(
            apply_transfer_guard,
            extra,
            ["fetch", "jara1", "/data/app.log", "/home/x/.ssh/id_rsa"],
        )
        self.assertEqual(rc, 2)
        self.assertIn("敏感", stderr)


class TransferCliPayloadTest(unittest.TestCase):
    """copy/fetch 的 ``--yes`` 位置：注册 guard 后前导 --yes 必须被摘掉。

    期望形状按 playbook 的真实约定书写（2026-12 修复）：位置参数里的字面量
    ``local`` 会同时翻译成 ``src``/``dest`` 标记与 ``localhost`` 主机名，
    fetch 固定补 ``dest_host=localhost``。这不影响本类要守的语义——``--yes``
    / ``-y`` 仍不得挤占位置参数槽位。
    """

    @staticmethod
    def _payload(argv):
        op = get_remote_op(argv[0])
        positional, extras = remote_cmd._split_payload(op, argv)
        return remote_cmd._build_extra_vars(op, positional, extras)

    def test_copy_leading_yes_keeps_slot_order(self):
        """前导 --yes 被摘掉：local/app.jar/jar_a//projects/ 仍各就各位。

        修复后 src=local 会翻译成 ``src: local`` + ``src_host: localhost``
        （playbook 用 src 判定模式、用 src_host 选主机），槽位顺序不变。
        """
        extra = self._payload(["copy", "--yes", "local", "/tmp/a.jar", "jar_a", "/projects/"])
        self.assertEqual(
            extra,
            {
                "src_host": "localhost",
                "src": "local",
                "src_path": "/tmp/a.jar",
                "dest_host": "jar_a",
                "dest_path": "/projects/",
            },
        )

    def test_copy_trailing_yes_keeps_slot_order(self):
        extra = self._payload(["copy", "local", "/tmp/a.jar", "jar_a", "/projects/", "--yes"])
        self.assertEqual(
            extra,
            {
                "src_host": "localhost",
                "src": "local",
                "src_path": "/tmp/a.jar",
                "dest_host": "jar_a",
                "dest_path": "/projects/",
            },
        )
        self.assertNotIn("--yes", extra.values())

    def test_fetch_leading_yes_stripped(self):
        extra = self._payload(["fetch", "--yes", "jar_a", "/remote/x", "/tmp/x"])
        self.assertEqual(
            extra,
            {
                "src_host": "jar_a",
                "src_path": "/remote/x",
                "dest": "local",
                "dest_host": "localhost",
                "dest_path": "/tmp/x",
            },
        )

    def test_fetch_trailing_yes_stripped(self):
        extra = self._payload(["fetch", "jar_a", "/remote/x", "/tmp/x", "--yes"])
        self.assertEqual(
            extra,
            {
                "src_host": "jar_a",
                "src_path": "/remote/x",
                "dest": "local",
                "dest_host": "localhost",
                "dest_path": "/tmp/x",
            },
        )
        self.assertNotIn("--yes", extra.values())

    def test_fetch_trailing_short_y_stripped(self):
        extra = self._payload(["fetch", "jar_a", "/remote/x", "/tmp/x", "-y"])
        self.assertEqual(
            extra,
            {
                "src_host": "jar_a",
                "src_path": "/remote/x",
                "dest": "local",
                "dest_host": "localhost",
                "dest_path": "/tmp/x",
            },
        )
        self.assertNotIn("-y", extra.values())

    def test_copy_trailing_short_y_keeps_slot_order(self):
        extra = self._payload(["copy", "local", "/tmp/a.jar", "jar_a", "/projects/", "-y"])
        self.assertEqual(
            extra,
            {
                "src_host": "localhost",
                "src": "local",
                "src_path": "/tmp/a.jar",
                "dest_host": "jar_a",
                "dest_path": "/projects/",
            },
        )
        self.assertNotIn("-y", extra.values())

    def test_fetch_short_form_trailing_yes_not_a_positional(self):
        """``fetch a /src --yes`` 的 --yes 不得成为第三个位置参数（dest_path）。"""
        positional, extras = remote_cmd._split_payload(
            remote_cmd.get_remote_op("fetch"), ["fetch", "jar_a", "/remote/x", "--yes"]
        )
        self.assertEqual(positional, ["jar_a", "/remote/x"])
        self.assertEqual(extras, [])

    def test_cmd_split_payload_keeps_trailing_yes(self):
        """过滤挪位置后，不带 guard 的 cmd 仍须原样透传 --yes。"""
        positional, extras = remote_cmd._split_payload(
            remote_cmd.get_remote_op("cmd"), ["cmd", "host", "echo", "--yes"]
        )
        self.assertEqual(positional, ["host", "echo", "--yes"])
        self.assertEqual(extras, [])


class TransferCliRunTest(unittest.TestCase):
    """从 run() 走完整链路：guard 生效且 --yes 不再错位。"""

    def _run(self, argv, *, normalize_identity=True):
        stderr = io.StringIO()
        stack = ExitStack()
        self.addCleanup(stack.close)
        run_mock = stack.enter_context(
            mock.patch.object(remote_cmd, "_run_playbook", return_value=0)
        )
        audit_mock = stack.enter_context(mock.patch("common.audit.log_audit"))
        stack.enter_context(mock.patch("sys.stdin.isatty", return_value=False))
        stack.enter_context(redirect_stderr(stderr))
        if normalize_identity:
            stack.enter_context(
                mock.patch("common.host_target.normalize_host_token", side_effect=lambda t: t)
            )
        rc = remote_cmd.run(list(argv))
        return rc, run_mock, audit_mock, stderr.getvalue()

    def test_run_copy_leading_yes_does_not_shift_slots(self):
        """前导 --yes 不占槽位；同时 ``local`` 已翻译成 playbook 的两处约定。"""
        rc, run_mock, _audit_mock, _stderr = self._run(
            ["copy", "--yes", "local", "/tmp/a.jar", "jar_a", "/projects/"]
        )
        self.assertEqual(rc, 0)
        extra_vars = run_mock.call_args[0][1]
        self.assertEqual(
            extra_vars,
            {
                "src_host": "localhost",
                "src": "local",
                "src_path": "/tmp/a.jar",
                "dest_host": "jar_a",
                "dest_path": "/projects/",
            },
        )

    def test_run_copy_broadcast_without_yes_rejected_and_audited(self):
        rc, run_mock, audit_mock, stderr = self._run(
            ["copy", "all", "/tmp/a.jar", "jar_a", "/projects/"]
        )
        self.assertEqual(rc, 2)
        run_mock.assert_not_called()
        self.assertIn("--yes", stderr)
        kwargs = audit_mock.call_args.kwargs
        self.assertEqual(kwargs["action"], "remote.copy")
        self.assertFalse(kwargs["ok"])
        self.assertIn("guard 拒绝", kwargs["detail"])

    def test_run_fetch_with_yes_allowed(self):
        rc, run_mock, _audit_mock, _stderr = self._run(
            ["fetch", "--yes", "jar_a", "/remote/x", "/tmp/x"]
        )
        self.assertEqual(rc, 0)
        extra_vars = run_mock.call_args[0][1]
        self.assertEqual(extra_vars["src_host"], "jar_a")
        self.assertEqual(extra_vars["src_path"], "/remote/x")
        self.assertEqual(extra_vars["dest_path"], "/tmp/x")
        # fetch 需要 dest_host 供 delegate_to 渲染（模式一/三任务在 when 之前渲染）
        self.assertEqual(extra_vars["dest_host"], "localhost")
        self.assertNotIn("--yes", extra_vars.values())

    def test_run_fetch_short_form_trailing_yes_rejected(self):
        """``fetch a /src --yes`` 曾把 --yes 当成 dest_path 并执行。"""
        rc, run_mock, audit_mock, _stderr = self._run(["fetch", "jar_a", "/remote/x", "--yes"])
        self.assertEqual(rc, 2)
        run_mock.assert_not_called()
        self.assertIn("参数不足", audit_mock.call_args.kwargs["detail"])

    def test_run_fetch_short_form_trailing_short_y_rejected(self):
        rc, run_mock, audit_mock, _stderr = self._run(["fetch", "jar_a", "/remote/x", "-y"])
        self.assertEqual(rc, 2)
        run_mock.assert_not_called()
        self.assertIn("参数不足", audit_mock.call_args.kwargs["detail"])

    def test_run_fetch_trailing_yes_keeps_real_dest_path(self):
        rc, run_mock, _audit_mock, _stderr = self._run(
            ["fetch", "jar_a", "/remote/x", "/tmp/x", "--yes"]
        )
        self.assertEqual(rc, 0)
        extra_vars = run_mock.call_args[0][1]
        self.assertEqual(extra_vars["dest_path"], "/tmp/x")
        self.assertNotIn("--yes", extra_vars.values())

    def test_run_copy_trailing_yes_keeps_real_dest_path(self):
        rc, run_mock, _audit_mock, _stderr = self._run(
            ["copy", "local", "/tmp/a.jar", "jar_a", "/projects/", "--yes"]
        )
        self.assertEqual(rc, 0)
        extra_vars = run_mock.call_args[0][1]
        self.assertEqual(extra_vars["dest_path"], "/projects/")
        self.assertNotIn("--yes", extra_vars.values())


class ArchiveRemoveSourceSubpathTest(unittest.TestCase):
    """archive remove_source=true 是递归删除：系统根子路径与危险子路径都必须拒绝。"""

    @staticmethod
    def _argv(src):
        return ["archive", "jara1", src, "/tmp/x.tar.gz", "--yes"]

    def _assert_rejected(self, src):
        extra = _archive_extra(src=src)
        rc, stderr = _call_guard(apply_archive_guard, extra, self._argv(src))
        self.assertEqual(rc, 2)
        self.assertIn(REJECT_REASON_KEY, extra)
        return stderr

    def _assert_allowed(self, src):
        extra = _archive_extra(src=src)
        rc, _stderr = _call_guard(apply_archive_guard, extra, self._argv(src))
        self.assertIsNone(rc)
        self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_system_subpaths_rejected(self):
        for src in (
            "/etc/passwd",
            "/usr/local/bin/x",
            "/root/x",
            "/boot/vmlinuz",
            "/var/spool/cron/root",
            "/var/spool/at/jobs/x",
        ):
            with self.subTest(src=src):
                stderr = self._assert_rejected(src)
                self.assertIn("拒绝删除系统目录", stderr)

    def test_normal_sources_allowed(self):
        for src in ("/tmp/x", "/projects/mpass/x", "/home/app/x", "/var/tmp/x"):
            with self.subTest(src=src):
                self._assert_allowed(src)

    def test_double_slash_work_root_rejected(self):
        """//var、//tmp 等双前导斜杠写法不能绕过 DENY_EXACT_PATHS。"""
        for src in ("//var", "//tmp", "//projects", "//home", "//app", "//data", "//opt"):
            with self.subTest(src=src):
                self._assert_rejected(src)

    def test_log_source_still_rejected_by_preexisting_guard(self):
        """删源复用 validate_clean_args 的既有口径：含 log 的路径仍被拒（与本次无关）。"""
        stderr = self._assert_rejected("/var/log/x")
        self.assertIn("log", stderr)

    def test_archive_without_remove_source_or_transfer_allows_system_source(self):
        """只打包不删源、不带 transfer_to 是纯本机读操作：系统路径不能顺手拒掉。"""
        extra = _archive_extra(src="/etc/passwd", remove_source="false")
        rc, _stderr = _call_guard(
            apply_archive_guard,
            extra,
            ["archive", "jara1", "/etc/passwd", "/tmp/x.tar.gz", "--yes"],
        )
        self.assertIsNone(rc)
        self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_archive_transfer_to_rejects_system_source_same_as_fetch(self):
        """带 transfer_to 时内容会落到别的主机，src 必须与 fetch 的 src_path 同口径拒绝。"""
        for src in ("/etc/hosts", "/root/.ssh", "/var/spool/cron"):
            with self.subTest(src=src):
                extra = _archive_extra(
                    src=src,
                    remove_source="false",
                    transfer_to="local2",
                    transfer_dest="/tmp/arch/",
                )
                rc, stderr = _call_guard(
                    apply_archive_guard,
                    extra,
                    [
                        "archive",
                        "jara1",
                        src,
                        "/tmp/x.tar.gz",
                        "transfer_to=local2",
                        "transfer_dest=/tmp/arch/",
                    ],
                )
                self.assertEqual(rc, 2)
                self.assertIn(REJECT_REASON_KEY, extra)
                self.assertIn("transfer_to", stderr)
                self.assertIn("fetch", stderr)


class TransferSystemPathTest(unittest.TestCase):
    """copy/fetch 必须拒绝系统目录，且 --yes 不解锁；工作根整个不拒绝。"""

    #: 工作根：整个根都不拒绝（fetch 日志到 /tmp、部署文件到 /projects 都正当）。
    _WORK_ROOTS = ("/tmp", "/projects", "/app", "/data", "/opt", "/home", "/var")

    @staticmethod
    def _copy_extra(src_path="/tmp/app.jar", dest_path="/projects/"):
        return {
            "src_host": "jara1",
            "src_path": src_path,
            "dest_host": "jarb1",
            "dest_path": dest_path,
        }

    @staticmethod
    def _fetch_extra(src_path="/data/app.log", dest_path="/tmp/app.log"):
        return {
            "src_host": "jara1",
            "src_path": src_path,
            "dest": "local",
            "dest_path": dest_path,
        }

    def _assert_rejected(self, extra, argv):
        rc, stderr = _call_guard(apply_transfer_guard, extra, argv)
        self.assertEqual(rc, 2)
        self.assertIn("系统目录", stderr)
        self.assertIn(REJECT_REASON_KEY, extra)
        return stderr

    def test_system_roots_rejected_and_work_roots_allowed(self):
        self.assertEqual(len(DENY_SYSTEM_PREFIXES), 12)
        self.assertEqual(len(self._WORK_ROOTS), 7)
        self.assertEqual(DENY_SYSTEM_PREFIXES | set(self._WORK_ROOTS), DENY_EXACT_PATHS)
        for path in sorted(DENY_SYSTEM_PREFIXES):
            with self.subTest(dest_path=path):
                self._assert_rejected(
                    self._copy_extra(dest_path=path),
                    ["copy", "jara1", "/tmp/app.jar", "jarb1", path],
                )
        for path in self._WORK_ROOTS:
            with self.subTest(dest_path=path):
                extra = self._copy_extra(dest_path=path)
                rc, _stderr = _call_guard(
                    apply_transfer_guard,
                    extra,
                    ["copy", "jara1", "/tmp/app.jar", "jarb1", path],
                )
                self.assertIsNone(rc)
                self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_system_prefix_subpaths_rejected(self):
        for path in (
            "/etc/passwd",
            "/etc/cron.d",
            "/usr/local/bin/x",
            "/boot/vmlinuz",
            "/proc/self/environ",
            "/sys/kernel/x",
            "/dev/null",
            "/root/x",
        ):
            with self.subTest(dest_path=path):
                self._assert_rejected(
                    self._copy_extra(dest_path=path),
                    ["copy", "jara1", "/tmp/app.jar", "jarb1", path],
                )

    # --- 工作根下的危险子路径：/var/spool/cron、/var/spool/at ---

    def _run_cli(self, argv):
        """走完整 run()：返回 rc、_run_playbook mock 与 stderr。"""
        stderr = io.StringIO()
        stack = ExitStack()
        self.addCleanup(stack.close)
        run_mock = stack.enter_context(
            mock.patch.object(remote_cmd, "_run_playbook", return_value=0)
        )
        stack.enter_context(mock.patch("common.audit.log_audit"))
        stack.enter_context(mock.patch("sys.stdin.isatty", return_value=False))
        stack.enter_context(redirect_stderr(stderr))
        stack.enter_context(
            mock.patch("common.host_target.normalize_host_token", side_effect=lambda t: t)
        )
        rc = remote_cmd.run(list(argv))
        return rc, run_mock, stderr.getvalue()

    @staticmethod
    def _copy_argv(path):
        return ["copy", "jara1", "/tmp/app.jar", "jarb1", path]

    @staticmethod
    def _fetch_argv(path):
        return ["fetch", "jara1", path, "/tmp/ok.log"]

    def test_dangerous_subpaths_rejected_copy_and_fetch(self):
        """工作根放行，但 /var/spool/cron、/var/spool/at 及其子路径必须拒绝。"""
        for path in (
            "/var/spool/cron",
            "/var/spool/cron/",
            "/var/spool/cron/root",
            "/var/spool/cron/crontabs/root",
            "/var/spool/at",
            "/var/spool/at/jobs/x",
        ):
            with self.subTest(direction="copy", path=path):
                rc, run_mock, stderr = self._run_cli(self._copy_argv(path))
                self.assertEqual(rc, 2)
                run_mock.assert_not_called()
                self.assertIn("系统目录", stderr)
            with self.subTest(direction="fetch", path=path):
                rc, run_mock, stderr = self._run_cli(self._fetch_argv(path))
                self.assertEqual(rc, 2)
                run_mock.assert_not_called()
                self.assertIn("系统目录", stderr)

    def test_dangerous_subpath_normalization_bypass_rejected(self):
        """归一化（含双前导斜杠折叠）后再判定，写法变化不能绕过。"""
        for path in (
            "/var/./spool/../spool/cron/root",
            "/tmp/../var/spool/cron/root",
            "//var/spool/cron/root",
            "/./var/spool/cron/root",
        ):
            with self.subTest(direction="copy", path=path):
                rc, run_mock, stderr = self._run_cli(self._copy_argv(path))
                self.assertEqual(rc, 2)
                run_mock.assert_not_called()
                self.assertIn("系统目录", stderr)
            with self.subTest(direction="fetch", path=path):
                rc, run_mock, stderr = self._run_cli(self._fetch_argv(path))
                self.assertEqual(rc, 2)
                run_mock.assert_not_called()
                self.assertIn("系统目录", stderr)

    def test_work_root_and_lookalikes_still_allowed(self):
        """未误伤：工作根、/var 下日志/数据/邮箱，以及前缀近似但不是子路径的目录。"""
        for path in (
            "/tmp",
            "/tmp/",
            "/tmp/x",
            "/projects/mpass/",
            "/data/app.log",
            "/home/app/x",
            "/opt/app/x",
            "/var",
            "/var/",
            "/var/log",
            "/var/log/monitor/app.log",
            "/var/log/x",
            "/var/tmp/x",
            "/var/lib/mysql/data",
            "/var/spool/mail/app",
            "/var/spool/cronx",  # 前缀近似但不是子路径
            "/var/spool/att",  # 前缀近似但不是子路径
        ):
            with self.subTest(direction="copy", path=path):
                rc, run_mock, _stderr = self._run_cli(self._copy_argv(path))
                self.assertEqual(rc, 0)
                run_mock.assert_called_once()
            with self.subTest(direction="fetch", path=path):
                rc, run_mock, _stderr = self._run_cli(self._fetch_argv(path))
                self.assertEqual(rc, 0)
                run_mock.assert_called_once()

    def test_normalization_bypass_rejected(self):
        # //etc 是重点：posixpath.normpath("//etc") 仍返回 "//etc"。
        for path in ("//etc", "///etc", "/etc/", "/etc/.", "/etc/../etc", "/./etc", "\\etc"):
            with self.subTest(dest_path=path):
                self._assert_rejected(
                    self._copy_extra(dest_path=path),
                    ["copy", "jara1", "/tmp/app.jar", "jarb1", path],
                )

    def test_work_root_normal_paths_allowed(self):
        for path in (
            "/projects/",
            "/projects/mpass/",
            "/tmp/x",
            "/tmp/app.log",
            "/data/app.log",
            "/opt/app",
            "/app/x",
            "/home/x/y",
            "/var/log/monitor/x",
        ):
            with self.subTest(dest_path=path):
                extra = self._copy_extra(dest_path=path)
                rc, _stderr = _call_guard(
                    apply_transfer_guard,
                    extra,
                    ["copy", "jara1", "/tmp/app.jar", "jarb1", path],
                )
                self.assertIsNone(rc)
                self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_work_root_writing_style_consistent(self):
        """工作根不拒绝，且结论与尾部斜杠/点/双斜杠写法无关。"""
        for path in (
            "/tmp",
            "/tmp/",
            "/tmp/.",
            "/tmp//",
            "//tmp",
            "//tmp/",
            "/projects",
            "/projects/",
            "/projects//",
            "/data",
            "/data/",
            "/var",
            "/var/",
        ):
            with self.subTest(dest_path=path):
                self.assertIsNone(_denied_transfer_path(path))

    def test_fetch_log_to_tmp_root_allowed(self):
        """拉日志到 /tmp 根是 fetch 的标准用法，不能拒。"""
        extra = self._fetch_extra(src_path="/data/app.log", dest_path="/tmp")
        rc, _stderr = _call_guard(
            apply_transfer_guard, extra, ["fetch", "jara1", "/data/app.log", "/tmp"]
        )
        self.assertIsNone(rc)
        self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_src_path_system_rejected_but_logs_allowed(self):
        for path in ("/etc/passwd", "/proc/self/environ", "/dev/sda"):
            with self.subTest(src_path=path):
                self._assert_rejected(
                    self._copy_extra(src_path=path),
                    ["copy", "jara1", path, "jarb1", "/projects/"],
                )
        for path in ("/var/log/app/error.log", "/data/app.log"):
            with self.subTest(src_path=path):
                extra = self._fetch_extra(src_path=path)
                rc, _stderr = _call_guard(
                    apply_transfer_guard, extra, ["fetch", "jara1", path, "/tmp/app.log"]
                )
                self.assertIsNone(rc)
                self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_yes_does_not_unlock_system_paths(self):
        copy_extra = self._copy_extra(dest_path="/etc")
        self._assert_rejected(
            copy_extra, ["copy", "jara1", "/tmp/app.jar", "jarb1", "/etc", "--yes"]
        )
        fetch_extra = self._fetch_extra(src_path="/etc/passwd", dest_path="/tmp/x")
        self._assert_rejected(fetch_extra, ["fetch", "jara1", "/etc/passwd", "/tmp/x", "--yes"])

    def test_run_copy_into_cron_dir_rejected(self):
        stderr = io.StringIO()
        stack = ExitStack()
        self.addCleanup(stack.close)
        run_mock = stack.enter_context(
            mock.patch.object(remote_cmd, "_run_playbook", return_value=0)
        )
        audit_mock = stack.enter_context(mock.patch("common.audit.log_audit"))
        stack.enter_context(mock.patch("sys.stdin.isatty", return_value=False))
        stack.enter_context(redirect_stderr(stderr))
        stack.enter_context(
            mock.patch("common.host_target.normalize_host_token", side_effect=lambda t: t)
        )
        rc = remote_cmd.run(["copy", "jara1", "/tmp/app.jar", "jarb1", "/etc/cron.d"])
        self.assertEqual(rc, 2)
        run_mock.assert_not_called()
        self.assertIn("系统目录", stderr.getvalue())
        kwargs = audit_mock.call_args.kwargs
        self.assertEqual(kwargs["action"], "remote.copy")
        self.assertFalse(kwargs["ok"])
        self.assertIn("guard 拒绝", kwargs["detail"])

    def test_denied_transfer_path_direct(self):
        self.assertIsNone(_denied_transfer_path("/projects/"))
        self.assertIsNone(_denied_transfer_path("/tmp/x"))
        self.assertIsNone(_denied_transfer_path("/var/log/app/error.log"))
        self.assertIsNone(_denied_transfer_path("/projects"))
        self.assertIsNone(_denied_transfer_path("/tmp"))
        self.assertIsNone(_denied_transfer_path("/projects/."))
        self.assertIsNone(_denied_transfer_path("//tmp"))
        self.assertEqual(_denied_transfer_path("/etc/passwd"), "系统目录")
        self.assertEqual(_denied_transfer_path("//etc"), "系统目录")
        self.assertEqual(_denied_transfer_path("\\etc"), "系统目录")
        relative = _denied_transfer_path("relative/path")
        self.assertIsNotNone(relative)
        self.assertIn("绝对路径", relative)
        self.assertIn("无法确认相对路径的落点", relative)

    def test_denied_transfer_path_dangerous_subpaths_direct(self):
        self.assertEqual(len(DENY_SYSTEM_SUBPATHS), 2)
        for path in (
            "/var/spool/cron",
            "/var/spool/cron/root",
            "/var/spool/cron/crontabs/root",
            "/var/spool/at",
            "/var/spool/at/jobs/x",
            "/var/./spool/../spool/cron/root",
            "/tmp/../var/spool/cron/root",
            "//var/spool/cron/root",
            "/./var/spool/cron/root",
        ):
            with self.subTest(path=path):
                self.assertEqual(_denied_transfer_path(path), "系统目录")
        # 前缀近似但不是子路径，不能误拒。
        for path in ("/var/spool/cronx", "/var/spool/att", "/var/spool/mail/app", "/var/log/x"):
            with self.subTest(path=path):
                self.assertIsNone(_denied_transfer_path(path))

    def test_system_prefixes_do_not_include_work_roots(self):
        self.assertEqual(len(DENY_SYSTEM_PREFIXES), 12)
        self.assertTrue(DENY_SYSTEM_PREFIXES <= DENY_EXACT_PATHS)
        for work_root in ("/tmp", "/projects", "/app", "/data", "/opt", "/home", "/var"):
            self.assertNotIn(work_root, DENY_SYSTEM_PREFIXES)
        # 危险子路径不在工作根拒绝名单里（工作根本身继续放行）。
        self.assertFalse(DENY_SYSTEM_SUBPATHS & DENY_EXACT_PATHS)
        self.assertFalse(DENY_SYSTEM_SUBPATHS & DENY_SYSTEM_PREFIXES)


if __name__ == "__main__":
    unittest.main()
