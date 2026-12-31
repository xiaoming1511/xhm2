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
5. cfg 的广播判定前置在 ``hosts: all:localhost`` 的 preflight play：target
   匹配不到任何主机（jarz*）时主 play 会被整体跳过，闸仍须执行并 rc=2；
   -l all / -l 'jar*' 这类广播 limit 同样被拒。
6. 拼错的非通配符 target（jarz）解析不到主机时，preflight 的「目标可解析
   校验」必须 rc=2，不能退化成 ``skipping: no hosts matched`` + rc=0。
7. Ansible 正则主机模式 ``~regex``（``~.`` 命中全部主机）与 ``*?[`` 同口径
   按广播拦截：CLI 的 ``is_broadcast_target`` 与两个 playbook 的
   target/limit 判定都要覆盖。
8. 空清单下 preflight 仍须运行（``hosts: all:localhost`` + 清单非空校验），
   不能退化成 ``skipping: no hosts matched`` + rc=0；target 与 ``-l`` 完全
   不相交时主 play 会被收敛成空集，目标可解析校验须与实际执行主机
   （``ansible_play_hosts_all``）求交后拒绝。
9. 纯分隔符 target（``","`` / ``":"`` / ``",,"`` / ``" , "``，以及分隔符
   之间夹空白的 ``", ,"`` / ``": :"``）：去掉分隔符和空白后切不出任何非空
   token，广播判定与逐段校验都会整体跳过，而 Play 2 的 hosts 会被 Ansible
   当广播模式在全部主机上执行。CLI 须按广播拒绝，两个 playbook 须在
   preflight 明确拒绝纯分隔符 target（`select | list` 滤掉空串 token），
   但不能误杀「未传 target + -l」的合法路径。
10. ``-l`` 侧同口径：``-l ','`` / ``-l ' , '`` / ``-l ', ,'`` 同样切不出
    非空 token，``_limit_broadcast`` 必须判为广播并拒绝，不能退化成全量执行。
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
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
    _has_yes_before_positional,
    apply_broadcast_target_guard,
    get_remote_op,
    is_broadcast_target,
)

_PLAYBOOK_DIR = os.path.join(_ROOT, "ansible", "playbook")


def _ansible_playbook_bin():
    """定位与当前解释器同环境的 ansible-playbook（venv 未激活也能找到）。"""
    candidate = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return shutil.which("ansible-playbook")


ANSIBLE_PLAYBOOK = _ansible_playbook_bin()

