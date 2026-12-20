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
4. ``_split_target_tokens`` 把 ``!``（以及 ``&``）当普通分隔符丢掉：
   ``!local1`` 被解析成「选中 local1」而不是「排除 local1」，guard 只算 1 台；
   实际 Ansible 语义是「全集 − 排除集」= 4 台，``max_targets`` 被 fail-open。
   修复后切分保留段首 ``!``/``&`` 前缀，计数按 Ansible 语义：
   选中集合（无选中段时为全集）先求交集再减去排除集合。
5. 解析不出的 token（含 ``!`` 后拼错的排除段、超出清单规模的范围展开）
   原先「警告后继续」= 判不了就放行：``!typo`` 等于不排除任何主机、``jar_a,typo``
   等于整组执行。修复后破坏性操作一律 fail-closed 拒绝（退出码 2），
   ``max_targets=0``（不限制）时也一样拒绝。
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
        # 括号外的分隔符照常切分，空段仍被丢弃；`&`/`!` 作为操作符前缀保留在
        # 后一段上，调用方才能区分「选中」「交集（&）」与「排除（!）」。
        self.assertEqual(
            [item.strip() for item in _split_target_tokens("h1: h2 & h3!h4") if item.strip()],
            ["h1", "h2", "&h3", "!h4"],
        )
        self.assertEqual(
            [item.strip() for item in _split_target_tokens("!jara1:!jara2") if item.strip()],
            ["!jara1", "!jara2"],
        )
        # 畸形未闭合括号不崩，token 原样保留。
        self.assertEqual(_split_target_tokens("jara[1"), ["jara[1"])

    def test_existing_resolution_semantics_unchanged(self):
        """组名 / 通配符 / 主机 / all 等非范围目标口径不变。"""
        self.assertEqual(self._count("jara[1:5]"), (5, ""))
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

    def test_unknown_token_rejected_fail_closed(self):
        """拼错的 token 不再「警告后继续」：_target_host_count 报 None，guard 拒绝。

        旧行为返回 None + 警告后直接放行，相当于「判不了目标规模就跳过校验」；
        ``!typo`` 这类排除段拼错时 Ansible 会忽略 typo 从而放大到全部主机，
        因此破坏性操作必须按 fail-closed 返回退出码 2。
        """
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
        self.assertEqual(rc, 2)
        self.assertIn("无法在清单中解析", stderr)
        self.assertIn("jarz", stderr)
        self.assertIn(REJECT_REASON_KEY, extra)
        self.assertNotEqual(extra.get("confirm"), "true")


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


