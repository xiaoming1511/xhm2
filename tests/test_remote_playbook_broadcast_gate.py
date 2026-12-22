# -*- coding: utf-8 -*-
"""playbook 侧广播闸与 CLI 口径对齐回归测试。

三类缺陷：

1. ``remote_command.yml`` / ``remote_config.yml`` 的 ``_target_broadcast`` /
   ``_limit_broadcast`` 只看切分后的 token 主体，漏了「全排除段」：Ansible
   对 ``!web1``、``!web1,!web2``、``&jara1`` 以全集为基数，与 ``all:!web1``
   等价，但 playbook 判定为非法目标而放行。
2. ``remote_clean.yml`` / ``remote_archive.yml`` / ``remote_copy.yml`` 完全
   没有广播闸：``-l all`` / ``target=all`` / ``transfer_to=all`` / ``src_host=all``
   等直接作用于全部主机。
3. CLI 侧 ``_check_target_guard``（clean/archive）与 ``apply_transfer_guard``
   （copy/fetch）在显式 ``--yes`` 确认广播时从不写 ``_xhm_allow_broadcast``，
   与新增的 playbook 闸冲突——合法 ``xhm remote clean all --yes`` 会被误拒。

测试分两层：guard 单元层（放行标记只在确认且未被后续校验拒绝时写入）与
真实 ``ansible-playbook`` 语义层（临时 3 台 local 主机清单，真跑 assert）。
"""

import contextlib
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

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import xhm.remote_cmd as remote_cmd
from common import ansible_ops, inventory_utils
from common.remote_ops import (
    REJECT_REASON_KEY,
    apply_archive_guard,
    apply_clean_guard,
    apply_transfer_guard,
    get_remote_op,
)

_PLAYBOOK_DIR = os.path.join(_ROOT, "ansible", "playbook")


def _ansible_playbook_bin():
    """定位与当前解释器同环境的 ansible-playbook（venv 未激活也能找到）。"""
    candidate = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return shutil.which("ansible-playbook")


ANSIBLE_PLAYBOOK = _ansible_playbook_bin()

#: 全排除 / 交集段写法（Ansible 以全集为基数）与广播 limit。
BROADCAST_TARGETS = (
    "all",
    "*",
    "jar*",
    "~.",
    "!web1",
    "!web1,!web2",
    "!jara1:!web2",
    "&jara1",
    "!nonexistent",
    "!all",
    "all:!web1",
)
BROADCAST_LIMITS = ("all", "jar*", "~.", "!web1", "!web1,!web2", "&jara1", "!nonexistent")
#: 含至少一个普通选中段的合法列表（不得被全排除判定误杀）。
LEGAL_TARGETS = ("jara1", "jara1,jara2", "jar_a", "jar_a,!web1", "jara1,!web2", "web1,!jara1")
LEGAL_LIMITS = ("jara1", "jara1,jara2")


class _FakeInventoryMixin(object):
    """受控调用 guard：清单 3 台、非交互。"""

    _INVENTORY = {
        "hosts": ["jara1", "jara2", "web1", "web2"],
        "hosts_by_group": {
            "jar_a": [{"name": "jara1"}, {"name": "jara2"}],
        },
        "hosts_addr_map": {},
    }

    def _call_guard(self, guard, extra, argv):
        stderr = io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(mock.patch("sys.stdin.isatty", return_value=False))
            stack.enter_context(
                mock.patch(
                    "common.inventory_utils.get_raw_inventory",
                    return_value=self._INVENTORY,
                )
            )
            stack.enter_context(redirect_stderr(stderr))
            rc = guard(extra, argv)
        return rc, stderr.getvalue()


