# -*- coding: utf-8 -*-
"""安全评审 P2 回归测试：清单缺失失败关闭 / 非交互清理禁止自动确认。

- ``common.ansible_ops._build_playbook_cmd``：清单文件缺失时必须拒绝执行，
  不能告警后让 Ansible 回退到 ``/etc/ansible/hosts``；只有显式配置
  ``inventory.allow_missing`` 才放行。
- ``common.remote_ops.apply_clean_guard``：非交互环境（cron/CI）没有人工
  确认，必须显式 ``--yes`` 才执行破坏性清理，不能自动确认。
"""

import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import ansible_ops
from common.remote_ops import apply_clean_guard


class MissingInventoryFailClosedTest(unittest.TestCase):
    """P2-a：清单缺失必须失败关闭（可用显式配置覆盖）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="xhm_pb_")
        self.playbook = os.path.join(self.tmp, "pb.yml")
        with open(self.playbook, "w", encoding="utf-8") as handle:
            handle.write("---\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _build(self, inventory, allow_missing=False):
        """在受控环境里拼装命令行，返回 (cmd, error)。"""
        with mock.patch.object(ansible_ops, "get_ansible_bin",
                               return_value="ansible-playbook"), \
                mock.patch.object(ansible_ops, "is_executable", return_value=True), \
                mock.patch.object(ansible_ops, "get_inventory_file",
                                  return_value=inventory), \
                mock.patch.object(ansible_ops, "_allow_missing_inventory",
                                  return_value=allow_missing):
            return ansible_ops._build_playbook_cmd(
                self.playbook, {}, False, False, None, True)

    def test_missing_inventory_refuses(self):
        cmd, error = self._build("/nonexistent/xhm2-hosts.yml")
        self.assertIsNone(cmd)
        self.assertIn("清单", error)

    def test_existing_inventory_passed_as_dash_i(self):
        inventory = os.path.join(self.tmp, "hosts.yml")
        with open(inventory, "w", encoding="utf-8") as handle:
            handle.write("all: {}\n")
        cmd, error = self._build(inventory)
        self.assertEqual(error, "")
        self.assertEqual(cmd[:2], ["ansible-playbook", self.playbook])
        self.assertEqual(cmd[2:4], ["-i", inventory])

    def test_explicit_override_allows_missing_inventory(self):
        cmd, error = self._build("/nonexistent/xhm2-hosts.yml",
                                 allow_missing=True)
        self.assertEqual(error, "")
        self.assertNotIn("-i", cmd)

    def test_override_flag_comes_from_config(self):
        with mock.patch.object(ansible_ops, "get_config", return_value=False):
            self.assertFalse(ansible_ops._allow_missing_inventory())
        with mock.patch.object(ansible_ops, "get_config", return_value="true"):
            self.assertTrue(ansible_ops._allow_missing_inventory())

    def test_run_playbook_does_not_execute_without_inventory(self):
        """端到端确认：清单缺失时不会真正调用 ansible-playbook。"""
        with mock.patch.object(ansible_ops, "get_playbook_op_path",
                               return_value=self.playbook), \
                mock.patch.object(ansible_ops, "get_ansible_bin",
                                  return_value="ansible-playbook"), \
                mock.patch.object(ansible_ops, "is_executable", return_value=True), \
                mock.patch.object(ansible_ops, "get_inventory_file",
                                  return_value="/nonexistent/xhm2-hosts.yml"), \
                mock.patch.object(ansible_ops, "_allow_missing_inventory",
                                  return_value=False), \
                mock.patch.object(ansible_ops, "run_command_rc") as run:
            rc, _out, err = ansible_ops._run_playbook("command", {}, quiet=True)
        self.assertEqual(rc, -1)
        self.assertIn("清单", err)
        run.assert_not_called()


class CleanConfirmNonInteractiveTest(unittest.TestCase):
    """P2-b：非交互环境不得自动确认破坏性 clean。"""

    def _guard(self, argv, isatty):
        # 用普通主机组而非 all：all/* 的广播校验见
        # test_remote_guard_followup.BroadcastTargetTest。
        extra = {"target": "jar_a", "clean_path": "/tmp/*.tmp"}
        stderr = io.StringIO()
        with mock.patch("sys.stdin.isatty", return_value=isatty), \
                redirect_stderr(stderr):
            rc = apply_clean_guard(extra, argv)
        return rc, extra, stderr.getvalue()

    def test_non_interactive_without_yes_refuses(self):
        rc, extra, stderr = self._guard(["clean", "all", "/tmp/*.tmp"], False)
        self.assertEqual(rc, 2)
        self.assertNotEqual(extra.get("confirm"), "true")
        self.assertIn("--yes", stderr)

    def test_non_interactive_with_yes_runs(self):
        rc, extra, _stderr = self._guard(
            ["clean", "all", "/tmp/*.tmp", "--yes"], False)
        self.assertIsNone(rc)
        self.assertEqual(extra["confirm"], "true")

    def test_interactive_without_yes_keeps_pause(self):
        """交互环境仍由 playbook 逐台 pause 确认。"""
        rc, extra, _stderr = self._guard(["clean", "all", "/tmp/*.tmp"], True)
        self.assertIsNone(rc)
        self.assertEqual(extra["confirm"], "false")


if __name__ == "__main__":
    unittest.main()