class ExclusionTargetCountTest(unittest.TestCase):
    """缺陷 ④：``!`` 排除段按「全集 − 排除」计数，且排除段目标是广播口径。"""

    def setUp(self):
        self.inventory = _inventory(5)

    def _count(self, target):
        with mock.patch("common.inventory_utils.get_raw_inventory", return_value=self.inventory):
            return _target_host_count(target)

    def test_exclusion_only_targets_subtract_from_all_hosts(self):
        """5 台清单：``!jara1`` 实际在其余 4 台上执行，guard 必须算 4 而不是 1。"""
        self.assertEqual(self._count("!jara1"), (4, ""))
        self.assertEqual(self._count("!jara1:!jara2"), (3, ""))
        self.assertEqual(self._count("!jar_a"), (0, ""))
        # 与 all:!jara1 语义等价，口径必须一致。
        self.assertEqual(self._count("all:!jara1"), (4, ""))

    def test_exclusion_combines_with_select_and_intersection(self):
        self.assertEqual(self._count("jara1,!jara2"), (1, ""))
        self.assertEqual(self._count("!jara1,jara2"), (1, ""))
        self.assertEqual(self._count("jara1,jara2,!jara1"), (1, ""))
        self.assertEqual(self._count("!~^jara1$"), (4, ""))
        # 交集按 Ansible 语义（& 前缀）计算：jara1 与 jara2 不相交 = 0 台。
        self.assertEqual(self._count("jara1&jara2"), (0, ""))
        self.assertEqual(self._count("jara1&jara1"), (1, ""))

    def test_operator_only_token_is_unresolvable(self):
        """只有操作符没有主机名（``!`` / ``&&``）不能当成 0 台放行。"""
        for target in ("!", "&&"):
            with self.subTest(target=target):
                count, warning = self._count(target)
                self.assertIsNone(count)
                self.assertIn("无法在清单中解析", warning)

    def test_exclusion_count_over_limit_rejected_by_clean_guard(self):
        for target, expected in (("!jara1", 4), ("!jara1:!jara2", 3)):
            with self.subTest(target=target):
                extra = _clean_extra(target)
                with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "2"}):
                    rc, stderr = _call_guard(
                        apply_clean_guard,
                        extra,
                        ["clean", "--yes", target, "/tmp/x"],
                        count_inventory=self.inventory,
                    )
                self.assertEqual(rc, 2)
                self.assertIn("{} 台主机".format(expected), stderr)
                self.assertIn("上限 2", stderr)
                self.assertIn(REJECT_REASON_KEY, extra)
                self.assertNotEqual(extra.get("confirm"), "true")

    def test_exclusion_count_at_limit_allowed_by_clean_guard(self):
        """``!jara1`` 算 4 台：limit=4 放行（旧实现按 1 台误放行，limit=3 区分）。"""
        extra = _clean_extra("!jara1")
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "4"}):
            rc, stderr = _call_guard(
                apply_clean_guard,
                extra,
                ["clean", "--yes", "!jara1", "/tmp/x"],
                count_inventory=self.inventory,
            )
        self.assertIsNone(rc)
        self.assertEqual(stderr, "")
        self.assertEqual(extra.get("confirm"), "true")

    def test_exclusion_count_over_limit_rejected_by_archive_guard(self):
        extra = _archive_extra(target="!jara1", remove_source="true")
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "2"}):
            rc, stderr = _call_guard(
                apply_archive_guard,
                extra,
                ["archive", "--yes", "!jara1", "/tmp/old", "/tmp/old.tar.gz"],
                count_inventory=self.inventory,
            )
        self.assertEqual(rc, 2)
        self.assertIn("4 台主机", stderr)
        self.assertIn("上限 2", stderr)
        self.assertIn(REJECT_REASON_KEY, extra)

    def test_exclusion_only_target_requires_yes_like_all_exclusion(self):
        """``!jara1`` 与 ``all:!jara1`` 同为广播口径：不安全确认必须拒绝。"""
        self.assertTrue(is_broadcast_target("!jara1"))
        self.assertTrue(is_broadcast_target("!jara1:!jara2"))
        self.assertTrue(is_broadcast_target("&jara1"))
        # 含选中段的列表不是广播，不能被误判。
        for target in ("jara1,!jara2", "!jara1,jara2", "jar_a", "jar_a,jar_b"):
            with self.subTest(target=target):
                self.assertFalse(is_broadcast_target(target))
        extra = _clean_extra("!jara1")
        rc, stderr = _call_guard(
            apply_clean_guard,
            extra,
            ["clean", "!jara1", "/tmp/x"],
            count_inventory=self.inventory,
        )
        self.assertEqual(rc, 2)
        self.assertIn("--yes", stderr)
        self.assertIn(REJECT_REASON_KEY, extra)