class GuardAllowFlagTest(_FakeInventoryMixin, unittest.TestCase):
    """CLI guard 在「显式确认广播」后必须写 _xhm_allow_broadcast=true。"""

    def test_clean_guard_writes_allow_flag_on_confirmed_broadcast(self):
        for target in ("all", "!web1", "!web1,!web2", "&jara1", "~."):
            with self.subTest(target=target):
                extra = {"target": target, "clean_path": "/tmp/x"}
                rc, stderr = self._call_guard(
                    apply_clean_guard,
                    extra,
                    ["clean", "--yes", target, "/tmp/x"],
                )
                self.assertIsNone(rc, stderr)
                self.assertEqual(extra["_xhm_allow_broadcast"], "true")
                self.assertEqual(extra["confirm"], "true")

    def test_clean_guard_no_allow_flag_without_yes_or_for_normal_target(self):
        extra = {"target": "!web1", "clean_path": "/tmp/x"}
        rc, _stderr = self._call_guard(apply_clean_guard, extra, ["clean", "!web1", "/tmp/x"])
        self.assertEqual(rc, 2)
        self.assertNotIn("_xhm_allow_broadcast", extra)
        extra = {"target": "jar_a", "clean_path": "/tmp/x"}
        rc, _stderr = self._call_guard(
            apply_clean_guard, extra, ["clean", "--yes", "jar_a", "/tmp/x"]
        )
        self.assertIsNone(rc)
        self.assertNotIn("_xhm_allow_broadcast", extra)

    def test_archive_guard_writes_allow_flag_on_confirmed_target_broadcast(self):
        for target in ("all", "!web1", "!web1,!web2", "&jara1", "~."):
            for remove_source in ("false", "true"):
                with self.subTest(target=target, remove_source=remove_source):
                    extra = {
                        "target": target,
                        "src": "/tmp/old",
                        "dest": "/tmp/old.tar.gz",
                        "remove_source": remove_source,
                    }
                    rc, stderr = self._call_guard(
                        apply_archive_guard,
                        extra,
                        [
                            "archive",
                            "--yes",
                            target,
                            "/tmp/old",
                            "/tmp/old.tar.gz",
                            "remove_source={}".format(remove_source),
                        ],
                    )
                    self.assertIsNone(rc, stderr)
                    self.assertEqual(extra["_xhm_allow_broadcast"], "true")

    def test_archive_guard_writes_allow_flag_on_confirmed_transfer_to_broadcast(self):
        extra = {
            "target": "jara1",
            "src": "/tmp/old",
            "dest": "/tmp/old.tar.gz",
            "transfer_to": "!web1",
            "transfer_dest": "/tmp/recv/",
        }
        rc, stderr = self._call_guard(
            apply_archive_guard,
            extra,
            [
                "archive",
                "--yes",
                "jara1",
                "/tmp/old",
                "/tmp/old.tar.gz",
                "transfer_to=!web1",
                "transfer_dest=/tmp/recv/",
            ],
        )
        self.assertIsNone(rc, stderr)
        self.assertEqual(extra["_xhm_allow_broadcast"], "true")

        extra = {
            "target": "jara1",
            "src": "/tmp/old",
            "dest": "/tmp/old.tar.gz",
            "transfer_to": "!web1",
            "transfer_dest": "/tmp/recv/",
        }
        rc, _stderr = self._call_guard(
            apply_archive_guard,
            extra,
            [
                "archive",
                "jara1",
                "/tmp/old",
                "/tmp/old.tar.gz",
                "transfer_to=!web1",
                "transfer_dest=/tmp/recv/",
            ],
        )
        self.assertEqual(rc, 2)
        self.assertNotIn("_xhm_allow_broadcast", extra)

    def test_archive_rejection_restores_preset_allow_flag(self):
        """调用方预置的 _xhm_allow_broadcast 在校验拒绝后必须还原为原值。"""
        cases = (
            {
                "target": "jara1",
                "argv": [
                    "archive",
                    "jara1",
                    "/tmp/old",
                    "/tmp/old.tar.gz",
                    "transfer_to=jara2",
                    "transfer_dest=/etc/",
                ],
            },
            {
                # 广播目标 + --yes：_check_target_guard 会先把标记改成 "true"，
                # 拒绝时仍须还原成调用方预置的原值，而不是删除或残留 "true"。
                "target": "all",
                "argv": [
                    "archive",
                    "--yes",
                    "all",
                    "/tmp/old",
                    "/tmp/old.tar.gz",
                    "transfer_to=jara2",
                    "transfer_dest=/etc/",
                ],
            },
        )
        for case in cases:
            with self.subTest(target=case["target"]):
                extra = {
                    "target": case["target"],
                    "src": "/tmp/old",
                    "dest": "/tmp/old.tar.gz",
                    "remove_source": "false",
                    "transfer_to": "jara2",
                    "transfer_dest": "/etc/",
                    "_xhm_allow_broadcast": "preset",
                }
                rc, stderr = self._call_guard(apply_archive_guard, extra, case["argv"])
                self.assertEqual(rc, 2)
                self.assertIn(REJECT_REASON_KEY, extra)
                self.assertIn("系统目录", stderr)
                self.assertEqual(extra["_xhm_allow_broadcast"], "preset")

    def test_archive_guard_writes_allow_flag_on_remove_source_transfer_broadcast(self):
        """删源路径（remove_source=true）确认通过后同样要写广播放行标记。"""
        extra = {
            "target": "jara1",
            "src": "/tmp/old",
            "dest": "/tmp/old.tar.gz",
            "remove_source": "true",
            "transfer_to": "all",
            "transfer_dest": "/tmp/recv/",
        }
        rc, stderr = self._call_guard(
            apply_archive_guard,
            extra,
            [
                "archive",
                "--yes",
                "jara1",
                "/tmp/old",
                "/tmp/old.tar.gz",
                "remove_source=true",
                "transfer_to=all",
                "transfer_dest=/tmp/recv/",
            ],
        )
        self.assertIsNone(rc, stderr)
        self.assertEqual(extra["_xhm_allow_broadcast"], "true")
        self.assertEqual(extra["confirm"], "true")

    def test_transfer_guard_writes_allow_flag_on_confirmed_broadcast(self):
        cases = (
            ({"src_host": "all", "dest_host": "jara2"}, "copy"),
            ({"src_host": "jara1", "dest_host": "all"}, "copy"),
            ({"src_host": "!web1", "dest_host": "jara2"}, "copy"),
            ({"src_host": "jara1", "dest_host": "&web1"}, "copy"),
            ({"src_host": "all", "dest_host": "localhost"}, "fetch"),
        )
        for hosts, op in cases:
            with self.subTest(hosts=hosts, op=op):
                extra = {
                    **hosts,
                    "src_path": "/tmp/a",
                    "dest_path": "/tmp/b/",
                }
                argv = [
                    "copy",
                    "--yes",
                    hosts["src_host"],
                    "/tmp/a",
                    hosts.get("dest_host", ""),
                    "/tmp/b/",
                ]
                if op == "fetch":
                    argv = ["fetch", "--yes", hosts["src_host"], "/tmp/a", "/tmp/b/"]
                    extra = {"src_host": hosts["src_host"], "dest_path": "/tmp/b/"}
                rc, stderr = self._call_guard(apply_transfer_guard, extra, argv)
                self.assertIsNone(rc, stderr)
                self.assertEqual(extra["_xhm_allow_broadcast"], "true")

    def test_transfer_guard_no_flag_on_normal_hosts_or_rejection(self):
        for hosts in (
            {"src_host": "jara1", "dest_host": "jara2"},
            {"src_host": "jar_a", "dest_host": "localhost"},
        ):
            extra = {**hosts, "src_path": "/tmp/a", "dest_path": "/tmp/b/"}
            rc, _stderr = self._call_guard(
                apply_transfer_guard,
                extra,
                ["copy", "--yes", hosts["src_host"], "/tmp/a", hosts["dest_host"], "/tmp/b/"],
            )
            self.assertIsNone(rc)
            self.assertNotIn("_xhm_allow_broadcast", extra)
        # 广播但无 --yes：拒绝且不写放行标记。
        extra = {
            "src_host": "all",
            "dest_host": "jara2",
            "src_path": "/tmp/a",
            "dest_path": "/tmp/b/",
        }
        rc, _stderr = self._call_guard(
            apply_transfer_guard,
            extra,
            ["copy", "all", "/tmp/a", "jara2", "/tmp/b/"],
        )
        self.assertEqual(rc, 2)
        self.assertNotIn("_xhm_allow_broadcast", extra)

    def test_rejected_archive_does_not_leak_allow_flag(self):
        """广播确认后又被系统路径校验拒绝：放行标记不能残留。"""
        extra = {
            "target": "all",
            "src": "/tmp/old",
            "dest": "/etc/out.tar.gz",
            "remove_source": "false",
        }
        rc, stderr = self._call_guard(
            apply_archive_guard,
            extra,
            ["archive", "--yes", "all", "/tmp/old", "/etc/out.tar.gz"],
        )
        self.assertEqual(rc, 2)
        self.assertIn(REJECT_REASON_KEY, extra)
        self.assertIn("系统目录", stderr)
        self.assertNotIn("_xhm_allow_broadcast", extra)

    def test_transfer_rejection_does_not_leak_allow_flag(self):
        extra = {
            "src_host": "all",
            "dest_host": "jara2",
            "src_path": "/tmp/a",
            "dest_path": "/etc/",
        }
        rc, stderr = self._call_guard(
            apply_transfer_guard,
            extra,
            ["copy", "--yes", "all", "/tmp/a", "jara2", "/etc/"],
        )
        self.assertEqual(rc, 2)
        self.assertIn("系统目录", stderr)
        self.assertNotIn("_xhm_allow_broadcast", extra)

    def test_cli_run_writes_allow_flag_into_playbook_extra_vars(self):
        cases = (
            (["clean", "--yes", "all", "/tmp/x"], "clean", "all"),
            (["archive", "--yes", "all", "/tmp/old", "/tmp/out.tgz"], "archive", "all"),
            (["copy", "--yes", "all", "/tmp/a", "jara2", "/tmp/out/"], "copy", "all"),
        )
        for argv, _op, _target in cases:
            with self.subTest(argv=argv):
                stderr = io.StringIO()
                with ExitStack() as stack:
                    run_mock = stack.enter_context(
                        mock.patch.object(remote_cmd, "_run_playbook", return_value=0)
                    )
                    stack.enter_context(mock.patch.object(remote_cmd, "_audit_remote"))
                    stack.enter_context(
                        mock.patch(
                            "common.host_target.normalize_host_token",
                            side_effect=lambda token: token,
                        )
                    )
                    stack.enter_context(
                        mock.patch(
                            "common.inventory_utils.get_raw_inventory",
                            return_value=self._INVENTORY,
                        )
                    )
                    stack.enter_context(mock.patch("sys.stdin.isatty", return_value=False))
                    stack.enter_context(redirect_stderr(stderr))
                    rc = remote_cmd.run(list(argv))
                self.assertEqual(rc, 0, stderr.getvalue())
                extra = run_mock.call_args.args[1]
                self.assertEqual(extra["_xhm_allow_broadcast"], "true")

    def test_ops_guards_registered(self):
        self.assertIs(get_remote_op("clean").guard, apply_clean_guard)
        self.assertIs(get_remote_op("archive").guard, apply_archive_guard)
        self.assertIs(get_remote_op("copy").guard, apply_transfer_guard)
        self.assertIs(get_remote_op("fetch").guard, apply_transfer_guard)


