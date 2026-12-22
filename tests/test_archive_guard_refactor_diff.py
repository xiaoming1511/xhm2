# -*- coding: utf-8 -*-
"""``apply_archive_guard`` 拆分前后的差分与显式分类回归测试。

拆分前实现逐字保留为 ``_reference_apply_archive_guard``；参数矩阵逐例比对
``(返回码, 调用后 extra_vars 全量, stderr)``，另加不依赖参考实现的显式分类
断言，防止参考实现与实现犯同样的错。
"""

import copy
import io
import os
import sys
import unittest
from contextlib import ExitStack, redirect_stderr
from typing import Sequence
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import remote_ops
from common.remote_ops import (
    REJECT_REASON_KEY,
    _archive_remove_source,
    _check_target_guard,
    _confirm_archive_remove_source,
    _has_yes,
    _reject,
    _reject_unsafe_paths,
    _validate_archive_remove_source,
    apply_archive_guard,
    is_broadcast_target,
)


def _reference_apply_archive_guard(
    extra_vars: dict[str, object], argv: Sequence[str]
) -> int | None:
    """archive 子命令的安全校验（评审 H4 / 后续遗留项）。

    ``remote_archive.yml`` 支持 ``remove_source=true``：打包成功后**递归删除源**。
    一旦请求删除源，就按 clean 的口径校验 src 路径，并强制确认：

    - ``--yes``：跳过逐台 ``pause``；
    - 非交互（cron/CI）且未显式 ``--yes``：拒绝执行并返回退出码 2
      （与 clean 一致，不再自动 confirm）；
    - 交互环境先做一次前置确认，输入非 ``YES`` 即取消并返回退出码 2；
      前置确认通过后仍写 ``confirm=false``，由 playbook 逐台 ``pause``
      （与 clean 的交互行为一致）。

    另外，目标为 ``all``/``*``/通配符/段首 ``~``（正则主机模式）时无论是否
    删除源都要求显式 ``--yes``。

    ``transfer_to`` / ``transfer_dest``（压缩后把包复制到目标主机）与 copy 的
    ``dest_host`` / ``dest_path`` 同口径：``transfer_to`` 广播必须显式
    ``--yes``；``transfer_dest`` 与压缩包落点 ``dest`` 命中用户级敏感路径
    或系统目录拒绝名单（含 ``/var/spool/cron``、``/var/spool/at``）一律拒绝，
    ``--yes`` 不解锁。

    带 ``transfer_to`` 时源文件内容会被读出并推到其他主机，因此 ``src`` 与
    fetch 的 ``src_path`` 同口径：命中用户级敏感路径或系统目录拒绝名单一律
    拒绝且 ``--yes`` 不解锁；不带 ``transfer_to`` 的纯本机归档保留原有行为
    （系统路径仍可打包）。

    Returns:
        None 表示继续执行，否则为应返回的退出码
    """
    deletes_source = _archive_remove_source(extra_vars)
    src = str(extra_vars.get("src") or "")
    # 后续任一路径/确认校验拒绝时，回滚 _check_target_guard 写入的放行标记：
    # 拒绝路径不能残留 _xhm_allow_broadcast。
    had_allow = "_xhm_allow_broadcast" in extra_vars
    prior_allow = extra_vars.get("_xhm_allow_broadcast")

    def _rollback_allow() -> None:
        if had_allow:
            extra_vars["_xhm_allow_broadcast"] = prior_allow
        else:
            extra_vars.pop("_xhm_allow_broadcast", None)

    rc = _check_target_guard(extra_vars, argv, destructive=deletes_source)
    if rc is not None:
        _rollback_allow()
        return rc

    transfer_to = str(extra_vars.get("transfer_to") or "").strip()
    transfer_broadcast = bool(transfer_to) and is_broadcast_target(transfer_to)
    if transfer_broadcast and not _has_yes(argv):
        _rollback_allow()
        return _reject(
            extra_vars,
            "传输目标为广播范围（{!r}），必须显式传 --yes".format(transfer_to),
        )
    rc = _reject_unsafe_paths(
        extra_vars,
        (("transfer_dest", "传输目标路径"), ("dest", "归档输出路径")),
    )
    if rc is not None:
        _rollback_allow()
        return rc

    if transfer_to:
        # fetch 读不出来的系统/敏感路径不能经 archive + transfer_to 读出来外送。
        rc = _reject_unsafe_paths(
            extra_vars,
            (("src", "带 transfer_to 时源路径（与 fetch 的 src_path 同口径）"),),
        )
        if rc is not None:
            _rollback_allow()
            return rc

    if not deletes_source:
        if transfer_broadcast:
            extra_vars["_xhm_allow_broadcast"] = "true"
        return None

    rc = _validate_archive_remove_source(extra_vars, src)
    if rc is not None:
        _rollback_allow()
        return rc
    rc = _confirm_archive_remove_source(extra_vars, argv, src)
    if rc is not None:
        _rollback_allow()
        return rc
    if transfer_broadcast:
        extra_vars["_xhm_allow_broadcast"] = "true"
    return None