#: 必须要求 --yes 的广播目标（覆盖大小写、纯通配符、前缀通配符、逗号列表、
#: Ansible 正则主机模式 ``~regex``）。
BROADCAST_TARGETS = ["all", "ALL", "*", "jar*", "all,web1", "jar?", "~.", "~^jara"]
#: 普通目标：不得受广播 guard 影响。
NORMAL_TARGETS = ["jara1", "jar_a", "10.108.232.134"]
#: 纯分隔符/空白 target：去掉分隔符和空白后为空，但会被 Ansible 当广播模式。
SEPARATOR_ONLY_TARGETS = [
    ",",
    ":",
    ",,",
    " , ",
    ", ,",
    ": :",
    ",, ,,",
    " ,\t, ",
    "&&",
    "!",
]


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

    def test_ansible_regex_host_pattern_is_broadcast(self):
        """``~regex`` 是 Ansible 合法的多主机模式，必须与 ``*?[`` 同口径拦截。

        只按 ``,:&!`` 分段后的**段首** ``~`` 判定：普通名字中间的 ``~``
        不能被误伤（宁可过度拦，但不能把非模式目标当广播）。
        """
        for target in ("~.", "~^jara", "~.*", "jar_a:~.+", "all,~^web"):
            self.assertTrue(is_broadcast_target(target), target)
        for target in ("jar~a", "jar_a~b", "web~1"):
            self.assertFalse(is_broadcast_target(target), target)

    def test_cmd_and_cfg_keep_own_flags_in_payload(self):
        for name in ("cmd", "cfg"):
            op = get_remote_op(name)
            self.assertIs(op.guard, apply_broadcast_target_guard, name)
            # --yes 属于命令/配置载荷，不能像 clean 那样整段剥离。
            self.assertFalse(op.strips_own_flags, name)
        for name in ("clean", "archive", "copy", "fetch"):
            self.assertTrue(get_remote_op(name).strips_own_flags, name)

    def test_separator_only_target_is_broadcast(self):
        """纯分隔符 target 切不出 token，CLI 须按广播拒绝（含 clean 等）。"""
        for target in SEPARATOR_ONLY_TARGETS:
            self.assertTrue(is_broadcast_target(target), target)
            extra = {"target": target}
            rc, stderr = self._call_guard(extra, ["cmd", target, "whoami"])
            self.assertEqual(rc, 2, target)
            self.assertIn("--yes", stderr, target)
            self.assertIn(REJECT_REASON_KEY, extra, target)
            self.assertNotIn("_xhm_allow_broadcast", extra, target)
            # cfg 侧同口径。
            extra = {"target": target}
            rc, _stderr = self._call_guard(extra, ["cfg", target, "/app/x.conf"])
            self.assertEqual(rc, 2, target)
            self.assertIn(REJECT_REASON_KEY, extra, target)
            # 破坏性操作同样拦截。
            extra = {"target": target}
            rc, _stderr = self._call_guard(extra, ["clean", target, "/tmp/x"])
            self.assertEqual(rc, 2, target)
            self.assertIn(REJECT_REASON_KEY, extra, target)

    def test_separator_only_target_with_leading_yes_allowed_by_cli_guard(self):
        """CLI 与既有广播同口径：target 前显式 --yes 才写放行标记（playbook 另行拒绝）。"""
        for target in SEPARATOR_ONLY_TARGETS:
            extra = {"target": target}
            rc, stderr = self._call_guard(extra, ["cmd", "--yes", target, "whoami"])
            self.assertIsNone(rc, target)
            self.assertEqual(extra["_xhm_allow_broadcast"], "true", target)
            self.assertEqual(stderr, "", target)
            # target 之后的 --yes 是载荷，不算确认。
            extra = {"target": target}
            rc, stderr = self._call_guard(extra, ["cmd", target, "echo", "--yes"])
            self.assertEqual(rc, 2, target)
            self.assertIn(REJECT_REASON_KEY, extra, target)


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
            ["cfg", "--yes", "all", "/app/x.conf", "config_line=evil=1"]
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

    def test_cmd_broadcast_trailing_yes_is_payload_not_confirmation(self):
        """target 之后的 --yes 是命令载荷，不能当成广播确认（同 apt-get --yes）。"""
        rc, run_mock, _audit_mock, stderr = self._run_cli(["cmd", "all", "echo", "--yes"])
        self.assertEqual(rc, 2)
        run_mock.assert_not_called()
        self.assertIn("--yes", stderr)

    def test_cmd_broadcast_package_manager_flags_rejected(self):
        """包管理器 -y/--yes 是最常见的广播命令形态，绝不能被误读为确认。"""
        for argv in (
            ["cmd", "all", "yum", "-y", "update"],
            ["cmd", "all", "apt-get", "-y", "install", "nginx"],
            ["cmd", "jar*", "dnf", "-y", "upgrade"],
            ["cmd", "all", "systemctl", "restart", "-y", "foo"],
            ["cmd", "all", "apt-get", "--yes", "install", "nginx"],
        ):
            rc, run_mock, audit_mock, stderr = self._run_cli(argv)
            self.assertEqual(rc, 2, argv)
            run_mock.assert_not_called()
            self.assertIn("--yes", stderr)
            self.assertEqual(audit_mock.call_args.args[2], 2, argv)

    def test_cmd_broadcast_confirmed_by_leading_yes_keeps_payload_flags(self):
        rc, run_mock, _audit_mock, _stderr = self._run_cli(
            ["cmd", "--yes", "all", "yum", "-y", "update"]
        )
        self.assertEqual(rc, 0)
        extra = run_mock.call_args[0][1]
        self.assertEqual(extra["cmd"], "yum -y update")
        self.assertEqual(extra["_xhm_allow_broadcast"], "true")

    def test_cmd_non_broadcast_keeps_package_manager_flags(self):
        rc, run_mock, _audit_mock, _stderr = self._run_cli(["cmd", "jar_a", "yum", "-y", "update"])
        self.assertEqual(rc, 0)
        extra = run_mock.call_args[0][1]
        self.assertEqual(extra["cmd"], "yum -y update")
        self.assertNotIn("_xhm_allow_broadcast", extra)

    def test_cmd_short_y_kept_in_payload(self):
        rc, run_mock, _audit_mock, _stderr = self._run_cli(["cmd", "jar_a", "echo", "-y"])
        self.assertEqual(rc, 0)
        self.assertEqual(run_mock.call_args[0][1]["cmd"], "echo -y")

    def test_separator_only_target_rejected_and_audited(self):
        for target in SEPARATOR_ONLY_TARGETS:
            for argv in (
                ["cmd", target, "whoami"],
                ["cfg", target, "/app/x.conf", "config_line=evil=1"],
            ):
                rc, run_mock, audit_mock, stderr = self._run_cli(argv)
                self.assertEqual(rc, 2, argv)
                run_mock.assert_not_called()
                self.assertIn("--yes", stderr, argv)
                self.assertEqual(audit_mock.call_args.args[2], 2, argv)
                self.assertIn("guard 拒绝", audit_mock.call_args.kwargs["detail"], argv)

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

    def test_regex_host_pattern_rejected_across_subcommands(self):
        """``~regex`` 一次圈定全部主机：所有挂广播 guard 的子命令都要拒绝。

        破坏性操作（archive/copy/fetch）不带 --yes 时最危险：``~.+`` 会
        真的打包/传输/清理整个清单。
        """
        for argv in (
            ["cfg", "~.", "/app/x.conf", "config_line=a=b"],
            ["cmd", "~.", "whoami"],
            ["cmd", "~^jara", "whoami"],
            ["archive", "~.+", "/tmp/x", "/tmp/y"],
            ["copy", "~.+", "/tmp/x", "jara1", "/tmp/y"],
            ["fetch", "~.+", "/tmp/x", "/tmp/y"],
        ):
            rc, run_mock, audit_mock, stderr = self._run_cli(argv)
            self.assertEqual(rc, 2, argv)
            run_mock.assert_not_called()
            self.assertIn("--yes", stderr, argv)
            self.assertEqual(audit_mock.call_args.args[2], 2, argv)

    def test_cfg_regex_target_with_leading_yes_runs(self):
        rc, run_mock, _audit_mock, _stderr = self._run_cli(
            ["cfg", "--yes", "~.", "/app/x.conf", "config_line=a=b"]
        )
        self.assertEqual(rc, 0)
        extra = run_mock.call_args[0][1]
        self.assertEqual(extra["target"], "~.")
        self.assertEqual(extra["_xhm_allow_broadcast"], "true")

    def test_ip_target_normalized_to_alias_before_playbook(self):
        """IP 目标先经 normalize_host_token 换成别名，不触发「解析不到主机」。

        playbook 的目标可解析校验只认清单主机名，不看 ansible_host；CLI 这条
        链路必须把 10.108.232.134 换成 jara1 再交给 playbook。
        """
        fake_inventory = {
            "hosts_addr_map": {"jara1": "10.108.232.134"},
            "hosts_by_group": {},
            "hosts": ["jara1"],
        }
        stderr = io.StringIO()
        with ExitStack() as stack:
            run_mock = stack.enter_context(
                mock.patch.object(remote_cmd, "_run_playbook", return_value=0)
            )
            stack.enter_context(mock.patch.object(remote_cmd, "_audit_remote"))
            stack.enter_context(mock.patch("sys.stdin.isatty", return_value=False))
            stack.enter_context(
                mock.patch(
                    "common.host_target.get_raw_inventory",
                    return_value=fake_inventory,
                )
            )
            stack.enter_context(redirect_stderr(stderr))
            rc = remote_cmd.run(["cfg", "10.108.232.134", "/app/x.conf", "config_line=a=b"])
        self.assertEqual(rc, 0, stderr.getvalue())
        extra = run_mock.call_args[0][1]
        self.assertEqual(extra["target"], "jara1")
        self.assertNotIn("_xhm_allow_broadcast", extra)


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

    def test_build_extra_vars_rejects_unknown_and_malformed_keys(self):
        op = self._bare_op()
        op.build_extra_vars = lambda positional: {"k": "built"}
        with self.assertRaises(ValueError):
            remote_cmd._build_extra_vars(op, [], ["k=other"])
        with self.assertRaises(ValueError):
            remote_cmd._build_extra_vars(op, [], ["=empty"])

    def test_format_usage_line_without_description(self):
        line = _format_usage_line(self._bare_op(usage_args="<target>"))
        self.assertEqual(line, "  xhm remote noop    <target>")

    def test_has_yes_before_positional(self):
        """只有 target 之前的 --yes/-y 才算广播确认。"""
        self.assertTrue(_has_yes_before_positional(["cmd", "--yes", "all", "yum", "-y"]))
        self.assertTrue(_has_yes_before_positional(["cmd", "-y", "all"]))
        self.assertTrue(_has_yes_before_positional(["cmd", "k=v", "--yes", "all"]))
        self.assertFalse(_has_yes_before_positional(["cmd", "all", "yum", "-y"]))
        self.assertFalse(_has_yes_before_positional(["cmd", "all", "echo", "--yes"]))
        self.assertFalse(_has_yes_before_positional([]))
        self.assertFalse(_has_yes_before_positional(["cmd"]))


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
        # cfg 侧 -l 闸与 cmd 同口径，必须在 playbook 里也有广播 limit 判定。
        self.assertIn("_limit_broadcast", text)
        self.assertIn("广播 limit 校验", text)
        # 洞 1：可解析校验必须用 query()（lookup|list 会把字符串拆成单字符）；
        # 洞 2：`~regex` 正则主机模式必须按广播拦截。
        self.assertIn("目标可解析校验", text)
        self.assertIn("inventory_hostnames", text)
        self.assertIn("~", text)

    def test_remote_command_has_broadcast_guard(self):
        text = self._text("remote_command.yml")
        self.assertIn("_xhm_allow_broadcast", text)
        self.assertIn("_target_broadcast", text)
        self.assertIn("_limit_broadcast", text)
        # 旧实现只拦字面量 all/*/空串，必须已被广播判定取代。
        self.assertNotIn("not in ['all', '*', '']", text)
        # cmd 的闸也必须在必执行的前置 play 里（主 play 匹配不到主机时会整体
        # 跳过），并含目标可解析校验（query 而非 lookup）。
        self.assertIn("远程命令执行前置校验", text)
        self.assertIn("目标可解析校验", text)
        self.assertIn("inventory_hostnames", text)