@unittest.skipUnless(ANSIBLE_PLAYBOOK, "ansible-playbook 不可用")
class PlaybookBroadcastSemanticTest(unittest.TestCase):
    """真实执行 playbook 的广播闸与合法对偶用例（3 台 local 主机清单）。"""

    def setUp(self):
        # 必须落在 /tmp 下：remote_clean.yml 白名单含 /tmp，而 macOS 默认临时
        # 目录 /var/folders/... 会被安全拦截。
        self.tmpdir = tempfile.mkdtemp(prefix="xhm_pb_bc_", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmpdir, True)
        for host in ("jara1", "jara2", "web1", "web2"):
            self.addCleanup(shutil.rmtree, "/tmp/xhm_archive_transfer/{}".format(host), True)
        self.inventory = os.path.join(self.tmpdir, "hosts.ini")
        with open(self.inventory, "w", encoding="utf-8") as handle:
            handle.write(
                "[all]\n"
                "jara1 ansible_connection=local\n"
                "jara2 ansible_connection=local\n"
                "web1 ansible_connection=local\n"
                "web2 ansible_connection=local\n"
                "[jar_a]\n"
                "jara1\n"
                "jara2\n"
            )

    def _run(self, playbook, extra, extra_args=()):
        # 去掉 PYTHONWARNINGS：coverage job 把它设为 error，而 ansible 依赖
        # 自身会发 CryptographyDeprecationWarning，不能因此误判 playbook 失败。
        env = {key: value for key, value in os.environ.items() if key != "PYTHONWARNINGS"}
        cmd = [
            ANSIBLE_PLAYBOOK,
            "-i",
            self.inventory,
            os.path.join(_PLAYBOOK_DIR, playbook),
            "-e",
            json.dumps(extra, ensure_ascii=False),
            *extra_args,
        ]
        return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)

    def _make_file(self, relative, content="x"):
        path = os.path.join(self.tmpdir, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    # --- cmd / cfg：全排除段与广播 limit --------------------------------
    def test_cmd_and_cfg_exclusion_only_targets_rejected(self):
        for target in ("!web1", "!web1,!web2", "&jara1", "!nonexistent"):
            with self.subTest(playbook="cmd", target=target):
                proc = self._run(
                    "remote_command.yml",
                    {"target": target, "cmd": "echo SHOULD_NOT_RUN"},
                )
                self.assertEqual(proc.returncode, 2, (target, proc.stdout[-1500:]))
                self.assertIn("广播", proc.stdout)
                self.assertNotIn("SHOULD_NOT_RUN", proc.stdout)
                self.assertNotIn("PLAY [远程命令执行]", proc.stdout)
            with self.subTest(playbook="cfg", target=target):
                proc = self._run(
                    "remote_config.yml",
                    {"target": target, "config_path": "/app/x.conf", "config_line": "a=b"},
                )
                self.assertEqual(proc.returncode, 2, (target, proc.stdout[-1500:]))
                self.assertIn("广播", proc.stdout)
                self.assertNotIn("PLAY [远程主机配置文件修改", proc.stdout)

    def test_cmd_and_cfg_exclusion_only_limits_rejected(self):
        for limit in ("!web1", "!web1,!web2", "&jara1", "!nonexistent"):
            with self.subTest(playbook="cmd", limit=limit):
                proc = self._run(
                    "remote_command.yml",
                    {"cmd": "echo SHOULD_NOT_RUN"},
                    ("--limit", limit),
                )
                self.assertEqual(proc.returncode, 2, (limit, proc.stdout[-1500:]))
                self.assertIn("广播", proc.stdout)
                self.assertNotIn("SHOULD_NOT_RUN", proc.stdout)
                self.assertNotIn("PLAY [远程命令执行]", proc.stdout)
            with self.subTest(playbook="cfg", limit=limit):
                proc = self._run(
                    "remote_config.yml",
                    {"target": "jara1", "config_path": "/app/x.conf", "config_line": "a=b"},
                    ("--limit", limit),
                )
                self.assertEqual(proc.returncode, 2, (limit, proc.stdout[-1500:]))
                self.assertIn("广播", proc.stdout)
                self.assertNotIn("PLAY [远程主机配置文件修改", proc.stdout)

    def test_cmd_exclusion_target_with_allow_flag_runs(self):
        proc = self._run(
            "remote_command.yml",
            {
                "target": "!web1",
                "cmd": "echo EXCLUSION_ALLOWED",
                "_xhm_allow_broadcast": "true",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-1500:])
        main_play = proc.stdout.split("PLAY [远程命令执行]", 1)[1]
        self.assertIn("主机: jara1", main_play)
        self.assertIn("主机: jara2", main_play)
        self.assertNotIn("主机: web1", main_play)
        self.assertIn("EXCLUSION_ALLOWED", main_play)

    def test_cmd_and_cfg_legal_targets_and_limits_run(self):
        for target in LEGAL_TARGETS:
            with self.subTest(playbook="cmd", target=target):
                proc = self._run(
                    "remote_command.yml",
                    {"target": target, "cmd": "echo LEGAL_RAN"},
                )
                self.assertEqual(proc.returncode, 0, (target, proc.stdout[-1500:]))
                self.assertIn("LEGAL_RAN", proc.stdout)
                self.assertNotIn("[安全拦截]", proc.stdout)
            with self.subTest(playbook="cfg", target=target):
                proc = self._run(
                    "remote_config.yml",
                    {"target": target, "config_path": "/app/x.conf", "config_line": "a=b"},
                )
                self.assertEqual(proc.returncode, 0, (target, proc.stdout[-1500:]))
                self.assertNotIn("[安全拦截]", proc.stdout)
        for limit in LEGAL_LIMITS:
            with self.subTest(playbook="cmd", limit=limit):
                proc = self._run(
                    "remote_command.yml",
                    {"cmd": "echo LEGAL_LIMIT_RAN"},
                    ("--limit", limit),
                )
                self.assertEqual(proc.returncode, 0, (limit, proc.stdout[-1500:]))
                self.assertIn("LEGAL_LIMIT_RAN", proc.stdout)
            with self.subTest(playbook="cfg", limit=limit):
                proc = self._run(
                    "remote_config.yml",
                    {"target": "jara1", "config_path": "/app/x.conf", "config_line": "a=b"},
                    ("--limit", limit),
                )
                self.assertEqual(proc.returncode, 0, (limit, proc.stdout[-1500:]))

    def test_cmd_legal_dual_target_jar_a_exclusion_runs_only_selected(self):
        proc = self._run(
            "remote_command.yml",
            {"target": "jara1,!web2", "cmd": "echo DUAL_RAN"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-1500:])
        main_play = proc.stdout.split("PLAY [远程命令执行]", 1)[1]
        self.assertIn("主机: jara1", main_play)
        self.assertIn("DUAL_RAN", main_play)
        self.assertNotIn("主机: jara2", main_play)
        self.assertNotIn("主机: web1", main_play)

    # --- 空白分隔符：Ansible split_host_pattern 把空白也当分隔符 ----------
    def test_whitespace_separated_broadcast_targets_rejected(self):
        """`web1 all` / `jara1 ~.` 等空白并集不得绕过广播闸（fail-open）。"""
        # clean：修复前切出 ['web1 all'] / ['jara1 ~.']，'all' 与段首 ~ 漏网
        for target, name in (("web1 all", "target_web1_all.txt"), ("jara1 ~.", "target_tilde.txt")):
            with self.subTest(playbook="clean", target=target):
                path = self._make_file("clean_ws/{}".format(name))
                proc = self._run(
                    "remote_clean.yml",
                    {"target": target, "clean_path": path, "confirm": "true"},
                )
                self.assertEqual(proc.returncode, 2, (target, proc.stdout[-1500:]))
                self.assertIn("[安全拦截]", proc.stdout)
                self.assertNotIn("[完成]", proc.stdout)
                self.assertTrue(
                    os.path.exists(path), "target={!r} 绕过广播闸删除了文件".format(target)
                )

        # command：target='web1 all' 与 target='jara1 ~.'
        for target in ("web1 all", "jara1 ~."):
            with self.subTest(playbook="cmd", target=target):
                proc = self._run(
                    "remote_command.yml",
                    {"target": target, "cmd": "echo SHOULD_NOT_RUN"},
                )
                self.assertEqual(proc.returncode, 2, (target, proc.stdout[-1500:]))
                self.assertIn("广播", proc.stdout)
                self.assertNotIn("SHOULD_NOT_RUN", proc.stdout)
                self.assertNotIn("PLAY [远程命令执行]", proc.stdout)

        # command：-l 'web1 all' / -l 'jara1 ~.'（无 target）
        for limit in ("web1 all", "jara1 all", "jara1 ~."):
            with self.subTest(playbook="cmd", limit=limit):
                proc = self._run(
                    "remote_command.yml",
                    {"cmd": "echo SHOULD_NOT_RUN"},
                    ("--limit", limit),
                )
                self.assertEqual(proc.returncode, 2, (limit, proc.stdout[-1500:]))
                self.assertIn("广播", proc.stdout)
                self.assertNotIn("SHOULD_NOT_RUN", proc.stdout)

        # config：target / limit 空白并集
        for extra, extra_args, label in (
            (
                {"target": "web1 all", "config_path": "/app/x.conf", "config_line": "a=b"},
                (),
                "target=web1 all",
            ),
            (
                {"target": "jara1 ~.", "config_path": "/app/x.conf", "config_line": "a=b"},
                (),
                "target=jara1 ~.",
            ),
            (
                {"target": "jara1", "config_path": "/app/x.conf", "config_line": "a=b"},
                ("--limit", "web1 all"),
                "limit=web1 all",
            ),
        ):
            with self.subTest(playbook="cfg", case=label):
                proc = self._run("remote_config.yml", extra, extra_args)
                self.assertEqual(proc.returncode, 2, (label, proc.stdout[-1500:]))
                self.assertIn("广播", proc.stdout)
                self.assertNotIn("PLAY [远程主机配置文件修改", proc.stdout)

        # archive：transfer_to='web1 all' 不得打包推送
        src_dir = os.path.join(self.tmpdir, "archive_ws_src")
        os.makedirs(src_dir, exist_ok=True)
        self._make_file("archive_ws_src/a.txt")
        dest = os.path.join(self.tmpdir, "archive_ws_out.tgz")
        transfer_dest = os.path.join(self.tmpdir, "archive_ws_recv") + "/"
        for transfer_to in ("web1 all", "jara1 ~."):
            with self.subTest(playbook="archive", transfer_to=transfer_to):
                proc = self._run(
                    "remote_archive.yml",
                    {
                        "target": "jara1",
                        "src": src_dir,
                        "dest": dest,
                        "transfer_to": transfer_to,
                        "transfer_dest": transfer_dest,
                    },
                )
                self.assertEqual(proc.returncode, 2, (transfer_to, proc.stdout[-1500:]))
                self.assertIn("[安全拦截]", proc.stdout)
                self.assertIn("广播", proc.stdout)
                self.assertFalse(os.path.exists(dest), transfer_to)

        # copy：src_host / dest_host 空白并集
        src = self._make_file("copy_ws_src/app.jar", "payload")
        dest_root = os.path.join(self.tmpdir, "copy_ws_dest")
        for field, hosts in (
            ("src_host", {"src_host": "web1 all", "dest_host": "jara2"}),
            ("src_host", {"src_host": "jara1 ~.", "dest_host": "jara2"}),
            ("dest_host", {"src_host": "jara1", "dest_host": "web1 all"}),
            ("dest_host", {"src_host": "jara1", "dest_host": "jara1 ~."}),
        ):
            with self.subTest(playbook="copy", field=field, hosts=hosts):
                dest = (
                    os.path.join(dest_root, "{}_".format(field) + str(abs(hash(str(hosts))))) + "/"
                )
                proc = self._run(
                    "remote_copy.yml",
                    {
                        "src": "local",
                        **hosts,
                        "src_path": src,
                        "dest_path": dest,
                    },
                )
                self.assertEqual(proc.returncode, 2, (hosts, proc.stdout[-1500:]))
                self.assertIn("[安全拦截]", proc.stdout)
                self.assertIn("广播", proc.stdout)
                self.assertFalse(os.path.exists(dest), hosts)

    def test_whitespace_legal_union_and_existing_legal_patterns_not_over_rejected(self):
        """补齐空白切分后，合法空白并集与原有合法写法不得被误杀。"""
        # command：target='web1 web2' 是合法空白并集，只跑 web1/web2
        proc = self._run(
            "remote_command.yml",
            {"target": "web1 web2", "cmd": "echo WS_LEGAL_RAN"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-1500:])
        self.assertNotIn("[安全拦截]", proc.stdout)
        self.assertIn("WS_LEGAL_RAN", proc.stdout)
        main_play = proc.stdout.split("PLAY [远程命令执行]", 1)[1]
        self.assertIn("主机: web1", main_play)
        self.assertIn("主机: web2", main_play)
        self.assertNotIn("主机: jara1", main_play)
        self.assertNotIn("主机: jara2", main_play)

        for target in ("jara1", "web1,web2", "web1,!web2", "jar_a,!web1"):
            with self.subTest(playbook="cmd", target=target):
                proc = self._run(
                    "remote_command.yml",
                    {"target": target, "cmd": "echo LEGAL_RAN"},
                )
                self.assertEqual(proc.returncode, 0, (target, proc.stdout[-1500:]))
                self.assertNotIn("[安全拦截]", proc.stdout)
                self.assertIn("LEGAL_RAN", proc.stdout)

        # -l 'jara1' 与 -l 'web1 web2'（合法空白并集）均放行
        for limit in ("jara1", "web1 web2"):
            with self.subTest(playbook="cmd", limit=limit):
                proc = self._run(
                    "remote_command.yml",
                    {"cmd": "echo LEGAL_LIMIT_RAN"},
                    ("--limit", limit),
                )
                self.assertEqual(proc.returncode, 0, (limit, proc.stdout[-1500:]))
                self.assertNotIn("[安全拦截]", proc.stdout)
                self.assertIn("LEGAL_LIMIT_RAN", proc.stdout)

        # clean：合法空白并集 target / -l
        path = self._make_file("clean_ws_legal/union.txt")
        proc = self._run(
            "remote_clean.yml",
            {"target": "web1 web2", "clean_path": path, "confirm": "true"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-1500:])
        self.assertFalse(os.path.exists(path))
        for target in ("jara1", "web1,web2", "web1,!web2", "jar_a,!web1"):
            with self.subTest(playbook="clean", target=target):
                path = self._make_file("clean_ws_legal/{}.txt".format(abs(hash(target))))
                proc = self._run(
                    "remote_clean.yml",
                    {"target": target, "clean_path": path, "confirm": "true"},
                )
                self.assertEqual(proc.returncode, 0, (target, proc.stdout[-1500:]))
                self.assertFalse(os.path.exists(path), target)
        path = self._make_file("clean_ws_legal/limit_host.txt")
        proc = self._run(
            "remote_clean.yml",
            {"clean_path": path, "confirm": "true"},
            ("--limit", "jara1"),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-1500:])
        self.assertFalse(os.path.exists(path))

        # archive：合法空白并集 target
        src_dir = os.path.join(self.tmpdir, "archive_ws_legal_src")
        os.makedirs(src_dir, exist_ok=True)
        self._make_file("archive_ws_legal_src/a.txt")
        dest = os.path.join(self.tmpdir, "archive_ws_legal.tgz")
        proc = self._run(
            "remote_archive.yml",
            {
                "target": "web1 web2",
                "src": src_dir,
                "dest": dest,
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-1500:])
        self.assertNotIn("[安全拦截]", proc.stdout)
        self.assertTrue(os.path.isfile(dest))

        # copy：合法空白并集 src_host
        src = self._make_file("copy_ws_legal_src/app.jar", "payload")
        dest = os.path.join(self.tmpdir, "copy_ws_legal_dest") + "/"
        proc = self._run(
            "remote_copy.yml",
            {
                "src": "local",
                "src_host": "jara1 jara2",
                "dest_host": "jara2",
                "src_path": src,
                "dest_path": dest,
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-1500:])
        self.assertNotIn("[安全拦截]", proc.stdout)
        self.assertTrue(os.path.isfile(os.path.join(dest, "app.jar")))

    # --- `]` 分隔符：Ansible split_host_pattern 也按 `]` 切 -----------------
    def test_bracket_separated_broadcast_targets_rejected(self):
        """`web1]all` / `web1]~.` 等 `]` 并集不得绕过广播闸（fail-open）。"""
        # clean：修复前切出 ['web1]all']，`all` 与段首 `~` 漏网，文件被删
        for target, name in (("web1]all", "target_web1_all.txt"), ("web1]~.", "target_tilde.txt")):
            with self.subTest(playbook="clean", target=target):
                path = self._make_file("clean_br/{}".format(name))
                proc = self._run(
                    "remote_clean.yml",
                    {"target": target, "clean_path": path, "confirm": "true"},
                )
                self.assertEqual(proc.returncode, 2, (target, proc.stdout[-1500:]))
                self.assertIn("[安全拦截]", proc.stdout)
                self.assertNotIn("[完成]", proc.stdout)
                self.assertTrue(
                    os.path.exists(path), "target={!r} 绕过广播闸删除了文件".format(target)
                )

        # clean：无 target + --limit 'web1]all'（limit 漏判也要拦）
        with self.subTest(playbook="clean", limit="web1]all"):
            path = self._make_file("clean_br/limit_web1_all.txt")
            proc = self._run(
                "remote_clean.yml",
                {"clean_path": path, "confirm": "true"},
                ("--limit", "web1]all"),
            )
            self.assertEqual(proc.returncode, 2, proc.stdout[-1500:])
            self.assertIn("[安全拦截]", proc.stdout)
            self.assertNotIn("[完成]", proc.stdout)
            self.assertTrue(os.path.exists(path), "--limit web1]all 绕过广播闸删除了文件")

        # command：target='web1]all'
        with self.subTest(playbook="cmd", target="web1]all"):
            proc = self._run(
                "remote_command.yml",
                {"target": "web1]all", "cmd": "echo SHOULD_NOT_RUN"},
            )
            self.assertEqual(proc.returncode, 2, proc.stdout[-1500:])
            self.assertIn("广播", proc.stdout)
            self.assertNotIn("SHOULD_NOT_RUN", proc.stdout)
            self.assertNotIn("PLAY [远程命令执行]", proc.stdout)

        # command：-l 'web1]all'（无 target）
        with self.subTest(playbook="cmd", limit="web1]all"):
            proc = self._run(
                "remote_command.yml",
                {"cmd": "echo SHOULD_NOT_RUN"},
                ("--limit", "web1]all"),
            )
            self.assertEqual(proc.returncode, 2, proc.stdout[-1500:])
            self.assertIn("广播", proc.stdout)
            self.assertNotIn("SHOULD_NOT_RUN", proc.stdout)
            self.assertNotIn("PLAY [远程命令执行]", proc.stdout)

        # config：target='web1]all'
        with self.subTest(playbook="cfg", target="web1]all"):
            proc = self._run(
                "remote_config.yml",
                {"target": "web1]all", "config_path": "/app/x.conf", "config_line": "a=b"},
            )
            self.assertEqual(proc.returncode, 2, proc.stdout[-1500:])
            self.assertIn("[安全拦截]", proc.stdout)
            self.assertNotIn("PLAY [远程主机配置文件修改", proc.stdout)

        # archive：transfer_to='web1]all' 不得打包推送
        with self.subTest(playbook="archive", transfer_to="web1]all"):
            src_dir = os.path.join(self.tmpdir, "archive_br_src")
            os.makedirs(src_dir, exist_ok=True)
            self._make_file("archive_br_src/a.txt")
            dest = os.path.join(self.tmpdir, "archive_br_out.tgz")
            transfer_dest = os.path.join(self.tmpdir, "archive_br_recv") + "/"
            proc = self._run(
                "remote_archive.yml",
                {
                    "target": "jara1",
                    "src": src_dir,
                    "dest": dest,
                    "transfer_to": "web1]all",
                    "transfer_dest": transfer_dest,
                },
            )
            self.assertEqual(proc.returncode, 2, proc.stdout[-1500:])
            self.assertIn("[安全拦截]", proc.stdout)
            self.assertIn("广播", proc.stdout)
            self.assertFalse(os.path.exists(dest))

        # copy：src_host / dest_host
        src = self._make_file("copy_br_src/app.jar", "payload")
        dest_root = os.path.join(self.tmpdir, "copy_br_dest")
        for field, hosts in (
            ("src_host", {"src_host": "web1]all", "dest_host": "jara2"}),
            ("dest_host", {"src_host": "jara1", "dest_host": "web1]all"}),
        ):
            with self.subTest(playbook="copy", field=field, hosts=hosts):
                dest = os.path.join(dest_root, "{}_br".format(field)) + "/"
                proc = self._run(
                    "remote_copy.yml",
                    {
                        "src": "local",
                        **hosts,
                        "src_path": src,
                        "dest_path": dest,
                    },
                )
                self.assertEqual(proc.returncode, 2, (hosts, proc.stdout[-1500:]))
                self.assertIn("[安全拦截]", proc.stdout)
                self.assertIn("广播", proc.stdout)
                self.assertFalse(os.path.exists(dest), hosts)

    def test_bracket_legal_union_not_over_rejected(self):
        """补齐 `]` 切分后，合法空白并集仍须放行且真执行。"""
        for target in ("jara1 jara2", "web1 web2"):
            with self.subTest(playbook="cmd", target=target):
                proc = self._run(
                    "remote_command.yml",
                    {"target": target, "cmd": "echo BR_LEGAL_RAN"},
                )
                self.assertEqual(proc.returncode, 0, (target, proc.stdout[-1500:]))
                self.assertNotIn("[安全拦截]", proc.stdout)
                self.assertIn("BR_LEGAL_RAN", proc.stdout)

    # --- clean -----------------------------------------------------------
    def test_clean_broadcast_targets_and_limits_rejected(self):
        for target in BROADCAST_TARGETS:
            with self.subTest(target=target):
                path = self._make_file("clean_reject/{}.txt".format(abs(hash(target))))
                proc = self._run(
                    "remote_clean.yml",
                    {"target": target, "clean_path": path, "confirm": "true"},
                )
                self.assertEqual(proc.returncode, 2, (target, proc.stdout[-1500:]))
                self.assertIn("[安全拦截]", proc.stdout, target)
                self.assertNotIn("[完成]", proc.stdout, target)
                self.assertNotIn("PLAY [清理远程主机文件]", proc.stdout, target)
                self.assertTrue(os.path.exists(path), target)
        # -l all / 广播 limit（无论是否显式 target）
        path = self._make_file("clean_reject/limit_all.txt")
        proc = self._run(
            "remote_clean.yml",
            {"clean_path": path, "confirm": "true"},
            ("--limit", "all"),
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-1500:])
        self.assertIn("[安全拦截]", proc.stdout)
        self.assertNotIn("[完成]", proc.stdout)
        self.assertTrue(os.path.exists(path))
        for limit in ("!web1", "!nonexistent", "!web1,!web2", "&jara1", "all", "jar*", "~."):
            with self.subTest(limit=limit):
                proc = self._run(
                    "remote_clean.yml",
                    {"target": "jara1", "clean_path": path, "confirm": "true"},
                    ("--limit", limit),
                )
                self.assertEqual(proc.returncode, 2, (limit, proc.stdout[-1500:]))
                self.assertIn("广播", proc.stdout, limit)
                self.assertTrue(os.path.exists(path), limit)
        # 无 target 且无 -l：hosts 缺省为 all，属于广播。
        proc = self._run(
            "remote_clean.yml",
            {"clean_path": path, "confirm": "true"},
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-1500:])
        self.assertIn("[安全拦截]", proc.stdout)
        self.assertTrue(os.path.exists(path))

    def test_clean_legal_targets_and_confirm_runs(self):
        for target in LEGAL_TARGETS:
            with self.subTest(target=target):
                path = self._make_file("clean_legal/{}.txt".format(abs(hash(target))))
                proc = self._run(
                    "remote_clean.yml",
                    {"target": target, "clean_path": path, "confirm": "true"},
                )
                self.assertEqual(proc.returncode, 0, (target, proc.stdout[-1500:]))
                self.assertFalse(os.path.exists(path), target)
        # 文档用法：无 target + -l 具体主机
        path = self._make_file("clean_legal/limit_host.txt")
        proc = self._run(
            "remote_clean.yml",
            {"clean_path": path, "confirm": "true"},
            ("--limit", "jara1"),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-1500:])
        self.assertFalse(os.path.exists(path))

    def test_clean_broadcast_allowed_by_explicit_flag(self):
        for extra_args, target in (((), "all"), ((), "!web1"), (("--limit", "all"), "jara1")):
            with self.subTest(target=target, extra_args=extra_args):
                path = self._make_file(
                    "clean_allow/{}_{}.txt".format(target.replace("!", "n"), len(extra_args))
                )
                proc = self._run(
                    "remote_clean.yml",
                    {
                        "target": target,
                        "clean_path": path,
                        "confirm": "true",
                        "_xhm_allow_broadcast": "true",
                    },
                    extra_args,
                )
                self.assertEqual(proc.returncode, 0, (target, proc.stdout[-1500:]))
                self.assertFalse(os.path.exists(path), target)

    # --- archive ---------------------------------------------------------
    def test_archive_broadcast_targets_limits_and_transfer_to_rejected(self):
        src_dir = os.path.join(self.tmpdir, "archive_reject_src")
        os.makedirs(src_dir, exist_ok=True)
        self._make_file("archive_reject_src/a.txt")
        dest = os.path.join(self.tmpdir, "archive_reject_out.tgz")
        for target in BROADCAST_TARGETS:
            with self.subTest(target=target):
                proc = self._run(
                    "remote_archive.yml",
                    {"target": target, "src": src_dir, "dest": dest},
                )
                self.assertEqual(proc.returncode, 2, (target, proc.stdout[-1500:]))
                self.assertIn("[安全拦截]", proc.stdout, target)
                self.assertNotIn("PLAY [远程主机文件压缩", proc.stdout, target)
                self.assertFalse(os.path.exists(dest), target)
        for limit in ("all", "!web1", "!nonexistent", "!web1,!web2", "&jara1", "jar*", "~."):
            with self.subTest(limit=limit):
                proc = self._run(
                    "remote_archive.yml",
                    {"target": "jara1", "src": src_dir, "dest": dest},
                    ("--limit", limit),
                )
                self.assertEqual(proc.returncode, 2, (limit, proc.stdout[-1500:]))
                self.assertIn("广播", proc.stdout, limit)
                self.assertFalse(os.path.exists(dest), limit)
        transfer_dest = os.path.join(self.tmpdir, "archive_reject_recv") + "/"
        for transfer_to in ("all", "*", "!web1", "!web1,!web2", "&jara1", "!nonexistent"):
            with self.subTest(transfer_to=transfer_to):
                proc = self._run(
                    "remote_archive.yml",
                    {
                        "target": "jara1",
                        "src": src_dir,
                        "dest": dest,
                        "transfer_to": transfer_to,
                        "transfer_dest": transfer_dest,
                    },
                )
                self.assertEqual(proc.returncode, 2, (transfer_to, proc.stdout[-1500:]))
                self.assertIn("[安全拦截]", proc.stdout, transfer_to)
                self.assertIn("广播", proc.stdout, transfer_to)
                self.assertFalse(os.path.exists(dest), transfer_to)

    def test_archive_legal_targets_and_transfer_run(self):
        src_dir = os.path.join(self.tmpdir, "archive_legal_src")
        os.makedirs(src_dir, exist_ok=True)
        self._make_file("archive_legal_src/a.txt")
        for target in LEGAL_TARGETS:
            with self.subTest(target=target):
                dest = os.path.join(
                    self.tmpdir, "archive_legal_out_{}.tgz".format(abs(hash(target)))
                )
                proc = self._run(
                    "remote_archive.yml",
                    {"target": target, "src": src_dir, "dest": dest},
                )
                self.assertEqual(proc.returncode, 0, (target, proc.stdout[-1500:]))
                self.assertTrue(os.path.isfile(dest), target)
        transfer_dest = os.path.join(self.tmpdir, "archive_legal_recv") + "/"
        dest = os.path.join(self.tmpdir, "archive_legal_transfer.tgz")
        proc = self._run(
            "remote_archive.yml",
            {
                "target": "jara1",
                "src": src_dir,
                "dest": dest,
                "transfer_to": "jara2",
                "transfer_dest": transfer_dest,
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-1500:])
        self.assertTrue(os.path.isfile(dest))
        self.assertTrue(os.path.isfile(os.path.join(transfer_dest, os.path.basename(dest))))

    def test_archive_broadcast_allowed_by_explicit_flag(self):
        src_dir = os.path.join(self.tmpdir, "archive_allow_src")
        os.makedirs(src_dir, exist_ok=True)
        self._make_file("archive_allow_src/a.txt")
        dest = os.path.join(self.tmpdir, "archive_allow_all.tgz")
        proc = self._run(
            "remote_archive.yml",
            {
                "target": "all",
                "src": src_dir,
                "dest": dest,
                "_xhm_allow_broadcast": "true",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-1500:])
        self.assertTrue(os.path.isfile(dest))

    # --- copy / fetch ----------------------------------------------------
    def test_copy_broadcast_hosts_and_limits_rejected(self):
        src = self._make_file("copy_reject_src/app.jar", "payload")
        dest_root = os.path.join(self.tmpdir, "copy_reject_dest")
        for host in BROADCAST_TARGETS:
            with self.subTest(field="src_host", value=host):
                dest = os.path.join(dest_root, "src_{}".format(abs(hash(host)))) + "/"
                proc = self._run(
                    "remote_copy.yml",
                    {
                        "src": "local",
                        "src_host": host,
                        "src_path": src,
                        "dest_host": "jara2",
                        "dest_path": dest,
                    },
                )
                self.assertEqual(proc.returncode, 2, (host, proc.stdout[-1500:]))
                self.assertIn("[安全拦截]", proc.stdout, host)
                self.assertIn("广播", proc.stdout, host)
                self.assertNotIn("PLAY [统一文件传输]", proc.stdout, host)
                self.assertFalse(os.path.exists(dest), host)
            with self.subTest(field="dest_host", value=host):
                dest = os.path.join(dest_root, "dest_{}".format(abs(hash(host)))) + "/"
                proc = self._run(
                    "remote_copy.yml",
                    {
                        "src": "local",
                        "src_host": "jara1",
                        "src_path": src,
                        "dest_host": host,
                        "dest_path": dest,
                    },
                )
                self.assertEqual(proc.returncode, 2, (host, proc.stdout[-1500:]))
                self.assertIn("[安全拦截]", proc.stdout, host)
                self.assertIn("广播", proc.stdout, host)
                self.assertFalse(os.path.exists(dest), host)
        for limit in ("all", "!web1", "!nonexistent", "!web1,!web2", "&jara1", "jar*", "~."):
            with self.subTest(limit=limit):
                dest = os.path.join(dest_root, "lim_{}".format(abs(hash(limit)))) + "/"
                proc = self._run(
                    "remote_copy.yml",
                    {
                        "src": "local",
                        "src_host": "jara1",
                        "src_path": src,
                        "dest_host": "jara2",
                        "dest_path": dest,
                    },
                    ("--limit", limit),
                )
                self.assertEqual(proc.returncode, 2, (limit, proc.stdout[-1500:]))
                self.assertIn("广播", proc.stdout, limit)
                self.assertFalse(os.path.exists(dest), limit)

    def test_copy_legal_hosts_run(self):
        src = self._make_file("copy_legal_src/app.jar", "payload")
        for hosts in (
            {"src_host": "jara1", "dest_host": "jara2"},
            {"src_host": "jara1,jara2", "dest_host": "jara2"},
            {"src_host": "jar_a", "dest_host": "jara2"},
            {"src_host": "jara1,!web2", "dest_host": "jara2"},
            {"src_host": "jar_a,!web1", "dest_host": "jara2"},
            {"src_host": "localhost", "dest_host": "jara2"},
        ):
            with self.subTest(hosts=hosts):
                dest = (
                    os.path.join(self.tmpdir, "copy_legal_dest_{}".format(abs(hash(str(hosts)))))
                    + "/"
                )
                proc = self._run(
                    "remote_copy.yml",
                    {
                        "src": "local",
                        **hosts,
                        "src_path": src,
                        "dest_path": dest,
                    },
                )
                self.assertEqual(proc.returncode, 0, (hosts, proc.stdout[-1500:]))
                self.assertTrue(os.path.isfile(os.path.join(dest, "app.jar")), hosts)

    def test_copy_broadcast_allowed_by_explicit_flag(self):
        src = self._make_file("copy_allow_src/app.jar", "payload")
        dest = os.path.join(self.tmpdir, "copy_allow_dest") + "/"
        proc = self._run(
            "remote_copy.yml",
            {
                "src": "local",
                "src_host": "all",
                "src_path": src,
                "dest_host": "jara2",
                "dest_path": dest,
                "_xhm_allow_broadcast": "true",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-1500:])
        self.assertTrue(os.path.isfile(os.path.join(dest, "app.jar")))