#: 差分矩阵各维度取值：4 × 2 × 3 × 3 × 2 × 2 × 2 × 2 = 1152 个组合。
_TARGETS = ("jara1", "all")
_SRCS = ("/tmp/old_data", "/etc/passwd", "/home/app/.ssh/authorized_keys", "relative/path")
_TRANSFER_TOS = ("", "jara2", "all")
_TRANSFER_DESTS = ("", "/tmp/recv/", "/etc/")
_DESTS = ("/tmp/out.tar.gz", "/home/app/.bashrc")
_REMOVE_SOURCES = ("false", "true")
_YES_SUFFIXES = ((), ("--yes",))
_PRESETS = (None, "preset")

MATRIX_COMBINATIONS = (
    len(_TARGETS)
    * len(_SRCS)
    * len(_TRANSFER_TOS)
    * len(_TRANSFER_DESTS)
    * len(_DESTS)
    * len(_REMOVE_SOURCES)
    * len(_YES_SUFFIXES)
    * len(_PRESETS)
)


def _matrix_cases():
    """产出差分矩阵的全部参数组合。"""
    for target in _TARGETS:
        for src in _SRCS:
            for transfer_to in _TRANSFER_TOS:
                for transfer_dest in _TRANSFER_DESTS:
                    for dest in _DESTS:
                        for remove_source in _REMOVE_SOURCES:
                            for yes_suffix in _YES_SUFFIXES:
                                for preset in _PRESETS:
                                    argv = ["archive", target, *yes_suffix]
                                    yield {
                                        "target": target,
                                        "src": src,
                                        "transfer_to": transfer_to,
                                        "transfer_dest": transfer_dest,
                                        "dest": dest,
                                        "remove_source": remove_source,
                                        "argv": argv,
                                        "preset": preset,
                                    }


def _extra_for(case):
    extra = {
        "target": case["target"],
        "src": case["src"],
        "dest": case["dest"],
        "transfer_to": case["transfer_to"],
        "transfer_dest": case["transfer_dest"],
        "remove_source": case["remove_source"],
    }
    if case["preset"] is not None:
        extra["_xhm_allow_broadcast"] = case["preset"]
    return extra


class _GuardTestBase(unittest.TestCase):
    """受控环境调用 guard：非交互、目标主机数固定为 1、不设目标数上限。"""

    def _call(self, guard, extra, argv):
        stderr = io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(mock.patch("sys.stdin.isatty", return_value=False))
            stack.enter_context(
                mock.patch.object(remote_ops, "_target_host_count", return_value=(1, ""))
            )
            stack.enter_context(
                mock.patch.object(remote_ops, "_configured_max_targets", return_value=0)
            )
            stack.enter_context(redirect_stderr(stderr))
            rc = guard(extra, argv)
        return rc, extra, stderr.getvalue()