@unittest.skipUnless(ANSIBLE_PLAYBOOK, "ansible-playbook 不可用")
class PlaybookSemanticBroadcastTest(unittest.TestCase):
    """真实执行 playbook assert（临时 inventory + ansible_connection=local）。

    ``--syntax-check`` 不执行任务，验证不到 assert 语义；这里用两台 local
    主机跑真实 assert，覆盖 all / jar* / all,web1 被拦与显式放行，cfg
    的 -l 广播 limit、target 匹配不到主机、拼错 target 与 ``~regex``
    正则主机模式，以及 cmd 的对应路径。
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="xhm_pb_guard_")
        self.addCleanup(shutil.rmtree, self.tmpdir, True)
        self.inventory = os.path.join(self.tmpdir, "hosts.ini")
        with open(self.inventory, "w", encoding="utf-8") as handle:
            # jar_a 组用来覆盖「组名 target 能解析到主机」的正常路径。
            handle.write(
                "[all]\njara1 ansible_connection=local\njara2 ansible_connection=local\n"
                "web1 ansible_connection=local\n"
                "[jar_a]\njara1\njara2\n"
            )
        self.empty_inventory = os.path.join(self.tmpdir, "empty.ini")
        with open(self.empty_inventory, "w", encoding="utf-8"):
            pass

    def _run(self, playbook, extra, extra_args=(), inventory=None):
        # 去掉 PYTHONWARNINGS：coverage job 把它设为 error，而 ansible 依赖
        # 自身会发 CryptographyDeprecationWarning，不能因此误判 playbook 失败。
        env = {key: value for key, value in os.environ.items() if key != "PYTHONWARNINGS"}
        cmd = [
            ANSIBLE_PLAYBOOK,
            "-i",
            inventory or self.inventory,
            os.path.join(_PLAYBOOK_DIR, playbook),
            "-e",
            json.dumps(extra, ensure_ascii=False),
            *extra_args,
        ]
        return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)

    def test_remote_command_broadcast_targets_rejected(self):
        for target in ("all", "jar*", "all,web1"):
            proc = self._run("remote_command.yml", {"target": target, "cmd": "true"})
            self.assertEqual(proc.returncode, 2, (target, proc.stdout[-1000:]))
            self.assertIn("广播", proc.stdout, target)

    def test_remote_command_allow_flag_permits_broadcast(self):
        proc = self._run(
            "remote_command.yml",
            {"target": "all", "cmd": "true", "_xhm_allow_broadcast": "true"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])

    def test_remote_command_normal_target_runs(self):
        proc = self._run("remote_command.yml", {"target": "jara1", "cmd": "true"})
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])

    def test_remote_command_broadcast_limit_rejected(self):
        """`-l all` 不再因 ansible_limit is defined 免检。"""
        for extra in ({"target": "all", "cmd": "true"}, {"target": "jara1", "cmd": "true"}):
            proc = self._run("remote_command.yml", extra, ("--limit", "all"))
            self.assertEqual(proc.returncode, 2, (extra, proc.stdout[-1000:]))
            self.assertIn("广播", proc.stdout)

    def test_remote_command_separator_only_limit_rejected(self):
        """`-l ','` / `-l ' , '` 切不出非空 token，仍会被 Ansible 当广播模式。"""
        for limit in (",", " , ", ", ,", ": :", ",, ,,"):
            proc = self._run("remote_command.yml", {"cmd": "true"}, ("--limit", limit))
            self.assertEqual(proc.returncode, 2, (limit, proc.stdout[-1000:]))
            self.assertIn("limit", proc.stdout, limit)
            self.assertIn("广播", proc.stdout, limit)
            self.assertNotIn("PLAY [远程命令执行]", proc.stdout, limit)

    def test_remote_config_broadcast_targets_rejected_and_allowed(self):
        base = {"config_path": "/app/x.conf", "config_line": "a=b"}
        for target in ("all", "jar*", "all,web1"):
            proc = self._run("remote_config.yml", {**base, "target": target})
            self.assertEqual(proc.returncode, 2, (target, proc.stdout[-1000:]))
            self.assertIn("广播", proc.stdout, target)
        proc = self._run(
            "remote_config.yml",
            {**base, "target": "all", "_xhm_allow_broadcast": "true"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])

    # --- cfg 侧 -l 闸（与 remote_command.yml 同口径）----
    def test_remote_config_broadcast_limit_rejected(self):
        base = {"target": "jara1", "config_path": "/app/x.conf", "config_line": "a=b"}
        # all / 通配符 limit 都是一次圈定全部主机；jara? 命中 jara1，
        # 用来覆盖「通配符但确实匹配到主机」的形态（jar? 在清单里零命中，
        # Ansible 会在渲染 play 前自己以非 0 退出，走不到 playbook 的闸）。
        for limit in ("all", "jar*", "*", "jara?"):
            proc = self._run("remote_config.yml", base, ("--limit", limit))
            self.assertEqual(proc.returncode, 2, (limit, proc.stdout[-1000:]))
            self.assertIn("广播", proc.stdout, limit)
            self.assertIn("limit", proc.stdout, limit)

    def test_remote_config_separator_only_limit_rejected(self):
        base = {"target": "jara1", "config_path": "/app/x.conf", "config_line": "a=b"}
        for limit in (",", " , ", ", ,", ": :", ",, ,,"):
            proc = self._run("remote_config.yml", base, ("--limit", limit))
            self.assertEqual(proc.returncode, 2, (limit, proc.stdout[-1000:]))
            self.assertIn("广播", proc.stdout, limit)
            self.assertIn("limit", proc.stdout, limit)
            self.assertNotIn("PLAY [远程主机配置文件修改", proc.stdout, limit)

    def test_remote_config_allow_flag_permits_broadcast_limit(self):
        proc = self._run(
            "remote_config.yml",
            {
                "target": "jara1",
                "config_path": "/app/x.conf",
                "config_line": "a=b",
                "_xhm_allow_broadcast": "true",
            },
            ("--limit", "all"),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])

    def test_remote_config_normal_limit_runs(self):
        base = {"target": "jara1", "config_path": "/app/x.conf", "config_line": "a=b"}
        for limit in ("jara1", "jara1,jara2"):
            proc = self._run("remote_config.yml", base, ("--limit", limit))
            self.assertEqual(proc.returncode, 0, (limit, proc.stdout[-2000:]))

    def test_remote_config_unmatched_target_still_guarded(self):
        """target=jarz* 匹配不到任何主机：闸必须在主 play 之前执行（rc=2）。"""
        proc = self._run(
            "remote_config.yml",
            {"target": "jarz*", "config_path": "/app/x.conf", "config_line": "a=b"},
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-1000:])
        self.assertIn("广播", proc.stdout)
        self.assertNotIn("skipping: no hosts matched", proc.stdout)

    def test_remote_config_missing_target_rejected(self):
        """target 完全缺失：必须明确报错，不能退化成空目标/全部主机。"""
        proc = self._run(
            "remote_config.yml",
            {"config_path": "/app/x.conf", "config_line": "a=b"},
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-1000:])
        self.assertIn("target", proc.stdout)
        self.assertIn("广播", proc.stdout)

    def test_remote_config_normal_target_runs(self):
        proc = self._run(
            "remote_config.yml",
            {"target": "jara1", "config_path": "/app/x.conf", "config_line": "a=b"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])

    def test_remote_config_typo_target_rejected(self):
        """拼错的非通配符 target（jarz）：解析不到主机必须 rc=2，不能静默。"""
        proc = self._run(
            "remote_config.yml",
            {"target": "jarz", "config_path": "/app/x.conf", "config_line": "a=b"},
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-1000:])
        self.assertIn("解析不到可执行主机", proc.stdout)
        self.assertNotIn("skipping: no hosts matched", proc.stdout)

    def test_remote_config_group_target_runs(self):
        proc = self._run(
            "remote_config.yml",
            {"target": "jar_a", "config_path": "/app/x.conf", "config_line": "a=b"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])

    def test_remote_config_regex_target_and_limit_rejected(self):
        """``~regex`` 是 Ansible 合法多主机模式，必须与通配符同口径拦截。"""
        base = {"target": "jara1", "config_path": "/app/x.conf", "config_line": "a=b"}
        proc = self._run("remote_config.yml", {**base, "target": "~."})
        self.assertEqual(proc.returncode, 2, proc.stdout[-1000:])
        self.assertIn("广播", proc.stdout)
        for limit in ("~.", "~^jara"):
            proc = self._run("remote_config.yml", base, ("--limit", limit))
            self.assertEqual(proc.returncode, 2, (limit, proc.stdout[-1000:]))
            self.assertIn("广播", proc.stdout, limit)

    def test_remote_command_typo_and_regex_target_rejected(self):
        proc = self._run("remote_command.yml", {"target": "jarz", "cmd": "true"})
        self.assertEqual(proc.returncode, 2, proc.stdout[-1000:])
        self.assertIn("解析不到可执行主机", proc.stdout)
        self.assertNotIn("skipping: no hosts matched", proc.stdout)
        proc = self._run("remote_command.yml", {"target": "~.", "cmd": "true"})
        self.assertEqual(proc.returncode, 2, proc.stdout[-1000:])
        self.assertIn("广播", proc.stdout)

    def test_remote_command_regex_limit_rejected(self):
        proc = self._run(
            "remote_command.yml", {"target": "jara1", "cmd": "true"}, ("--limit", "~.")
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-1000:])
        self.assertIn("广播", proc.stdout)

    def test_remote_command_limit_without_target_executes(self):
        """target 缺省 + -l 是 cmd 的合法用法，且必须真的在 limit 主机上执行。"""
        proc = self._run("remote_command.yml", {"cmd": "echo limit-executed"}, ("--limit", "jara1"))
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertNotIn("skipping: no hosts matched", proc.stdout)
        self.assertIn("limit-executed", proc.stdout)
        recap = proc.stdout.split("PLAY RECAP", 1)[-1]
        self.assertRegex(recap, r"jara1\s*:\s*ok=\d+")

    # --- 清单为空 / target 与 -l 不相交（still-silent 边界）----
    def test_remote_command_empty_inventory_rejected(self):
        """空清单下 preflight 仍须执行并拒绝，不能 skipping + rc=0。"""
        proc = self._run(
            "remote_command.yml",
            {"target": "all", "cmd": "true"},
            inventory=self.empty_inventory,
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-2000:])
        self.assertIn("清单里没有任何主机", proc.stdout)
        self.assertNotIn("skipping: no hosts matched", proc.stdout)

    def test_remote_config_empty_inventory_rejected(self):
        proc = self._run(
            "remote_config.yml",
            {"target": "all", "config_path": "/app/x.conf", "config_line": "a=b"},
            inventory=self.empty_inventory,
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-2000:])
        self.assertIn("清单里没有任何主机", proc.stdout)
        self.assertNotIn("skipping: no hosts matched", proc.stdout)

    def test_remote_config_empty_inventory_allow_flag_still_rejected(self):
        """放行标志不能绕过清单非空校验。"""
        proc = self._run(
            "remote_config.yml",
            {
                "target": "all",
                "config_path": "/app/x.conf",
                "config_line": "a=b",
                "_xhm_allow_broadcast": "true",
            },
            inventory=self.empty_inventory,
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-2000:])
        self.assertIn("清单里没有任何主机", proc.stdout)
        self.assertNotIn("skipping: no hosts matched", proc.stdout)

    def test_remote_command_disjoint_target_and_limit_rejected(self):
        """target 可解析但被 -l 完全排除：主 play 会空跑，闸必须拒绝。"""
        proc = self._run(
            "remote_command.yml",
            {"target": "web1", "cmd": "true"},
            ("--limit", "jara1"),
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-2000:])
        self.assertIn("可执行主机", proc.stdout)
        self.assertNotIn("skipping: no hosts matched", proc.stdout)

    def test_remote_config_disjoint_target_and_limit_rejected(self):
        proc = self._run(
            "remote_config.yml",
            {"target": "web1", "config_path": "/app/x.conf", "config_line": "a=b"},
            ("--limit", "jara1"),
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-2000:])
        self.assertIn("可执行主机", proc.stdout)
        self.assertNotIn("skipping: no hosts matched", proc.stdout)

    def test_remote_command_overlapping_target_and_limit_runs(self):
        """target 与 -l 有交集时放行，且必须真的在交集主机上执行。"""
        proc = self._run(
            "remote_command.yml",
            {"target": "jar_a", "cmd": "echo overlap-executed"},
            ("--limit", "jara1"),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertNotIn("skipping: no hosts matched", proc.stdout)
        self.assertIn("overlap-executed", proc.stdout)
        self.assertIn("主机: jara1", proc.stdout)
        recap = proc.stdout.split("PLAY RECAP", 1)[-1]
        self.assertRegex(recap, r"jara1\s*:\s*ok=\d+")
        self.assertNotRegex(recap, r"web1\s*:")

    # --- target 列表 / `!` 排除段局部拼错必须拒绝（不能静默忽略）----
    def test_remote_command_partial_typo_in_target_list_rejected(self):
        """jara1,jarz：jarz 解析不到主机不能只打 warning 后静默执行。"""
        proc = self._run("remote_command.yml", {"target": "jara1,jarz", "cmd": "true"})
        self.assertEqual(proc.returncode, 2, proc.stdout[-2000:])
        self.assertIn("target 中的 jarz", proc.stdout)
        self.assertNotIn("skipping: no hosts matched", proc.stdout)

    def test_remote_config_partial_typo_in_target_list_rejected(self):
        proc = self._run(
            "remote_config.yml",
            {
                "target": "jara1,jarz",
                "config_path": "/app/x.conf",
                "config_line": "a=b",
            },
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-2000:])
        self.assertIn("target 中的 jarz", proc.stdout)
        self.assertNotIn("skipping: no hosts matched", proc.stdout)

    def test_remote_command_typo_in_exclusion_rejected(self):
        """!jarz 拼错会静默扩大执行范围，必须拒绝。"""
        proc = self._run("remote_command.yml", {"target": "web1,!jarz", "cmd": "true"})
        self.assertEqual(proc.returncode, 2, proc.stdout[-2000:])
        self.assertIn("target 中的 jarz", proc.stdout)

    def test_remote_command_exclusion_only_target_rejected_unless_allow_flag(self):
        """``!jara1`` 以全集为基数是广播：无放行拒绝；带 _xhm_allow_broadcast 才跑。"""
        proc = self._run(
            "remote_command.yml",
            {"target": "!jara1", "cmd": "echo exclusion-executed"},
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-2000:])
        self.assertIn("广播", proc.stdout)
        self.assertNotIn("PLAY [远程命令执行]", proc.stdout)
        self.assertNotIn("exclusion-executed", proc.stdout)
        proc = self._run(
            "remote_command.yml",
            {
                "target": "!jara1",
                "cmd": "echo exclusion-executed",
                "_xhm_allow_broadcast": "true",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertNotIn("skipping: no hosts matched", proc.stdout)
        self.assertIn("主机: jara2", proc.stdout)
        self.assertIn("主机: web1", proc.stdout)
        self.assertNotIn("主机: jara1", proc.stdout)
        # preflight play（hosts: all:localhost）本身会在 jara1 上记 ok，
        # 故只断言主 play：jara1 不出现、jara2/web1 真的执行了命令。
        main_play = proc.stdout.split("PLAY [远程命令执行]", 1)[1]
        self.assertIn("ok: [jara2]", main_play)
        self.assertIn("ok: [web1]", main_play)
        self.assertNotIn("[jara1]", main_play)
        recap = proc.stdout.split("PLAY RECAP", 1)[-1]
        self.assertRegex(recap, r"jara1\s*:\s*ok=\d+\s+changed=0\b")
        self.assertRegex(recap, r"jara2\s*:\s*ok=\d+\s+changed=1\b")
        self.assertRegex(recap, r"web1\s*:\s*ok=\d+\s+changed=1\b")

    def test_remote_command_valid_target_list_runs(self):
        """jara1,jara2 每段都可解析，必须两台都真执行。"""
        proc = self._run(
            "remote_command.yml",
            {"target": "jara1,jara2", "cmd": "echo list-executed"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertNotIn("skipping: no hosts matched", proc.stdout)
        self.assertIn("主机: jara1", proc.stdout)
        self.assertIn("主机: jara2", proc.stdout)
        recap = proc.stdout.split("PLAY RECAP", 1)[-1]
        self.assertRegex(recap, r"jara1\s*:\s*ok=\d+")
        self.assertRegex(recap, r"jara2\s*:\s*ok=\d+")

    # --- 纯分隔符 target：不得退化成广播执行 ---
    def test_legal_target_forms_not_killed_by_separator_guard(self):
        """纯分隔符闸不能误杀合法用法：普通列表、组名、排除段与放行的广播。"""
        for target in ("jara1", "jara1,jara2", "jar_a", "web1,!jara1"):
            proc = self._run("remote_command.yml", {"target": target, "cmd": "true"})
            self.assertEqual(proc.returncode, 0, (target, proc.stdout[-1000:]))
            self.assertNotIn("只包含分隔符", proc.stdout, target)
        # all:!web1 仍是广播写法：无放行拒绝，带显式放行才在 jara1/jara2 执行。
        proc = self._run("remote_command.yml", {"target": "all:!web1", "cmd": "true"})
        self.assertEqual(proc.returncode, 2, proc.stdout[-1000:])
        self.assertIn("广播", proc.stdout)
        proc = self._run(
            "remote_command.yml",
            {"target": "all:!web1", "cmd": "true", "_xhm_allow_broadcast": "true"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertIn("主机: jara1", proc.stdout)
        self.assertIn("主机: jara2", proc.stdout)
        main_play = proc.stdout.split("PLAY [远程命令执行]", 1)[1]
        self.assertNotIn("[web1]", main_play)

    def test_remote_command_separator_only_target_rejected(self):
        """分隔符/空白 target（含夹空白 ", ," / ": :"）切不出非空 token：必须 rc=2。"""
        for target in (",", ":", ",,", " , ", ", ,", ": :", ",, ,,", " ,\t, "):
            proc = self._run("remote_command.yml", {"target": target, "cmd": "true"})
            self.assertEqual(proc.returncode, 2, (target, proc.stdout[-1000:]))
            self.assertIn("只包含分隔符", proc.stdout, target)
            self.assertNotIn("skipping: no hosts matched", proc.stdout, target)
            # 主 play 不能执行（preflight 自身的 RECAP 会有 failed=1）。
            self.assertNotIn("PLAY [远程命令执行]", proc.stdout, target)

    def test_remote_config_separator_only_target_rejected(self):
        for target in (",", ":", ",,", " , ", ", ,", ": :", ",, ,,", " ,\t, "):
            proc = self._run(
                "remote_config.yml",
                {"target": target, "config_path": "/app/x.conf", "config_line": "a=b"},
            )
            self.assertEqual(proc.returncode, 2, (target, proc.stdout[-1000:]))
            self.assertIn("只包含分隔符", proc.stdout, target)
            self.assertNotIn("skipping: no hosts matched", proc.stdout, target)
            self.assertNotIn("PLAY [远程主机配置文件修改", proc.stdout, target)

    def test_separator_only_target_not_bypassed_by_allow_flag(self):
        """纯分隔符不是合法主机模式，即使显式放行标记也必须拒绝。"""
        for playbook, base, main_play in (
            ("remote_command.yml", {"cmd": "true"}, "PLAY [远程命令执行]"),
            (
                "remote_config.yml",
                {"config_path": "/app/x.conf", "config_line": "a=b"},
                "PLAY [远程主机配置文件修改",
            ),
        ):
            for target in (",", " , ", ", ,", ": :"):
                proc = self._run(
                    playbook,
                    {**base, "target": target, "_xhm_allow_broadcast": "true"},
                )
                self.assertEqual(proc.returncode, 2, (playbook, target, proc.stdout[-1000:]))
                self.assertIn("只包含分隔符", proc.stdout, target)
                self.assertNotIn(main_play, proc.stdout, target)


if __name__ == "__main__":
    unittest.main(verbosity=2)
