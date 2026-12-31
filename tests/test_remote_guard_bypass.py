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
   段首 ``~`` 用与 Ansible ``_match_list`` 同口径的 ``re.match``（段首锚定）
   匹配主机名与组名（组按组内主机展开）并计入台数；非法正则（Python
   ``re.error``）按 fail-closed 拒绝——Python 判非法时无法预知 Ansible 实际
   匹配 0 台还是全部主机（如 ``~[`` 匹配全部），不能跳过校验。排除段的
   ``~regex`` 若用 ``re.search`` 会超集命中、多排除少算主机，导致
   max_targets fail-open（见 :class:`RegexExclusionUndercountTest`）。
4. 旧 ``_split_target_tokens`` 不按 Ansible ``split_host_pattern`` 切分：
   ``!local1`` 被解析成「选中 local1」而不是「排除 local1」，guard 只算 1 台；
   把 ``&``/``!`` 当下一段前缀保留也会把 ``!local1&local2`` 等段内运算符
   误判成交集/排除（比 Ansible 少算主机数，放行破坏性操作）。修复后直接
   对齐 ansible-core：含逗号按逗号切，否则 ``parse_address`` 成功则整段一个
   模式，失败才按冒号切；``&``/``!`` 只按段首分类，计数按 ``order_patterns``
   合成（选中选集/无选中则全集 → 交集 → 排除）；段内 ``&``/``!`` 按字面
   主机名解析不到即 fail-closed 拒绝。
5. 解析不出的 token（含 ``!`` 后拼错的排除段、超出清单规模的范围展开）
   原先「警告后继续」= 判不了就放行：``!typo`` 等于不排除任何主机、``jar_a,typo``
   等于整组执行。修复后破坏性操作一律 fail-closed 拒绝（退出码 2），
   ``max_targets=0``（不限制）时也一样拒绝。
"""

import fnmatch
import io
import os
import re
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common.remote_ops import (
    REJECT_REASON_KEY,
    _group_hosts,
    _regex_group_candidates,
    _resolve_target_token,
    _split_target_tokens,
    _target_host_count,
    _TargetRegexError,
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
        # 对齐 Ansible split_host_pattern：含逗号按逗号切；否则按冒号切，
        # `&`/`!` 不参与切分，由调用方只看段首按 order_patterns 分类。
        self.assertEqual(_split_target_tokens("h1: h2 & h3!h4"), ["h1", "h2", "&", "h3!h4"])
        self.assertEqual(_split_target_tokens("!jara1:!jara2"), ["!jara1", "!jara2"])
        # 段内 `&`/`!` 整段是一个字面主机模式，解析不到由 guard 拒绝。
        for target in (
            "!local1&local2",
            "!grp_a!local1",
            "!all&all",
            "!local1!local1",
        ):
            with self.subTest(target=target):
                self.assertEqual(_split_target_tokens(target), [target])
        self.assertEqual(_split_target_tokens("local1&local2,local3"), ["local1&local2", "local3"])
        # parse_address(allow_ranges=True) 可解析的整段不按冒号切。
        for token in ("192.168.1.1:22", "2001:db8::1", "[::1]:22", "jara[1:5]", "jara[1:3]:22"):
            with self.subTest(token=token):
                self.assertEqual(_split_target_tokens(token), [token])
        # 畸形未闭合括号按 Ansible 正则切成两段，不再整段保留。
        self.assertEqual(_split_target_tokens("jara[1"), ["jara", "1"])

    def test_fallback_split_matches_ansible_when_ansible_package_missing(self):
        """缺少 ansible Python 包时降级切分仍与 split_host_pattern 同口径。"""
        from ansible.inventory.manager import split_host_pattern

        for target in (
            "jara[1:3],jar_a",
            "!local1&local2",
            "h1: h2 & h3!h4",
            "192.168.1.1:22",
            "2001:db8::1",
            "[::1]:22",
            "jara[1:5]",
            "jara[1",
            " , , h1",
            "foo:123",
            "foo:bar",
            "host[1:3]:22",
            "[host]:22",
            "jara[1:3]:22",
        ):
            with self.subTest(target=target):
                expected = split_host_pattern(target)
                with mock.patch.dict(sys.modules, {"ansible.inventory.manager": None}):
                    self.assertEqual(_split_target_tokens(target), expected)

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
        """段内仍为完整 token 的非法正则 fail-closed；``~[`` 按 Ansible 切分口径。

        对齐 ``split_host_pattern`` 后：``~[`` 会被切成 ``~``（Ansible 实际匹配
        全部主机，见 ``_match_one_pattern``），因此按台数计 200 而不是非法正则；
        ``~[a`` 切成 ``~`` + ``a``，``a`` 解析不到 fail-closed 拒绝；真正留在一个
        token 里的非法正则（``~(``、``~)``、``~*``）Python 判非法时无法预知
        Ansible 会匹配 0 台还是全部，仍必须按 ``_TargetRegexError`` 拒绝。
        """
        for pattern in ("~(", "~)", "~*"):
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
        self.assertEqual(self._count("~["), (200, ""))
        count, warning = self._count("~[a")
        self.assertIsNone(count)
        self.assertIn("无法在清单中解析", warning)
        self.assertIn("a", warning)
        # 端到端复现口径：5 台清单、max_targets=2，~[ 计 5 台必须返回 2 而不是放行。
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
        self.assertIn("5 台主机", stderr)
        self.assertIn(REJECT_REASON_KEY, extra)


class RegexExclusionUndercountTest(unittest.TestCase):
    """缺陷 ⑥：``!~regex`` 排除段必须与 Ansible 同口径用 ``re.match``（段首锚定）。

    Ansible ``_match_list`` 对 ``~regex`` 用 ``pattern.match(item)``；旧实现用
    ``re.search``，对正向段是超集（最多多算），对 ``!`` 排除段却是超集命中 →
    多排除 → 少算主机 → max_targets fail-open。下表 8 行以真实
    ``ansible --list-hosts`` 为准，guard 计数不得少于 Ansible 实际台数。
    """

    _HOSTS = ["local{}".format(i) for i in range(1, 6)]
    _INVENTORY = {
        "hosts": _HOSTS,
        "hosts_by_group": {
            "local_grp": [{"name": host} for host in _HOSTS],
            "grp_a": [{"name": host} for host in ("local1", "local2")],
        },
        "hosts_addr_map": {},
    }
    _UNGROUPED_INVENTORY = {
        "hosts": [*_HOSTS, "solo1"],
        "hosts_by_group": {
            "local_grp": [{"name": host} for host in _HOSTS],
            "grp_a": [{"name": host} for host in ("local1", "local2")],
        },
        "hosts_addr_map": {},
    }
    # (target, 真实 ansible --list-hosts 主机数)
    _ANSIBLE_TABLE = (
        ("!~grp", 3),
        ("all:!~grp", 3),
        ("!~_grp", 5),
        ("all:!~_grp", 5),
        ("!~_grp:local1", 1),
        ("!~1", 5),
        ("all:!~1", 5),
        ("!~1:local1", 1),
    )

    def _count(self, target, inventory=None):
        inv = inventory if inventory is not None else self._INVENTORY
        with mock.patch("common.inventory_utils.get_raw_inventory", return_value=inv):
            return _target_host_count(target)

    def test_regex_matching_implicit_all_and_ungrouped_groups(self):
        """Ansible 隐式组 ``all`` / ``ungrouped`` 必须纳入 ``~regex`` 候选集合。

        `solo1` 不属于任何普通组，是 `ungrouped` 成员；`~a`/`~al`/`~all`/`~^a`
        命中隐式 `all` 组，`~u`/`~ungrouped`/`~^u` 命中隐式 `ungrouped` 组。
        以真实 ``ansible --list-hosts`` 为准，guard 计数不得少于实际台数。
        """
        for target, ansible_count in (
            ("~a", 6),
            ("~al", 6),
            ("~all", 6),
            ("~^a", 6),
            ("~u", 1),
            ("~ungrouped", 1),
            ("~^u", 1),
            ("~^ungrouped", 1),
            ("~solo", 1),
            ("~^solo1$", 1),
        ):
            with self.subTest(target=target):
                count, warning = self._count(target, self._UNGROUPED_INVENTORY)
                self.assertEqual(warning, "")
                self.assertIsNotNone(count)
                self.assertGreaterEqual(
                    count,
                    ansible_count,
                    "target={!r} guard 计数 {} < Ansible 实际 {}".format(
                        target, count, ansible_count
                    ),
                )

    def test_regex_implicit_groups_override_same_named_entries(self):
        """显式同名 ``all``/``ungrouped`` 键不得遮蔽隐式组语义。"""
        inventory = {
            # 显式 all 只列了 5 台；隐式 all 仍是全部 6 台（含 solo1）。
            "hosts": [*self._HOSTS, "solo1"],
            "hosts_by_group": {
                "all": [{"name": host} for host in self._HOSTS],
                "ungrouped": [],
                "local_grp": [{"name": host} for host in self._HOSTS],
            },
            "hosts_addr_map": {},
        }
        for target, expected in (("~all", 6), ("~a", 6), ("~u", 1)):
            with self.subTest(target=target):
                count, warning = self._count(target, inventory)
                self.assertEqual(warning, "")
                self.assertGreaterEqual(count, expected)

    def test_regex_implicit_all_over_limit_rejected_e2e(self):
        """端到端：5 台清单、max_targets=2，``~a`` 命中隐式 all 组必须 rc=2。"""
        for target in ("~a", "~al", "~all", "~^a"):
            with self.subTest(target=target):
                extra = _clean_extra(target)
                with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "2"}):
                    rc, stderr = _call_guard(
                        apply_clean_guard,
                        extra,
                        ["clean", "--yes", target, "/tmp/x"],
                        count_inventory=self._INVENTORY,
                    )
                self.assertEqual(rc, 2)
                self.assertIn("5 台主机", stderr)
                self.assertIn("上限 2", stderr)
                self.assertIn(REJECT_REASON_KEY, extra)

    def test_exclusion_regex_rows_match_or_overcount_ansible(self):
        """8 行复核表：guard 计数必须 >= Ansible 实际台数（undercount 即 fail-open）。"""
        for target, ansible_count in self._ANSIBLE_TABLE:
            with self.subTest(target=target):
                count, warning = self._count(target)
                self.assertEqual(warning, "")
                self.assertIsNotNone(count)
                self.assertGreaterEqual(
                    count,
                    ansible_count,
                    "target={!r} guard 计数 {} < Ansible 实际 {}（排除段 undercount）".format(
                        target, count, ansible_count
                    ),
                )

    def test_exclusion_regex_over_limit_rejected_e2e(self):
        """端到端：5 台清单、max_targets=2，``!~_grp`` 必须 rc=2 而不是放行。"""
        for target, expected in (("!~_grp", 5), ("!~grp", 3), ("!~1:local1", 1)):
            with self.subTest(target=target):
                extra = _clean_extra(target)
                with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "2"}):
                    rc, stderr = _call_guard(
                        apply_clean_guard,
                        extra,
                        ["clean", "--yes", target, "/tmp/x"],
                        count_inventory=self._INVENTORY,
                    )
                if expected > 2:
                    self.assertEqual(rc, 2)
                    self.assertIn("{} 台主机".format(expected), stderr)
                    self.assertIn("上限 2", stderr)
                    self.assertIn(REJECT_REASON_KEY, extra)
                else:
                    # 1 台在 limit=2 内：确认没有误拦。
                    self.assertIsNone(rc)
                    self.assertEqual(stderr, "")

    def test_broadcast_classification_unchanged(self):
        """``is_broadcast_target`` 只看段首 ``~``，与匹配语义无关，口径不变。"""
        self.assertTrue(is_broadcast_target("!~_grp"))
        self.assertTrue(is_broadcast_target("all:!~grp"))
        # 按 `` ,:&! `` 分段后段首为 ``~`` 即广播，与匹配函数无关。
        self.assertTrue(is_broadcast_target("local1,!~grp"))

    def test_differential_against_ansible_inventory_manager(self):
        """100+ 组 ``~regex`` × 操作符 × 分隔符与 ansible-core 交叉验证。

        只断言 guard 计数 **不少于** Ansible 实际台数（undercount 是 fail-open，
        不可接受）；overcount 是安全方向，允许但本组用例应恰好相等。
        清单含一个不属于任何普通组的 `solo1`，用于覆盖隐式 `ungrouped` 组；
        正则组包含只命中隐式 ``all``/``ungrouped`` 前缀的 ``~a``/``~al``/
        ``~all``/``~u``/``~^a``。
        """
        from ansible.inventory.manager import InventoryManager
        from ansible.parsing.dataloader import DataLoader

        ini = "\n".join(
            [
                "solo1",
                "[local_grp]",
                *self._HOSTS,
                "[grp_a]",
                "local1",
                "local2",
                "",
            ]
        )
        regexes = (
            "~grp",
            "~_grp",
            "~1",
            "~local",
            "~^local[12]$",
            "~grp_a$",
            "~local_grp",
            "~^local5$",
            "~[23]",
            "~local[34]",
            "~a",
            "~al",
            "~all",
            "~u",
            "~^a",
            "~ungrouped",
        )
        forms = (
            "{r}",
            "!{r}",
            "&{r}",
            "all:!{r}",
            "all:&{r}",
            "local1,{r}",
            "local1:!{r}",
            "local1,&{r}",
        )
        patterns = [form.format(r=regex) for regex in regexes for form in forms]
        self.assertGreaterEqual(len(patterns), 100)
        with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fp:
            fp.write(ini)
            inventory_path = fp.name
        try:
            manager = InventoryManager(loader=DataLoader(), sources=[inventory_path])
            for pattern in patterns:
                with self.subTest(pattern=pattern):
                    ansible_count = len(manager.get_hosts(pattern))
                    with mock.patch(
                        "common.inventory_utils.get_raw_inventory",
                        return_value=self._UNGROUPED_INVENTORY,
                    ):
                        count, warning = _target_host_count(pattern)
                    self.assertEqual(warning, "")
                    self.assertIsNotNone(count)
                    self.assertGreaterEqual(
                        count,
                        ansible_count,
                        "pattern={!r} guard 计数 {} < Ansible 实际 {}".format(
                            pattern, count, ansible_count
                        ),
                    )
        finally:
            os.unlink(inventory_path)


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
        # 交集段必须是独立段（`:`/`,` 分隔后段首为 `&`）；写在主机名中间的
        # `jara1&jara2` 整段是一个字面主机名，解析不到 fail-closed 拒绝。
        self.assertEqual(self._count("jara1:&jara1"), (1, ""))
        self.assertEqual(self._count("jara1:&jara2"), (0, ""))
        count, warning = self._count("jara1&jara2")
        self.assertIsNone(count)
        self.assertIn("无法在清单中解析", warning)
        self.assertIn("jara1&jara2", warning)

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


class OperatorEmbeddedTargetTest(unittest.TestCase):
    """复核表：``&``/``!`` 不参与切分；段内运算符解析不到必须 fail-closed。

    5 台清单 ``local1..local5``（``grp_a`` 含全部 5 台）。旧实现把 ``&``/``!``
    当下一段前缀保留，对下表 7 种写法少算主机数；新实现对齐 Ansible
    ``split_host_pattern`` + ``order_patterns``：

    - 可解析的 ``!local1`` = 4、``!local1:!local2`` = 3 与 Ansible 实际一致；
    - 段内带 ``&``/``!`` 的整段是一个字面主机模式（Ansible 匹配不到会忽略
      该 pattern，从而回退到 all/其它段），guard 必须按未知 token 拒绝
      （返回码 2），绝不能算成 0 或 1 台放行。``local1&local2,local3`` 的
      其它段即使可解析也必须整体拒绝。
    """

    INVENTORY = {
        "hosts": ["local{}".format(i) for i in range(1, 6)],
        "hosts_by_group": {
            "grp_a": [{"name": "local{}".format(i)} for i in range(1, 6)],
        },
        "hosts_addr_map": {},
    }

    def _count(self, target):
        with mock.patch("common.inventory_utils.get_raw_inventory", return_value=self.INVENTORY):
            return _target_host_count(target)

    def test_resolvable_rows_match_ansible_counts(self):
        self.assertEqual(self._count("!local1"), (4, ""))
        self.assertEqual(self._count("!local1:!local2"), (3, ""))

    def test_embedded_operator_rows_rejected_fail_closed(self):
        for target, literal in (
            ("!local1&local2", "local1&local2"),
            ("!grp_a!local1", "grp_a!local1"),
            ("!all&all", "all&all"),
            ("!local1!local1", "local1!local1"),
            ("local1&local2,local3", "local1&local2"),
        ):
            with self.subTest(target=target):
                count, warning = self._count(target)
                self.assertIsNone(count)
                self.assertIn("无法在清单中解析", warning)
                self.assertIn(literal, warning)

    def test_embedded_operator_rows_rejected_by_clean_and_archive_guards(self):
        for target, _literal in (
            ("!local1&local2", "local1&local2"),
            ("!grp_a!local1", "grp_a!local1"),
            ("!all&all", "all&all"),
            ("!local1!local1", "local1!local1"),
            ("local1&local2,local3", "local1&local2"),
        ):
            with self.subTest(target=target):
                with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "4"}):
                    extra = _clean_extra(target)
                    rc, stderr = _call_guard(
                        apply_clean_guard,
                        extra,
                        ["clean", "--yes", target, "/tmp/x"],
                        count_inventory=self.INVENTORY,
                    )
                self.assertEqual(rc, 2)
                self.assertIn("无法在清单中解析", stderr)
                self.assertIn(REJECT_REASON_KEY, extra)
                self.assertNotEqual(extra.get("confirm"), "true")
                extra = _archive_extra(target=target, remove_source="true")
                rc, stderr = _call_guard(
                    apply_archive_guard,
                    extra,
                    ["archive", "--yes", target, "/tmp/old", "/tmp/old.tar.gz"],
                    count_inventory=self.INVENTORY,
                )
                self.assertEqual(rc, 2)
                self.assertIn("无法在清单中解析", stderr)
                self.assertIn(REJECT_REASON_KEY, extra)

    def test_embedded_operator_targets_are_broadcast(self):
        """无普通选中段（``!...``/``&...``）同时按广播要求 ``--yes``。"""
        for target in (
            "!local1&local2",
            "!grp_a!local1",
            "!all&all",
            "!local1!local1",
        ):
            with self.subTest(target=target):
                self.assertTrue(is_broadcast_target(target))
        # 有普通选中段的列表不是广播；随后被未知 token 校验拒绝。
        self.assertFalse(is_broadcast_target("local1&local2,local3"))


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


class AnsibleSplitDifferentialTest(unittest.TestCase):
    """用 CI 的 ansible-core ``split_host_pattern`` + ``order_patterns`` 交叉验证。

    不自己复刻切分/排序规则：token 必须与 ``split_host_pattern`` 完全一致，
    计数必须与按 ``order_patterns`` 顺序应用集合运算的结果一致。
    """

    _HOSTS = ["local{}".format(i) for i in range(1, 6)]
    _GROUPS = {
        "grp_a": {"local1", "local2", "local3"},
        "jar_b": {"local4", "local5"},
    }
    _INVENTORY = {
        "hosts": _HOSTS,
        "hosts_by_group": {
            group: [{"name": host} for host in sorted(hosts)] for group, hosts in _GROUPS.items()
        },
        "hosts_addr_map": {},
    }

    _PATTERNS = (
        "",
        "   ",
        ",",
        ":",
        ",,",
        " , ",
        "::,,",
        ",:&!,",
        "&&",
        "!",
        "local1",
        "local1,local2",
        "local1:local2",
        " all , local2 ",
        "!local1",
        "!local1:!local2",
        "!local1&local2",
        "!grp_a!local1",
        "!all&all",
        "!local1!local1",
        "local1&local2,local3",
        "all:!local1",
        "grp_a:&local1",
        "grp_a,&local1",
        "10.108.232.134",
        "10.108.232.134:22",
        "2001:db8::1",
        "[::1]:22",
        "[host]:22",
        "jara[1:5]",
        "jara[1:3]:22",
        "jara[1:3],jar_a",
        "jara[1",
        "h1: h2 & h3!h4",
        "~.",
        "~^local[12]$",
        "local*",
        "local?",
    )

    _COUNT_PATTERNS = (
        "local1",
        "local1,local2",
        "local1:local2",
        "all",
        "all:!local1",
        "!local1",
        "!local1:!local2",
        "grp_a",
        "grp_a:&local1",
        "local1:&local2",
        "local1:&grp_a",
        "local1:&local1",
        "jar_b:&local4",
        "local1,!local2",
        "!local1,local2",
        "local1,local2,!local1",
    )

    @classmethod
    def _resolve(cls, token: str) -> set[str]:
        if token.lower() == "all":
            return set(cls._HOSTS)
        if token in cls._GROUPS:
            return set(cls._GROUPS[token])
        return {token} if token in cls._HOSTS else set()

    @classmethod
    def _expected_count(cls, pattern: str) -> int:
        from ansible.inventory.manager import order_patterns, split_host_pattern

        result: set[str] = set()
        for token in order_patterns(split_host_pattern(pattern)):
            if token.startswith("!"):
                result -= cls._resolve(token[1:])
            elif token.startswith("&"):
                result &= cls._resolve(token[1:])
            else:
                result |= cls._resolve(token)
        return len(result)

    def test_tokens_match_ansible_split_host_pattern(self):
        from ansible.inventory.manager import order_patterns, split_host_pattern

        for pattern in self._PATTERNS:
            with self.subTest(pattern=pattern):
                tokens = _split_target_tokens(pattern)
                expected = split_host_pattern(pattern)
                self.assertEqual(tokens, expected)
                self.assertEqual(order_patterns(tokens), order_patterns(expected))

    def test_counts_match_ansible_order_patterns(self):
        for pattern in self._COUNT_PATTERNS:
            with self.subTest(pattern=pattern):
                with mock.patch(
                    "common.inventory_utils.get_raw_inventory", return_value=self._INVENTORY
                ):
                    self.assertEqual(
                        _target_host_count(pattern), (self._expected_count(pattern), "")
                    )


class ResolveTargetTokenDifferentialTest(unittest.TestCase):
    """拆分 ``_resolve_target_token`` 前后的逐 token 差分测试（零行为变化证据）。

    参考实现保留拆分前逐字逻辑；对覆盖全部分支的 token 列表逐条断言
    ``(命中集合, 是否解析成功)`` 完全一致，非法正则抛同类型同消息的
    :class:`_TargetRegexError`。可由 Ansible 表达的直接/正则/通配符 token
    再与 ``ansible.inventory.manager.InventoryManager`` 真实语义交叉验证，
    确认 ``~regex`` 用 ``re.match``（段首锚定）且组候选含隐式
    ``all``/``ungrouped``。
    """

    _HOSTS = {"local1", "local2", "local3", "local4", "local5", "solo1"}
    _HOSTS_BY_GROUP = {
        "local_grp": [{"name": "local{}".format(i)} for i in range(1, 6)],
        "grp_a": [{"name": "local1"}, {"name": "local2"}],
        "empty_grp": [],
    }
    _ADDR_MAP = {
        "local1": "10.0.0.1",
        "local2": "10.0.0.2",
        "local3": "10.0.0.3",
        "local4": "10.0.0.4",
        "local5": "10.0.0.5",
    }
    _TOKENS = (
        # all / 组名 / 主机 / IP
        "all",
        "ALL",
        "local_grp",
        "grp_a",
        "empty_grp",
        "local1",
        "solo1",
        "10.0.0.1",
        "10.0.0.2",
        "10.9.9.9",
        # 段首 ~ 正则（含隐式 all/ungrouped 组与段首锚定用例）
        "~grp",
        "~_grp",
        "~1",
        "~local",
        "~^local[12]$",
        "~grp_a$",
        "~local_grp",
        "~^local5$",
        "~[23]",
        "~local[34]",
        "~a",
        "~al",
        "~all",
        "~u",
        "~^a",
        "~ungrouped",
        "~^u",
        "~^ungrouped",
        "~solo",
        "~^solo1$",
        "~no-such-host",
        "~.",
        "~",
        # 通配符
        "*",
        "local*",
        "local?",
        "local[12]",
        "grp_*",
        "empty_*",
        "nomatch*",
        # 未知 / 空串
        "typo",
        "no-such-host",
        "",
        # 非法正则（应抛 _TargetRegexError）
        "~(",
        "~)",
        "~*",
        "~[",
    )

    @staticmethod
    def _reference_resolve_target_token(token, all_hosts, hosts_by_group, addr_map):
        """拆分前 ``_resolve_target_token`` 的逐字参考实现。"""
        if token.lower() == "all":
            return set(all_hosts), True
        if token in hosts_by_group:
            return _group_hosts(hosts_by_group, token), True
        if token in all_hosts or token in addr_map:
            return {token}, True
        if token in addr_map.values():
            return {name for name, addr in addr_map.items() if addr == token}, True
        if token.startswith("~"):
            try:
                pattern = re.compile(token[1:])
            except re.error as exc:
                raise _TargetRegexError(
                    "目标正则无法解析（{}）：{}，无法确认目标主机数，拒绝执行".format(token, exc)
                ) from exc
            regex_hosts = {name for name in all_hosts if pattern.match(name)}
            candidates = _regex_group_candidates(all_hosts, hosts_by_group)
            for group, members in candidates.items():
                if pattern.match(group):
                    regex_hosts.update(members)
            return regex_hosts, True
        if any(ch in token for ch in "*?["):
            matched = False
            hosts = set()
            for group in fnmatch.filter(hosts_by_group, token):
                hosts.update(_group_hosts(hosts_by_group, group))
                matched = True
            for name in fnmatch.filter(all_hosts, token):
                hosts.add(name)
                matched = True
            return hosts, matched
        return set(), False

    def _resolve(self, token):
        return _resolve_target_token(token, set(self._HOSTS), self._HOSTS_BY_GROUP, self._ADDR_MAP)

    def test_tokens_match_pre_split_reference(self):
        for token in self._TOKENS:
            with self.subTest(token=token):
                try:
                    expected = self._reference_resolve_target_token(
                        token, set(self._HOSTS), self._HOSTS_BY_GROUP, self._ADDR_MAP
                    )
                except _TargetRegexError as exc:
                    with self.assertRaises(_TargetRegexError) as ctx:
                        self._resolve(token)
                    self.assertEqual(str(ctx.exception), str(exc))
                else:
                    self.assertEqual(self._resolve(token), expected)

    def test_expected_outcomes_by_category(self):
        """显式断言各分类的 (命中集合, 是否解析成功)，防止参考实现与实现同错。"""
        expected = {
            "all": (set(self._HOSTS), True),
            "ALL": (set(self._HOSTS), True),
            "local_grp": ({"local1", "local2", "local3", "local4", "local5"}, True),
            "grp_a": ({"local1", "local2"}, True),
            "empty_grp": (set(), True),
            "local1": ({"local1"}, True),
            "solo1": ({"solo1"}, True),
            "10.0.0.1": ({"local1"}, True),
            "10.0.0.2": ({"local2"}, True),
            "10.9.9.9": (set(), False),
            # 隐式 all / ungrouped 组与段首锚定：~a 命中 all，~u 命中 ungrouped。
            "~a": (set(self._HOSTS), True),
            "~u": ({"solo1"}, True),
            "~^local[12]$": ({"local1", "local2"}, True),
            "~no-such-host": (set(), True),
            "~": (set(self._HOSTS), True),
            "*": (set(self._HOSTS), True),
            "local*": ({"local1", "local2", "local3", "local4", "local5"}, True),
            "local?": ({"local1", "local2", "local3", "local4", "local5"}, True),
            "local[12]": ({"local1", "local2"}, True),
            "grp_*": ({"local1", "local2"}, True),
            "empty_*": (set(), True),
            "nomatch*": (set(), False),
            "typo": (set(), False),
            "": (set(), False),
        }
        for token, want in expected.items():
            with self.subTest(token=token):
                self.assertEqual(self._resolve(token), want)
        for token in ("~(", "~)", "~*", "~["):
            with self.subTest(token=token):
                with self.assertRaises(_TargetRegexError):
                    self._resolve(token)

    def test_cross_validate_with_ansible_inventory_manager(self):
        """与 ansible-core 真实语义交叉验证直接命中 / ~regex / 通配符。"""
        from ansible.inventory.manager import InventoryManager
        from ansible.parsing.dataloader import DataLoader

        ini = "\n".join(
            [
                "solo1",
                "[local_grp]",
                "local1",
                "local2",
                "local3",
                "local4",
                "local5",
                "[grp_a]",
                "local1",
                "local2",
                "",
            ]
        )
        tokens = (
            "all",
            "local_grp",
            "grp_a",
            "local1",
            "solo1",
            "~grp",
            "~_grp",
            "~1",
            "~local",
            "~^local[12]$",
            "~grp_a$",
            "~local_grp",
            "~^local5$",
            "~local[34]",
            "~a",
            "~al",
            "~all",
            "~u",
            "~^a",
            "~ungrouped",
            "~^u",
            "~^ungrouped",
            "~solo",
            "~^solo1$",
            "~.",
            "~",
            "*",
            "local*",
            "local?",
            "grp_*",
        )
        with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fp:
            fp.write(ini)
            inventory_path = fp.name
        try:
            manager = InventoryManager(loader=DataLoader(), sources=[inventory_path])
            for token in tokens:
                with self.subTest(token=token):
                    expected = {host.name for host in manager.get_hosts(token)}
                    hosts, resolved = self._resolve(token)
                    self.assertTrue(resolved)
                    self.assertEqual(hosts, expected)
        finally:
            os.unlink(inventory_path)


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


class ArchiveTransferSourceGuardTest(unittest.TestCase):
    """带 transfer_to 时 src 会被读出并推到别的主机：必须与 fetch 的 src_path 同口径。"""

    def _run(self, extra, argv, *, stderr=None):
        return _call_guard(
            apply_archive_guard, extra, argv, count_inventory=_inventory(2), stderr=stderr
        )

    def _argv(self, src, *flags):
        return [
            "archive",
            "jara1",
            src,
            "/tmp/old.tar.gz",
            "transfer_to=jara2",
            "transfer_dest=/tmp/arch/",
            *flags,
        ]

    def test_transfer_to_rejects_system_source_paths_even_with_yes(self):
        for src in (
            "/etc/hosts",
            "/etc/passwd",
            "/etc/cron.d",
            "/usr/local/bin/x",
            "/boot/vmlinuz",
            "/proc/self/environ",
            "/root/x",
            "//etc/hosts",
            "/var/spool/cron",
            "/var/spool/cron/root",
            "/var/spool/at/jobs/x",
        ):
            for flags in ((), ("--yes",)):
                with self.subTest(src=src, flags=flags):
                    extra = _archive_extra(
                        src=src, transfer_to="local2", transfer_dest="/tmp/arch/"
                    )
                    rc, stderr = self._run(extra, self._argv(src, *flags))
                    self.assertEqual(rc, 2)
                    self.assertIn(REJECT_REASON_KEY, extra)
                    self.assertIn("transfer_to", stderr)
                    self.assertIn("fetch", stderr)
                    self.assertIn("系统目录", stderr)

    def test_transfer_to_rejects_sensitive_source_paths_even_with_yes(self):
        for src in (
            "/root/.ssh",
            "/root/.ssh/id_rsa",
            "/home/app/.ssh/authorized_keys",
            "/home/app/.bashrc",
            "/home/app/.profile",
            "/home/app/.netrc",
            "/home/app/.my.cnf",
        ):
            for flags in ((), ("--yes",)):
                with self.subTest(src=src, flags=flags):
                    extra = _archive_extra(
                        src=src, transfer_to="local2", transfer_dest="/tmp/arch/"
                    )
                    rc, stderr = self._run(extra, self._argv(src, *flags))
                    self.assertEqual(rc, 2)
                    self.assertIn(REJECT_REASON_KEY, extra)
                    self.assertIn("transfer_to", stderr)
                    self.assertIn("fetch", stderr)
                    self.assertIn("敏感", stderr)

    def test_transfer_to_allows_work_root_source_without_yes(self):
        for src in ("/tmp/x", "/projects/mpass/x", "/home/app/x", "/var/tmp/x"):
            with self.subTest(src=src):
                extra = _archive_extra(src=src, transfer_to="local2", transfer_dest="/tmp/arch/")
                rc, _stderr = self._run(extra, self._argv(src))
                self.assertIsNone(rc)
                self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_without_transfer_to_still_allows_system_source(self):
        for src in ("/etc/passwd", "/root/.ssh"):
            with self.subTest(src=src):
                extra = _archive_extra(src=src, remove_source="false")
                rc, _stderr = self._run(
                    extra, ["archive", "jara1", src, "/tmp/old.tar.gz", "--yes"]
                )
                self.assertIsNone(rc)
                self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_transfer_to_rejects_glob_source_patterns(self):
        """F2：archive 模块原生 glob 展开，带 transfer_to 时源路径禁止通配符。"""
        for src in (
            "/etc*",
            "/u?r",
            "/home/u/.ss*",
            "/var/spool/cro*",
            "/etc/[a-z]*",
            "/tmp/x[0-9]",
            "/tmp/x{a,b}",
        ):
            with self.subTest(src=src):
                extra = _archive_extra(src=src, transfer_to="local2", transfer_dest="/tmp/arch/")
                rc, stderr = self._run(extra, self._argv(src))
                self.assertEqual(rc, 2)
                self.assertIn(REJECT_REASON_KEY, extra)
                self.assertIn("transfer_to", stderr)
                self.assertIn("fetch", stderr)
                self.assertIn("通配符", stderr)
                self.assertIn("glob", stderr)

    def test_without_transfer_to_glob_source_still_allowed(self):
        """不带 transfer_to 的本机归档保留既有 glob 行为（不扩大拒绝面）。"""
        for src in ("/tmp/x*", "/etc*"):
            with self.subTest(src=src):
                extra = _archive_extra(src=src, remove_source="false")
                rc, _stderr = self._run(
                    extra, ["archive", "jara1", src, "/tmp/old.tar.gz", "--yes"]
                )
                self.assertIsNone(rc)
                self.assertNotIn(REJECT_REASON_KEY, extra)


class CleanGlobBypassGuardTest(unittest.TestCase):
    """F2：clean 通配符可展开到敏感文件/系统目录，CLI 侧必须提前拒绝。"""

    def _run(self, extra, argv):
        return _call_guard(apply_clean_guard, extra, argv, count_inventory=_inventory(2))

    def test_clean_path_glob_patterns_rejected(self):
        for pattern in (
            "/home/u/.bash*",
            "/home/u/.bashr?",
            "/home/u/.profil?",
            "/home/u/.netr?",
            "/home/u/.my.cn?",
            "/etc*",
            "/u?r",
            "/var/spool/cro*",
        ):
            with self.subTest(clean_path=pattern):
                extra = {"target": "jara1", "clean_path": pattern}
                rc, stderr = self._run(extra, ["clean", "jara1", pattern, "--yes"])
                self.assertEqual(rc, 2)
                self.assertIn(REJECT_REASON_KEY, extra)
                self.assertIn("通配符", stderr)

    def test_clean_dir_mode_glob_patterns_rejected(self):
        for clean_dir in ("/home/u/.bash*", "/etc*", "/home/u/.my.cn?"):
            with self.subTest(clean_dir=clean_dir):
                extra = {
                    "target": "jara1",
                    "clean_dir": clean_dir,
                    "clean_pattern": "*.tmp",
                }
                rc, stderr = self._run(
                    extra,
                    [
                        "clean",
                        "jara1",
                        "clean_dir={}".format(clean_dir),
                        "clean_pattern=*.tmp",
                        "--yes",
                    ],
                )
                self.assertEqual(rc, 2)
                self.assertIn(REJECT_REASON_KEY, extra)
                self.assertIn("通配符", stderr)
        for pattern in (
            ".bash*",
            ".bashr?",
            ".profil?",
            ".netr?",
            ".my.cn?",
            ".bashrc",
            ".bash_profile",
            ".profile",
            ".netrc",
            ".my.cnf",
            ".ssh",
        ):
            with self.subTest(clean_pattern=pattern):
                extra = {
                    "target": "jara1",
                    "clean_dir": "/home/u",
                    "clean_pattern": pattern,
                }
                rc, stderr = self._run(
                    extra,
                    [
                        "clean",
                        "jara1",
                        "clean_dir=/home/u",
                        "clean_pattern={}".format(pattern),
                        "--yes",
                    ],
                )
                self.assertEqual(rc, 2)
                self.assertIn(REJECT_REASON_KEY, extra)
                self.assertIn("通配符", stderr)

    def test_safe_glob_patterns_still_allowed(self):
        for pattern in (
            "/tmp/x/*.tmp",
            "/tmp/cache/*.dat",
            "/home/app/cache/*.tmp",
            "/tmp/x/file?.dat",
        ):
            with self.subTest(clean_path=pattern):
                extra = {"target": "jara1", "clean_path": pattern}
                rc, stderr = self._run(extra, ["clean", "jara1", pattern, "--yes"])
                self.assertIsNone(rc, stderr)
                self.assertNotIn(REJECT_REASON_KEY, extra)
        for clean_dir, pattern in (("/tmp/cache", "*.tmp"), ("/home/u", "*.tmp")):
            with self.subTest(clean_dir=clean_dir, clean_pattern=pattern):
                extra = {
                    "target": "jara1",
                    "clean_dir": clean_dir,
                    "clean_pattern": pattern,
                }
                rc, stderr = self._run(
                    extra,
                    [
                        "clean",
                        "jara1",
                        "clean_dir={}".format(clean_dir),
                        "clean_pattern={}".format(pattern),
                        "--yes",
                    ],
                )
                self.assertIsNone(rc, stderr)
                self.assertNotIn(REJECT_REASON_KEY, extra)


if __name__ == "__main__":
    unittest.main()