class ArchiveGuardDifferentialTest(_GuardTestBase):
    """拆分后实现与拆分前参考实现逐例完全一致。"""

    def test_matrix_matches_reference(self):
        seen_allow = 0
        seen_reject = 0
        for index, case in enumerate(_matrix_cases()):
            with self.subTest(index=index, case=case):
                initial = _extra_for(case)
                expected_extra = copy.deepcopy(initial)
                actual_extra = copy.deepcopy(initial)
                expected_rc, expected_extra, expected_stderr = self._call(
                    _reference_apply_archive_guard, expected_extra, case["argv"]
                )
                actual_rc, actual_extra, actual_stderr = self._call(
                    apply_archive_guard, actual_extra, case["argv"]
                )
                self.assertEqual(actual_rc, expected_rc)
                self.assertEqual(actual_extra, expected_extra)
                self.assertEqual(actual_stderr, expected_stderr)
                if actual_rc is None:
                    seen_allow += 1
                else:
                    seen_reject += 1
        self.assertEqual(
            seen_allow + seen_reject,
            MATRIX_COMBINATIONS,
        )
        # 矩阵必须同时覆盖放行与拒绝，避免两边一起退化成恒拒/恒放。
        self.assertGreater(seen_allow, 0)
        self.assertGreater(seen_reject, 0)

    def test_matrix_covers_all_dimensions(self):
        cases = list(_matrix_cases())
        self.assertEqual(len(cases), MATRIX_COMBINATIONS)
        self.assertEqual(MATRIX_COMBINATIONS, 1152)
        self.assertEqual({case["target"] for case in cases}, set(_TARGETS))
        self.assertEqual({case["src"] for case in cases}, set(_SRCS))
        self.assertEqual({case["transfer_to"] for case in cases}, set(_TRANSFER_TOS))
        self.assertEqual({case["transfer_dest"] for case in cases}, set(_TRANSFER_DESTS))
        self.assertEqual({case["dest"] for case in cases}, set(_DESTS))
        self.assertEqual({case["remove_source"] for case in cases}, set(_REMOVE_SOURCES))
        self.assertEqual({tuple(case["argv"][2:]) for case in cases}, set(_YES_SUFFIXES))
        self.assertEqual({case["preset"] for case in cases}, set(_PRESETS))


