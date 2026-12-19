# -*- coding: utf-8 -*-
"""两处存量 guard 绕过的回归测试。

1. ``_target_host_count`` 不认 ``[N:M]`` 范围语法：``jara[1:200]`` 在
   ``re.split`` 下被切碎成无法解析的 token，guard 以「解析不到就跳过」放行，
   实际下发时展开成 200 台主机，``remote.max_targets`` 被 fail-open。
   修复后范围先经 ``inventory_parser.expand_host_pattern`` 展开再计数；
   展开失败（超上限）按 fail-closed 拒绝（返回码 2），不再跳过校验。
2. ``apply_archive_guard`` 完全不看 ``transfer_to`` / ``transfer_dest``（以及
   压缩包落点 ``dest``）：广播传输与系统目录落点全部放行。修复后与
   ``apply_transfer_guard`` 同口径：广播目标必须 ``--yes``；敏感路径与系统
   目录（含 ``/var/spool/cron``、``/var/spool/at``）一律拒绝且 ``--yes`` 不解锁。
3. ``_resolve_target_token`` 不认 ``~regex`` 正则主机模式：``~.`` 以「无法在
   清单中解析」跳过目标数量校验，``max_targets`` 同样被 fail-open。修复后
   段首 ``~`` 用 ``re.search`` 匹配主机名与组名（组按组内主机展开）并计入台数；
   非法正则（Python ``re.error``）按 fail-closed 拒绝——Python 判非法时无法
   预知 Ansible 实际匹配 0 台还是全部主机（如 ``~[`` 匹配全部），不能跳过校验。
"""

import io
import os
import sys
import unittest
from contextlib import ExitStack, redirect_stderr
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common.remote_ops import (
    REJECT_REASON_KEY,
    _split_target_tokens,
    _target_host_count,
    apply_archive_guard,
    apply_clean_guard,
    apply_transfer_guard,
    is_broadcast_target,
)


def _inventory(count=200):
    hosts = ["jara{}".format(i) for i in range(1, count + 1)]
    return {
        "hosts": hosts,
        "hosts_by_group": {"jar_a": [{"name": host} for host in hosts]},
        "hosts_addr_map": {},
    }


def _call_guard(guard, extra, argv, *, isatty=False, count_inventory=None, stderr=None):
    """在受控环境里调用 guard；默认清单 200 台、非交互。"""
    captured = stderr if stderr is not None else io.StringIO()
    with ExitStack() as stack:
        stack.enter_context(mock.patch("sys.stdin.isatty", return_value=isatty))
        stack.enter_context(redirect_stderr(captured))
        if count_inventory is not None:
            stack.enter_context(
                mock.patch("common.inventory_utils.get_raw_inventory", return_value=count_inventory)
            )
        rc = guard(extra, argv)
    return rc, captured.getvalue()


def _clean_extra(target):
    return {"target": target, "clean_path": "/tmp/x"}


def _archive_extra(**overrides):
    extra = {
        "target": "jara1",
        "src": "/tmp/old",
        "dest": "/tmp/old.tar.gz",
        "remove_source": "false",
    }
    extra.update(overrides)
    return extra