class UnknownTokenFailClosedTest(unittest.TestCase):
    """缺陷 ⑤：解析不出的 token（含 ``!`` 后）破坏性操作一律 fail-closed。"""

    def setUp(self):
        self.inventory = _inventory(5)
        self.small = _inventory(25)

    def _count(self, target, inventory=None):
        inv = inventory if inventory is not None else self.inventory
        with mock.patch("common.inventory_utils.get_raw_inventory", return_value=inv):
            return _target_host_count(target)

    def test_unknown_token_reported_for_select_and_exclusion(self):
        for target, expected in (
            ("jar_a,typo", "typo"),
            ("!typo", "typo"),
            ("!jar_a,typo", "typo"),
            ("jara1,typo", "typo"),
        ):
            with self.subTest(target=target):
                count, warning = self._count(target)
                self.assertIsNone(count)
                self.assertIn("无法在清单中解析", warning)
                self.assertIn(expected, warning)

    def test_range_expanding_past_inventory_is_unresolvable(self):
        """25 台清单上的 ``jara[1:200]`` 展开出 175 个不存在的主机，必须拒绝。"""
        count, warning = self._count("jara[1:200]", self.small)
        self.assertIsNone(count)
        self.assertIn("无法在清单中解析", warning)
        self.assertIn("jara200", warning)
        extra = _clean_extra("jara[1:200]")
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "2"}):
            rc, stderr = _call_guard(
                apply_clean_guard,
                extra,
                ["clean", "--yes", "jara[1:200]", "/tmp/x"],
                count_inventory=self.small,
            )
        self.assertEqual(rc, 2)
        self.assertIn("无法在清单中解析", stderr)
        self.assertIn(REJECT_REASON_KEY, extra)

    def test_clean_guard_rejects_unknown_token(self):
        for target in ("jar_a,typo", "!typo", "jara1,typo"):
            with self.subTest(target=target):
                extra = _clean_extra(target)
                with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "2"}):
                    rc, stderr = _call_guard(
                        apply_clean_guard,
                        extra,
                        ["clean", "--yes", target, "/tmp/x"],
                        count_inventory=self.inventory,
                    )
                self.assertEqual(rc, 2)
                self.assertIn("无法在清单中解析", stderr)
                self.assertIn("typo", stderr)
                self.assertIn(REJECT_REASON_KEY, extra)
                self.assertNotEqual(extra.get("confirm"), "true")

    def test_archive_guard_rejects_unknown_token(self):
        for target in ("jar_a,typo", "!typo"):
            with self.subTest(target=target):
                extra = _archive_extra(target=target, remove_source="true")
                rc, stderr = _call_guard(
                    apply_archive_guard,
                    extra,
                    ["archive", "--yes", target, "/tmp/old", "/tmp/old.tar.gz"],
                    count_inventory=self.inventory,
                )
                self.assertEqual(rc, 2)
                self.assertIn("无法在清单中解析", stderr)
                self.assertIn(REJECT_REASON_KEY, extra)

    def test_unknown_token_rejected_even_when_limit_disabled(self):
        """``max_targets=0``（不限制）只关闭数量上限，不关闭可解析性校验。"""
        extra = _clean_extra("jar_a,typo")
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "0"}):
            rc, stderr = _call_guard(
                apply_clean_guard,
                extra,
                ["clean", "--yes", "jar_a,typo", "/tmp/x"],
                count_inventory=self.inventory,
            )
        self.assertEqual(rc, 2)
        self.assertIn("无法在清单中解析", stderr)
        self.assertNotIn("上限", stderr)
        self.assertIn(REJECT_REASON_KEY, extra)

    def test_inventory_failure_rejected_fail_closed(self):
        """清单解析失败同样属于判不了目标规模，破坏性操作不能再跳过校验。"""
        extra = _clean_extra("jar_a")
        stderr = io.StringIO()
        with (
            mock.patch("sys.stdin.isatty", return_value=False),
            mock.patch("common.inventory_utils.get_raw_inventory", side_effect=OSError("boom")),
            redirect_stderr(stderr),
        ):
            rc = apply_clean_guard(extra, ["clean", "--yes", "jar_a", "/tmp/x"])
        self.assertEqual(rc, 2)
        self.assertIn("清单解析失败", stderr.getvalue())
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