class ArchiveGuardClassificationTest(_GuardTestBase):
    """不依赖参考实现的显式分类断言：拒绝分支、放行标记与 --yes 边界。"""

    def _assert_rejected(self, extra_base, argv, *, stderr_fragment):
        for preset_value in (None, "preset"):
            with self.subTest(argv=argv, extra=extra_base, preset=preset_value):
                extra = dict(extra_base)
                if preset_value is not None:
                    extra["_xhm_allow_broadcast"] = preset_value
                rc, extra, stderr = self._call(apply_archive_guard, extra, argv)
                self.assertEqual(rc, 2)
                self.assertIn(REJECT_REASON_KEY, extra)
                self.assertIn(stderr_fragment, stderr)
                if preset_value is None:
                    self.assertNotIn("_xhm_allow_broadcast", extra)
                else:
                    self.assertEqual(extra["_xhm_allow_broadcast"], preset_value)

    def _assert_allowed(self, extra, argv, *, marker):
        rc, extra, stderr = self._call(apply_archive_guard, extra, argv)
        self.assertIsNone(rc, stderr)
        self.assertNotIn(REJECT_REASON_KEY, extra)
        if marker is None:
            self.assertNotIn("_xhm_allow_broadcast", extra)
        else:
            self.assertEqual(extra["_xhm_allow_broadcast"], marker)
        return extra

    def test_every_rejection_branch_returns_2_and_restores_marker(self):
        base = {
            "target": "jara1",
            "src": "/tmp/old",
            "dest": "/tmp/old.tar.gz",
            "transfer_to": "",
            "transfer_dest": "",
            "remove_source": "false",
        }
        cases = (
            # 1. target guard：广播目标未带 --yes
            ({"target": "all"}, ["archive", "all"], "必须显式传 --yes"),
            # 2. transfer 广播未带 --yes
            (
                {"transfer_to": "all", "transfer_dest": "/tmp/recv/"},
                ["archive", "jara1"],
                "传输目标为广播范围",
            ),
            # 3. transfer_dest / dest 拒绝名单（--yes 不解锁）
            (
                {"transfer_to": "jara2", "transfer_dest": "/etc/"},
                ["archive", "jara1", "--yes"],
                "系统目录",
            ),
            (
                {"dest": "/home/app/.bashrc"},
                ["archive", "jara1", "--yes"],
                "敏感",
            ),
            (
                {"dest": "relative/out.tar.gz"},
                ["archive", "jara1", "--yes"],
                "绝对路径",
            ),
            # 4. 带 transfer_to 时 src 拒绝名单（不删源也必须拦）
            (
                {"transfer_to": "jara2", "src": "/etc/passwd"},
                ["archive", "jara1", "--yes"],
                "transfer_to",
            ),
            (
                {"transfer_to": "jara2", "src": "/home/app/.ssh/authorized_keys"},
                ["archive", "jara1", "--yes"],
                "transfer_to",
            ),
            (
                {"transfer_to": "jara2", "src": "relative/path"},
                ["archive", "jara1", "--yes"],
                "transfer_to",
            ),
            # 5. 删源路径校验拒绝（--yes 不解锁）
            (
                {"remove_source": "true", "src": "/etc/passwd"},
                ["archive", "jara1", "--yes"],
                "拒绝删除系统目录",
            ),
            (
                {"remove_source": "true", "src": "/home/app/.bashrc"},
                ["archive", "jara1", "--yes"],
                "敏感路径",
            ),
            (
                {"remove_source": "true", "src": "relative/path"},
                ["archive", "jara1", "--yes"],
                "绝对路径",
            ),
            # 6. 删源确认拒绝：非交互且未带 --yes
            (
                {"remove_source": "true"},
                ["archive", "jara1"],
                "--yes",
            ),
        )
        for overrides, argv, fragment in cases:
            with self.subTest(overrides=overrides, argv=argv):
                extra_base = dict(base)
                extra_base.update(overrides)
                self._assert_rejected(extra_base, argv, stderr_fragment=fragment)

    def test_rejection_after_target_guard_wrote_marker_restores_preset(self):
        """广播目标 + --yes 先写 "true"，后续校验拒绝必须还原调用方预置值。"""
        for overrides, argv in (
            ({"transfer_dest": "/etc/"}, ["archive", "--yes", "all"]),
            ({"src": "/etc/passwd", "transfer_to": "jara2"}, ["archive", "--yes", "all"]),
            ({"src": "/home/app/.bashrc", "remove_source": "true"}, ["archive", "--yes", "all"]),
        ):
            with self.subTest(overrides=overrides):
                extra_base = {
                    "target": "all",
                    "src": "/tmp/old",
                    "dest": "/tmp/old.tar.gz",
                    "transfer_to": "",
                    "transfer_dest": "/tmp/recv/",
                    "remove_source": "false",
                }
                extra_base.update(overrides)
                for preset_value in (None, "preset"):
                    with self.subTest(preset=preset_value):
                        extra = dict(extra_base)
                        if preset_value is not None:
                            extra["_xhm_allow_broadcast"] = preset_value
                        rc, extra, stderr = self._call(apply_archive_guard, extra, argv)
                        self.assertEqual(rc, 2, stderr)
                        self.assertIn(REJECT_REASON_KEY, extra)
                        if preset_value is None:
                            self.assertNotIn("_xhm_allow_broadcast", extra)
                        else:
                            self.assertEqual(extra["_xhm_allow_broadcast"], preset_value)

    def test_allowed_without_transfer_broadcast_does_not_write_marker(self):
        extra = {
            "target": "jara1",
            "src": "/tmp/old",
            "dest": "/tmp/old.tar.gz",
            "transfer_to": "",
            "transfer_dest": "",
            "remove_source": "false",
        }
        result = self._assert_allowed(extra, ["archive", "jara1"], marker=None)
        self.assertNotIn("confirm", result)
        # 不带广播的普通 transfer_to 也不得写放行标记。
        extra = {
            "target": "jara1",
            "src": "/tmp/old",
            "dest": "/tmp/old.tar.gz",
            "transfer_to": "jara2",
            "transfer_dest": "/tmp/recv/",
            "remove_source": "false",
        }
        self._assert_allowed(extra, ["archive", "jara1"], marker=None)

    def test_allowed_transfer_broadcast_with_yes_writes_true_marker(self):
        for remove_source in ("false", "true"):
            with self.subTest(remove_source=remove_source):
                extra = {
                    "target": "jara1",
                    "src": "/tmp/old",
                    "dest": "/tmp/old.tar.gz",
                    "transfer_to": "all",
                    "transfer_dest": "/tmp/recv/",
                    "remove_source": remove_source,
                }
                result = self._assert_allowed(extra, ["archive", "jara1", "--yes"], marker="true")
                if remove_source == "true":
                    self.assertEqual(result["confirm"], "true")

    def test_allowed_target_broadcast_with_yes_writes_true_marker(self):
        for remove_source in ("false", "true"):
            with self.subTest(remove_source=remove_source):
                extra = {
                    "target": "all",
                    "src": "/tmp/old",
                    "dest": "/tmp/old.tar.gz",
                    "transfer_to": "",
                    "transfer_dest": "",
                    "remove_source": remove_source,
                }
                self._assert_allowed(extra, ["archive", "--yes", "all"], marker="true")

    def test_yes_never_unlocks_system_or_sensitive_paths(self):
        """--yes 只解锁广播确认，绝不能解锁系统目录与用户级敏感路径。"""
        sensitive_srcs = (
            "/home/app/.ssh/authorized_keys",
            "/home/app/.bashrc",
            "/home/app/.profile",
            "/home/app/.netrc",
            "/home/app/.my.cnf",
        )
        system_srcs = ("/etc/passwd", "/usr/local/bin/x", "/root/.ssh", "/var/spool/cron/root")
        for src in sensitive_srcs + system_srcs:
            with self.subTest(kind="remove_source", src=src):
                extra = {
                    "target": "jara1",
                    "src": src,
                    "dest": "/tmp/old.tar.gz",
                    "remove_source": "true",
                }
                rc, extra, _stderr = self._call(
                    apply_archive_guard, extra, ["archive", "jara1", "--yes"]
                )
                self.assertEqual(rc, 2)
                self.assertNotIn("_xhm_allow_broadcast", extra)

        for src in sensitive_srcs + system_srcs:
            with self.subTest(kind="transfer_src", src=src):
                extra = {
                    "target": "jara1",
                    "src": src,
                    "dest": "/tmp/old.tar.gz",
                    "transfer_to": "jara2",
                    "transfer_dest": "/tmp/recv/",
                    "remove_source": "false",
                }
                rc, extra, _stderr = self._call(
                    apply_archive_guard, extra, ["archive", "jara1", "--yes"]
                )
                self.assertEqual(rc, 2)
                self.assertNotIn("_xhm_allow_broadcast", extra)

        for path in (
            "/etc/passwd",
            "/var/spool/cron/root",
            "/home/app/.ssh/authorized_keys",
            "/home/app/.bashrc",
        ):
            with self.subTest(kind="dest", path=path):
                extra = {
                    "target": "jara1",
                    "src": "/tmp/old",
                    "dest": path,
                    "remove_source": "false",
                }
                rc, extra, _stderr = self._call(
                    apply_archive_guard, extra, ["archive", "jara1", "--yes"]
                )
                self.assertEqual(rc, 2)
                self.assertNotIn("_xhm_allow_broadcast", extra)

            with self.subTest(kind="transfer_dest", path=path):
                extra = {
                    "target": "jara1",
                    "src": "/tmp/old",
                    "dest": "/tmp/old.tar.gz",
                    "transfer_to": "jara2",
                    "transfer_dest": path,
                    "remove_source": "false",
                }
                rc, extra, _stderr = self._call(
                    apply_archive_guard, extra, ["archive", "jara1", "--yes"]
                )
                self.assertEqual(rc, 2)
                self.assertNotIn("_xhm_allow_broadcast", extra)


if __name__ == "__main__":
    unittest.main()
