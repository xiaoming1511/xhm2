# -*- coding: utf-8 -*-
"""cmd/cfg 广播目标 guard 回归测试。

背景：``common/host_target.normalize_host_token`` 改为把 ``all`` / ``local`` /
``*?`` 原样透传后，``remote cmd`` / ``remote cfg`` 不再因「空 hosts」失败关闭，
广播目标会真的派发到全部主机。本文件锁定修复：

1. target 为 all / ALL / * / jar* / all,web1 / jar? 时，未显式 ``--yes`` /
   ``-y`` 一律拒绝（rc=2）并写审计；带 ``--yes`` 放行。
2. ``remote cmd host echo --yes`` 的 ``--yes`` **仍作为命令参数透传**，不能被
   guard 的选项剥离吃掉（这是加 guard 最容易引入的回归）。
3. 非广播目标（jara1 / jar_a / IP）不受影响。
4. playbook 侧（remote_command.yml / remote_config.yml）有与 CLI 同口径的
   第二道闸，并用 ``_xhm_allow_broadcast`` 放行 CLI 已确认的广播。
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
from common.remote_ops import (
    REJECT_REASON_KEY,
    RemoteOp,
    _format_usage_line,
    apply_broadcast_target_guard,
    get_remote_op,
    is_broadcast_target,
)

_PLAYBOOK_DIR = os.path.join(_ROOT, "ansible", "playbook")

#: 必须要求 --yes 的广播目标（覆盖大小写、纯通配符、前缀通配符、逗号列表）。
BROADCAST_TARGETS = ["all", "ALL", "*", "jar*", "all,web1", "jar?"]
#: 普通目标：不得受广播 guard 影响。
NORMAL_TARGETS = ["jara1", "jar_a", "10.108.232.134"]


class _CaptureMixin(object):
    """受控环境下调用 guard / run()，不触碰外部服务。"""

    def _call_guard(self, extra, argv):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc = apply_broadcast_target_guard(extra, argv)
        return rc, stderr.getvalue()

    def _run_cli(self, argv):
        stderr = io.StringIO()
        with ExitStack() as stack:
            run_mock = stack.enter_context(
                mock.patch.object(remote_cmd, "_run_playbook", return_value=0)
            )
            audit_mock = stack.enter_context(mock.patch.object(remote_cmd, "_audit_remote"))
            stack.enter_context(mock.patch("sys.stdin.isatty", return_value=False))
            # 主机名解析需要清单；这里只验证 guard，把 target 原样放行。
            stack.enter_context(
                mock.patch("common.host_target.normalize_host_token", side_effect=lambda t: t)
            )
            stack.enter_context(redirect_stderr(stderr))
            rc = remote_cmd.run(list(argv))
        return rc, run_mock, audit_mock, stderr.getvalue()


class BroadcastTargetGuardUnitTest(_CaptureMixin, unittest.TestCase):
    """guard 本身的判定（不经过 CLI 参数拆分）。"""

    def test_broadcast_target_without_yes_rejected(self):
        for target in BROADCAST_TARGETS:
            extra = {"target": target}
            rc, stderr = self._call_guard(extra, ["cmd", target, "whoami"])
            self.assertEqual(rc, 2, target)
            self.assertIn("--yes", stderr)
            self.assertIn(REJECT_REASON_KEY, extra)
            self.assertNotIn("_xhm_allow_broadcast", extra)

    def test_broadcast_target_with_yes_allowed(self):
        for flag in ("--yes", "-y"):
            for target in BROADCAST_TARGETS:
                extra = {"target": target}
                rc, stderr = self._call_guard(extra, ["cmd", flag, target, "whoami"])
                self.assertIsNone(rc, target)
                self.assertEqual(extra["_xhm_allow_broadcast"], "true")
                self.assertEqual(stderr, "")

    def test_normal_target_allowed_without_yes(self):
        for target in NORMAL_TARGETS:
            extra = {"target": target}
            rc, stderr = self._call_guard(extra, ["cfg", target, "/app/x.conf"])
            self.assertIsNone(rc, target)
            self.assertEqual(stderr, "")
            self.assertNotIn("_xhm_allow_broadcast", extra)

    def test_empty_or_missing_target_rejected(self):
        for extra in ({"target": ""}, {}):
            captured = dict(extra)
            rc, stderr = self._call_guard(captured, ["cmd", "", "whoami"])
            self.assertEqual(rc, 2)
            self.assertIn("target", stderr)
            self.assertIn(REJECT_REASON_KEY, captured)

    def test_is_broadcast_target_classification(self):
        for target in BROADCAST_TARGETS:
            self.assertTrue(is_broadcast_target(target), target)
        for target in NORMAL_TARGETS:
            self.assertFalse(is_broadcast_target(target), target)

    def test_cmd_and_cfg_keep_own_flags_in_payload(self):
        for name in ("cmd", "cfg"):
            op = get_remote_op(name)
            self.assertIs(op.guard, apply_broadcast_target_guard, name)
            # --yes 属于命令/配置载荷，不能像 clean 那样整段剥离。
            self.assertFalse(op.strips_own_flags, name)
        for name in ("clean", "archive", "copy", "fetch"):
            self.assertTrue(get_remote_op(name).strips_own_flags, name)


class CliBroadcastGuardTest(_CaptureMixin, unittest.TestCase):
    """从 run() 走完整链路：拒绝写审计、--yes 放行且不破坏载荷。"""

    def test_cmd_broadcast_without_yes_rejected_and_audited(self):
        for target in BROADCAST_TARGETS:
            rc, run_mock, audit_mock, stderr = self._run_cli(["cmd", target, "whoami"])
            self.assertEqual(rc, 2, target)
            run_mock.assert_not_called()
            self.assertIn("--yes", stderr)
            args, kwargs = audit_mock.call_args
            self.assertEqual(args[0], "cmd")
            self.assertEqual(args[2], 2)
            self.assertFalse(kwargs["detail"].startswith("rc="))
            self.assertIn("guard 拒绝", kwargs["detail"])
            self.assertIn("--yes", kwargs["detail"])

    def test_cfg_broadcast_without_yes_rejected_and_audited(self):
        for target in BROADCAST_TARGETS:
            rc, run_mock, audit_mock, _stderr = self._run_cli(
                ["cfg", target, "/app/x.conf", "config_line=evil=1"]
            )
            self.assertEqual(rc, 2, target)
            run_mock.assert_not_called()
            args, kwargs = audit_mock.call_args
            self.assertEqual(args[0], "cfg")
            self.assertEqual(args[2], 2)
            self.assertIn("guard 拒绝", kwargs["detail"])

    def test_cmd_broadcast_with_leading_yes_runs(self):
        rc, run_mock, _audit_mock, _stderr = self._run_cli(["cmd", "--yes", "all", "whoami"])
        self.assertEqual(rc, 0)
        extra = run_mock.call_args[0][1]
        self.assertEqual(extra["target"], "all")
        self.assertEqual(extra["cmd"], "whoami")
        self.assertEqual(extra["_xhm_allow_broadcast"], "true")

    def test_cfg_broadcast_with_yes_runs(self):
        rc, run_mock, _audit_mock, _stderr = self._run_cli(
            ["cfg", "all", "/app/x.conf", "config_line=evil=1", "--yes"]
        )
        self.assertEqual(rc, 0)
        extra = run_mock.call_args[0][1]
        self.assertEqual(extra["target"], "all")
        self.assertEqual(extra["config_path"], "/app/x.conf")
        self.assertEqual(extra["config_line"], "evil=1")
        self.assertEqual(extra["_xhm_allow_broadcast"], "true")

    def test_cmd_keeps_trailing_yes_as_command_payload(self):
        """核心回归：挂上 guard 后 ``cmd host echo --yes`` 不能少一个参数。"""
        rc, run_mock, _audit_mock, _stderr = self._run_cli(["cmd", "jar_a", "echo", "--yes"])
        self.assertEqual(rc, 0)
        extra = run_mock.call_args[0][1]
        self.assertEqual(extra["cmd"], "echo --yes")
        self.assertNotIn("_xhm_allow_broadcast", extra)

    def test_cmd_broadcast_keeps_trailing_yes_as_payload_and_confirms(self):
        rc, run_mock, _audit_mock, _stderr = self._run_cli(["cmd", "all", "echo", "--yes"])
        self.assertEqual(rc, 0)
        extra = run_mock.call_args[0][1]
        self.assertEqual(extra["cmd"], "echo --yes")
        self.assertEqual(extra["_xhm_allow_broadcast"], "true")

    def test_cmd_short_y_kept_in_payload(self):
        rc, run_mock, _audit_mock, _stderr = self._run_cli(["cmd", "jar_a", "echo", "-y"])
        self.assertEqual(rc, 0)
        self.assertEqual(run_mock.call_args[0][1]["cmd"], "echo -y")

    def test_normal_targets_unaffected(self):
        for target in NORMAL_TARGETS:
            rc, run_mock, _audit_mock, _stderr = self._run_cli(["cmd", target, "whoami"])
            self.assertEqual(rc, 0, target)
            extra = run_mock.call_args[0][1]
            self.assertEqual(extra["target"], target)
            self.assertNotIn("_xhm_allow_broadcast", extra)

        rc, run_mock, _audit_mock, _stderr = self._run_cli(
            ["cfg", "jar_a", "/app/x.conf", "config_line=worker_processes 4;"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(run_mock.call_args[0][1]["target"], "jar_a")

    def test_cfg_leading_yes_stripped(self):
        rc, run_mock, _audit_mock, _stderr = self._run_cli(
            ["cfg", "--yes", "all", "/app/x.conf", "config_line=x"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(run_mock.call_args[0][1]["target"], "all")


class SplitPayloadBroadcastTest(unittest.TestCase):
    """--yes/-y 的剥离按子命令语义区分（cmd/cfg 只剥离选项区）。"""

    def test_cmd_keeps_trailing_yes(self):
        positional, extras = remote_cmd._split_payload(
            get_remote_op("cmd"), ["cmd", "host", "echo", "--yes"]
        )
        self.assertEqual(positional, ["host", "echo", "--yes"])
        self.assertEqual(extras, [])

    def test_cmd_strips_leading_yes(self):
        positional, extras = remote_cmd._split_payload(
            get_remote_op("cmd"), ["cmd", "--yes", "all", "echo", "hi"]
        )
        self.assertEqual(positional, ["all", "echo", "hi"])
        self.assertEqual(extras, [])

    def test_cfg_keeps_trailing_yes_and_leading_stripped(self):
        op = get_remote_op("cfg")
        self.assertEqual(
            remote_cmd._split_payload(op, ["cfg", "all", "/app/x.conf", "k=v", "--yes"]),
            (["all", "/app/x.conf", "--yes"], ["k=v"]),
        )
        self.assertEqual(
            remote_cmd._split_payload(op, ["cfg", "--yes", "all", "/app/x.conf", "k=v"]),
            (["all", "/app/x.conf"], ["k=v"]),
        )

    def test_clean_still_strips_everywhere(self):
        positional, _extras = remote_cmd._split_payload(
            get_remote_op("clean"), ["clean", "jar_a", "/tmp/x", "--yes"]
        )
        self.assertEqual(positional, ["jar_a", "/tmp/x"])

    def test_split_own_flags_without_guard_passes_through(self):
        self.assertEqual(
            remote_cmd._split_own_flags(["--yes", "host"], guarded=False, consume_flags=False),
            ["--yes", "host"],
        )

    def test_split_own_flags_option_region_survives_kv(self):
        self.assertEqual(
            remote_cmd._split_own_flags(
                ["--yes", "k=v", "host", "--yes"], guarded=True, consume_flags=False
            ),
            ["k=v", "host", "--yes"],
        )


class HelperBranchTest(unittest.TestCase):
    """登记表/入口的边界分支（挂 guard 后仍须保留可用形态）。"""

    @staticmethod
    def _bare_op(**kwargs):
        return RemoteOp("noop", "noop", 0, lambda positional: {}, **kwargs)

    def test_apply_guard_without_guard_returns_none(self):
        self.assertIsNone(remote_cmd._apply_guard(self._bare_op(), "noop", {}, []))

    def test_build_extra_vars_ignores_empty_and_existing_keys(self):
        op = self._bare_op()
        op.build_extra_vars = lambda positional: {"k": "built"}
        self.assertEqual(
            remote_cmd._build_extra_vars(op, [], ["k=other", "=empty"]),
            {"k": "built"},
        )

    def test_format_usage_line_without_description(self):
        line = _format_usage_line(self._bare_op(usage_args="<target>"))
        self.assertEqual(line, "  xhm remote noop    <target>")


class PlaybookBroadcastGuardTest(unittest.TestCase):
    """playbook 侧第二道闸：YAML 可解析且含广播判定与显式确认放行。"""

    def _text(self, name):
        path = os.path.join(_PLAYBOOK_DIR, name)
        with open(path, "r", encoding="utf-8") as handle:
            docs = yaml.safe_load(handle)
        self.assertIsInstance(docs, list)
        return yaml.safe_dump(docs, allow_unicode=True)

    def test_remote_config_has_broadcast_guard(self):
        text = self._text("remote_config.yml")
        self.assertIn("广播目标校验", text)
        self.assertIn("_xhm_allow_broadcast", text)
        self.assertIn("_target_broadcast", text)
        self.assertIn("regex_findall", text)

    def test_remote_command_has_broadcast_guard(self):
        text = self._text("remote_command.yml")
        self.assertIn("_xhm_allow_broadcast", text)
        self.assertIn("_target_broadcast", text)
        # 旧实现只拦字面量 all/*/空串，必须已被广播判定取代。
        self.assertNotIn("not in ['all', '*', '']", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