class TargetRangeCountTest(unittest.TestCase):
    """缺陷 ①：范围语法必须展开后计数，展开失败 fail-closed。"""

    def setUp(self):
        self.inventory = _inventory(200)

    def _count(self, target):
        with mock.patch("common.inventory_utils.get_raw_inventory", return_value=self.inventory):
            return _target_host_count(target)

    def test_range_target_counts_expanded_hosts(self):
        self.assertEqual(self._count("jara[1:200]"), (200, ""))
        self.assertEqual(self._count("jara[1:50]"), (50, ""))
        self.assertEqual(self._count("jara[3:1]"), (3, ""))
        # 范围 token 与普通 token 用分隔符组合时同样展开、去重计数。
        self.assertEqual(self._count("jara[1:2],jara[1:3]"), (3, ""))

    def test_range_token_is_not_split_on_inner_colon(self):
        self.assertEqual(
            [item.strip() for item in _split_target_tokens("jara[1:3],jar_a") if item.strip()],
            ["jara[1:3]", "jar_a"],
        )
        # 括号外的分隔符照常切分，空段仍被丢弃。
        self.assertEqual(
            [item.strip() for item in _split_target_tokens("h1: h2 & h3!h4") if item.strip()],
            ["h1", "h2", "h3", "h4"],
        )
        # 畸形未闭合括号不崩，token 原样保留。
        self.assertEqual(_split_target_tokens("jara[1"), ["jara[1"])

    def test_existing_resolution_semantics_unchanged(self):
        """组名 / 通配符 / 主机 / all 等非范围目标口径不变。"""
        self.assertEqual(self._count("jar_a"), (200, ""))
        self.assertEqual(self._count("jara*"), (200, ""))
        self.assertEqual(self._count("*"), (200, ""))
        self.assertEqual(self._count("jara7"), (1, ""))
        self.assertEqual(self._count("all"), (200, ""))

    def test_range_target_over_max_targets_rejected(self):
        extra = _clean_extra("jara[1:200]")
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "100"}):
            rc, stderr = _call_guard(
                apply_clean_guard,
                extra,
                ["clean", "--yes", "jara[1:200]", "/tmp/x"],
                count_inventory=self.inventory,
            )
        self.assertEqual(rc, 2)
        self.assertIn("200 台主机", stderr)
        self.assertIn("上限 100", stderr)
        self.assertIn(REJECT_REASON_KEY, extra)

    def test_range_target_within_max_targets_allowed(self):
        extra = _clean_extra("jara[1:50]")
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "100"}):
            rc, stderr = _call_guard(
                apply_clean_guard,
                extra,
                ["clean", "--yes", "jara[1:50]", "/tmp/x"],
                count_inventory=self.inventory,
            )
        self.assertIsNone(rc)
        self.assertEqual(stderr, "")
        self.assertEqual(extra.get("confirm"), "true")

    def test_descending_range_counts_same_hosts(self):
        extra = _clean_extra("jara[3:1]")
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "2"}):
            rc, stderr = _call_guard(
                apply_clean_guard,
                extra,
                ["clean", "--yes", "jara[3:1]", "/tmp/x"],
                count_inventory=self.inventory,
            )
        self.assertEqual(rc, 2)
        self.assertIn("3 台主机", stderr)
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "3"}):
            extra = _clean_extra("jara[3:1]")
            rc, _stderr = _call_guard(
                apply_clean_guard,
                extra,
                ["clean", "--yes", "jara[3:1]", "/tmp/x"],
                count_inventory=self.inventory,
            )
        self.assertIsNone(rc)

    def test_over_expand_limit_range_rejected_fail_closed(self):
        with mock.patch("common.inventory_utils.get_raw_inventory", return_value=self.inventory):
            with self.assertRaises(ValueError):
                _target_host_count("jara[1:20000]")
        extra = _clean_extra("jara[1:20000]")
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "100"}):
            rc, stderr = _call_guard(
                apply_clean_guard,
                extra,
                ["clean", "--yes", "jara[1:20000]", "/tmp/x"],
                count_inventory=self.inventory,
            )
        self.assertEqual(rc, 2)
        self.assertIn("无法展开", stderr)
        self.assertIn("缩小 target 或调高上限", stderr)
        self.assertIn(REJECT_REASON_KEY, extra)

    def test_unknown_token_still_warns_and_continues(self):
        """真拼错的 token 保持既有设计：报告警告后继续（非本次漏洞口径）。"""
        with mock.patch("common.inventory_utils.get_raw_inventory", return_value=self.inventory):
            count, warning = _target_host_count("jarz")
        self.assertIsNone(count)
        self.assertIn("无法在清单中解析", warning)
        self.assertIn("jarz", warning)
        extra = _clean_extra("jarz")
        rc, stderr = _call_guard(
            apply_clean_guard,
            extra,
            ["clean", "--yes", "jarz", "/tmp/x"],
            count_inventory=self.inventory,
        )
        self.assertIsNone(rc)
        self.assertIn("跳过目标数量校验", stderr)
        self.assertNotIn(REJECT_REASON_KEY, extra)