@unittest.skipUnless(ANSIBLE_PLAYBOOK, "ansible-playbook 不可用")
class CliEndToEndBroadcastTest(unittest.TestCase):
    """端到端：``xhm remote clean all --yes`` 经 CLI guard 写放行标记后真删除。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="xhm_cli_bc_", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmpdir, True)
        self.inventory = os.path.join(self.tmpdir, "hosts.ini")
        with open(self.inventory, "w", encoding="utf-8") as handle:
            handle.write(
                "[all]\n"
                "jara1 ansible_connection=local\n"
                "jara2 ansible_connection=local\n"
                "web1 ansible_connection=local\n"
                "web2 ansible_connection=local\n"
            )

    def test_cli_clean_all_yes_deletes_and_clean_all_without_yes_rejected(self):
        target = os.path.join(self.tmpdir, "cli_target.txt")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("bye")
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(ansible_ops, "get_inventory_file", return_value=self.inventory)
            )
            stack.enter_context(
                mock.patch.object(ansible_ops, "get_ansible_bin", return_value=ANSIBLE_PLAYBOOK)
            )
            stack.enter_context(
                mock.patch.object(inventory_utils, "ANSIBLE_INVENTORY_FILE", self.inventory)
            )
            stack.enter_context(mock.patch.object(inventory_utils, "_raw_inventory_cache", None))
            stack.enter_context(
                mock.patch(
                    "common.audit.audit_dir", return_value=os.path.join(self.tmpdir, "audit")
                )
            )
            stack.enter_context(
                mock.patch.dict(
                    os.environ,
                    {
                        "ANSIBLE_LOCALHOST_WARNING": "False",
                        "ANSIBLE_INVENTORY_UNPARSED_WARNING": "False",
                    },
                )
            )
            stack.enter_context(mock.patch("sys.stdin.isatty", return_value=False))
            # 无 --yes：广播目标必须被 CLI guard 拒绝且文件保留。
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = remote_cmd.run(["clean", "all", target])
            self.assertEqual(rc, 2, stdout.getvalue() + stderr.getvalue())
            self.assertIn("--yes", stderr.getvalue())
            self.assertTrue(os.path.exists(target), "未确认的 clean all 删除了文件")
            # 带 --yes：guard 写 _xhm_allow_broadcast=true，playbook 闸放行并真删。
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = remote_cmd.run(["clean", "--yes", "all", target])
            self.assertEqual(rc, 0, stdout.getvalue()[-2000:] + stderr.getvalue()[-2000:])
            self.assertFalse(os.path.exists(target), "clean all --yes 未删除目标文件")


if __name__ == "__main__":
    unittest.main(verbosity=2)