class RegexTargetCountTest(unittest.TestCase):
    """缺陷 ③：``~regex`` 主机模式必须展开计数，不能让 max_targets fail-open。"""

    def setUp(self):
        self.inventory = _inventory(200)

    def _count(self, target):
        with mock.patch("common.inventory_utils.get_raw_inventory", return_value=self.inventory):
            return _target_host_count(target)

    def test_regex_target_counts_matching_hosts(self):
        self.assertEqual(self._count("~."), (200, ""))
        self.assertEqual(self._count("~^jara"), (200, ""))
        self.assertEqual(self._count("~^jara1$"), (1, ""))
        # 组名命中时按组内主机展开计数。
        self.assertEqual(self._count("~^jar_a$"), (200, ""))
        # 有效正则匹配不到任何主机时计数为 0（不报未知目标）。
        self.assertEqual(self._count("~^no-such-host$"), (0, ""))

    def test_regex_target_over_max_targets_rejected(self):
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "100"}):
            extra = _clean_extra("~.")
            rc, stderr = _call_guard(
                apply_clean_guard,
                extra,
                ["clean", "--yes", "~.", "/tmp/x"],
                count_inventory=self.inventory,
            )
        self.assertEqual(rc, 2)
        self.assertIn("200 台主机", stderr)
        self.assertIn("上限 100", stderr)
        self.assertIn(REJECT_REASON_KEY, extra)

    def test_regex_matching_one_host_allowed(self):
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "100"}):
            extra = _clean_extra("~^jara1$")
            rc, stderr = _call_guard(
                apply_clean_guard,
                extra,
                ["clean", "--yes", "~^jara1$", "/tmp/x"],
                count_inventory=self.inventory,
            )
        self.assertIsNone(rc)
        self.assertEqual(stderr, "")
        self.assertEqual(extra.get("confirm"), "true")

    def test_regex_mixed_with_plain_targets(self):
        self.assertEqual(self._count("~^jara1$,jara2"), (2, ""))
        self.assertEqual(self._count("~^jara1$,jar_a"), (200, ""))
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "100"}):
            extra = _clean_extra("~^jara1$,jar_a")
            rc, stderr = _call_guard(
                apply_clean_guard,
                extra,
                ["clean", "--yes", "~^jara1$,jar_a", "/tmp/x"],
                count_inventory=self.inventory,
            )
        self.assertEqual(rc, 2)
        self.assertIn("200 台主机", stderr)

    def test_regex_target_still_requires_yes(self):
        """``~`` 段仍被 is_broadcast_target 判为广播，广播确认闸不失守。"""
        self.assertTrue(is_broadcast_target("~."))
        self.assertTrue(is_broadcast_target("~^jara"))
        extra = _clean_extra("~.")
        rc, stderr = _call_guard(
            apply_clean_guard,
            extra,
            ["clean", "~.", "/tmp/x"],
            count_inventory=self.inventory,
        )
        self.assertEqual(rc, 2)
        self.assertIn("--yes", stderr)
        self.assertIn(REJECT_REASON_KEY, extra)

    def test_invalid_regex_rejected_fail_closed(self):
        """非法正则 fail-closed：Python 判非法时无法预知 Ansible 会匹配 0 台还是全部。

        Ansible 对未闭合的 ``[`` 按字面前缀处理（``~[`` 前缀为空 → 匹配全部主机），
        因此不能按「无法解析就告警跳过」放行。
        """
        for pattern in ("~[", "~[a", "~("):
            with self.subTest(pattern=pattern):
                with mock.patch(
                    "common.inventory_utils.get_raw_inventory", return_value=self.inventory
                ):
                    with self.assertRaises(ValueError):
                        _target_host_count(pattern)
                extra = _clean_extra(pattern)
                with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "100"}):
                    rc, stderr = _call_guard(
                        apply_clean_guard,
                        extra,
                        ["clean", "--yes", pattern, "/tmp/x"],
                        count_inventory=self.inventory,
                    )
                self.assertEqual(rc, 2)
                self.assertIn("正则无法解析", stderr)
                self.assertIn("无法确认目标主机数", stderr)
                self.assertIn("拒绝执行", stderr)
                self.assertIn(REJECT_REASON_KEY, extra)
        # 端到端复现口径：5 台清单、max_targets=2，~[ 必须返回 2 而不是放行。
        small = _inventory(5)
        extra = _clean_extra("~[")
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "2"}):
            rc, stderr = _call_guard(
                apply_clean_guard,
                extra,
                ["clean", "--yes", "~[", "/tmp/x"],
                count_inventory=small,
            )
        self.assertEqual(rc, 2)
        self.assertIn(REJECT_REASON_KEY, extra)


class ArchiveTransferGuardTest(unittest.TestCase):
    """缺陷 ②：archive 必须校验 transfer_to / transfer_dest（以及 dest）。"""

    _INVENTORY = {
        "hosts": ["jara1", "jara2"],
        "hosts_by_group": {"jar_a": [{"name": "jara1"}, {"name": "jara2"}]},
        "hosts_addr_map": {},
    }

    def _run(self, extra, argv, *, isatty=False, stderr=None):
        return _call_guard(
            apply_archive_guard,
            extra,
            argv,
            isatty=isatty,
            count_inventory=self._INVENTORY,
            stderr=stderr,
        )

    def test_transfer_to_broadcast_without_yes_rejected(self):
        for transfer_to in ("all", "*", "jar*", "~."):
            with self.subTest(transfer_to=transfer_to):
                extra = _archive_extra(transfer_to=transfer_to, transfer_dest="/tmp/arch/")
                rc, stderr = self._run(
                    extra,
                    [
                        "archive",
                        "jara1",
                        "/tmp/old",
                        "/tmp/old.tar.gz",
                        "transfer_to={}".format(transfer_to),
                    ],
                )
                self.assertEqual(rc, 2)
                self.assertIn("--yes", stderr)
                self.assertIn("广播", stderr)
                self.assertIn(REJECT_REASON_KEY, extra)

    def test_transfer_to_broadcast_with_yes_allowed(self):
        extra = _archive_extra(transfer_to="all", transfer_dest="/tmp/arch/")
        rc, _stderr = self._run(
            extra,
            [
                "archive",
                "jara1",
                "/tmp/old",
                "/tmp/old.tar.gz",
                "transfer_to=all",
                "transfer_dest=/tmp/arch/",
                "--yes",
            ],
        )
        self.assertIsNone(rc)
        self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_transfer_to_concrete_host_allowed_without_yes(self):
        extra = _archive_extra(transfer_to="jara2", transfer_dest="/tmp/arch/")
        rc, _stderr = self._run(
            extra,
            [
                "archive",
                "jara1",
                "/tmp/old",
                "/tmp/old.tar.gz",
                "transfer_to=jara2",
                "transfer_dest=/tmp/arch/",
            ],
        )
        self.assertIsNone(rc)
        self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_transfer_dest_system_paths_rejected_even_with_yes(self):
        for dest in (
            "/etc/",
            "/etc",
            "/root/x/",
            "/var/spool/cron/",
            "/var/spool/at/jobs/",
            "/etc/passwd",
        ):
            with self.subTest(transfer_dest=dest):
                extra = _archive_extra(transfer_to="jara2", transfer_dest=dest)
                rc, stderr = self._run(
                    extra,
                    [
                        "archive",
                        "jara1",
                        "/tmp/old",
                        "/tmp/old.tar.gz",
                        "transfer_to=jara2",
                        "transfer_dest={}".format(dest),
                        "--yes",
                    ],
                )
                self.assertEqual(rc, 2)
                self.assertIn("系统目录", stderr)
                self.assertIn(REJECT_REASON_KEY, extra)

    def test_transfer_dest_sensitive_paths_rejected_even_with_yes(self):
        for dest in (
            "/home/app/.ssh/authorized_keys",
            "/root/.ssh/",
            "/home/app/.bashrc",
            "/home/app/.profile",
            "/home/app/.netrc",
            "/home/app/.my.cnf",
        ):
            with self.subTest(transfer_dest=dest):
                extra = _archive_extra(transfer_to="jara2", transfer_dest=dest)
                rc, stderr = self._run(
                    extra,
                    [
                        "archive",
                        "jara1",
                        "/tmp/old",
                        "/tmp/old.tar.gz",
                        "transfer_to=jara2",
                        "transfer_dest={}".format(dest),
                        "--yes",
                    ],
                )
                self.assertEqual(rc, 2)
                self.assertIn("敏感", stderr)
                self.assertIn(REJECT_REASON_KEY, extra)

    def test_transfer_dest_normal_paths_allowed(self):
        for dest in ("/tmp/arch/", "/projects/arch/", "/var/tmp/arch/"):
            with self.subTest(transfer_dest=dest):
                extra = _archive_extra(transfer_to="jara2", transfer_dest=dest)
                rc, _stderr = self._run(
                    extra,
                    [
                        "archive",
                        "jara1",
                        "/tmp/old",
                        "/tmp/old.tar.gz",
                        "transfer_to=jara2",
                        "transfer_dest={}".format(dest),
                        "--yes",
                    ],
                )
                self.assertIsNone(rc)
                self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_dest_output_path_system_and_sensitive_rejected(self):
        # 压缩包在源机上的落点同样不能被写进系统目录/敏感路径，且 --yes 不解锁。
        system_dests = ("/etc/out.tar.gz", "/root/out.tar.gz", "/var/spool/cron/out.tar.gz")
        for dest in system_dests:
            with self.subTest(dest=dest):
                extra = _archive_extra(dest=dest)
                rc, stderr = self._run(
                    extra,
                    ["archive", "jara1", "/tmp/old", dest, "--yes"],
                )
                self.assertEqual(rc, 2)
                self.assertIn("系统目录", stderr)
                self.assertIn(REJECT_REASON_KEY, extra)
        for dest in ("/home/app/.ssh/keys.tar.gz", "/home/app/.bashrc"):
            with self.subTest(dest=dest):
                extra = _archive_extra(dest=dest)
                rc, stderr = self._run(
                    extra,
                    ["archive", "jara1", "/tmp/old", dest, "--yes"],
                )
                self.assertEqual(rc, 2)
                self.assertIn("敏感", stderr)
                self.assertIn(REJECT_REASON_KEY, extra)

    def test_dest_normal_output_paths_allowed(self):
        for dest in ("/tmp/old.tar.gz", "/projects/arch/out.tar.gz", "/var/tmp/out.tar.gz"):
            with self.subTest(dest=dest):
                extra = _archive_extra(dest=dest)
                rc, _stderr = self._run(
                    extra,
                    ["archive", "jara1", "/tmp/old", dest],
                )
                self.assertIsNone(rc)
                self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_system_path_rejection_shared_with_copy(self):
        """archive 的路径口径与 copy 的 dest_path 一致（同一拒绝目录集合）。"""
        extra = {
            "src_host": "jara1",
            "src_path": "/tmp/a",
            "dest_host": "jara2",
            "dest_path": "/etc/",
        }
        rc, stderr = _call_guard(
            apply_transfer_guard, extra, ["copy", "jara1", "/tmp/a", "jara2", "/etc/"], isatty=False
        )
        self.assertEqual(rc, 2)
        self.assertIn("系统目录", stderr)


if __name__ == "__main__":
    unittest.main()
