# -*- coding: utf-8 -*-
"""Ansible 真实链路 smoke：项目命令构造 → 真实 ansible-playbook。

使用临时 inventory（``localhost ansible_connection=local``）与临时 playbook，
通过 ``common.ansible_ops.run_playbook_checked`` 真正执行 ansible-playbook：

- 成功场景断言输出里出现 playbook 的 marker 与 ``failed=0``；
- 失败场景断言非零退出码被正确转成 ``(False, output)``。

``run_ansible`` 主流程强耦合固定的 JAR 管理 playbook 与资产清单，本批不改生产
逻辑，因此覆盖的是两者共用的执行层 ``common.ansible_ops``。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from unittest import mock

from common import ansible_ops

from . import smoke_helpers as h

_PLAYBOOK_HEADER = "---\n- name: xhm smoke\n  hosts: all\n  gather_facts: false\n  tasks:\n"


@h.smoke_only
class AnsibleSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        exe = ansible_ops.get_ansible_bin("playbook")
        if not ansible_ops.is_executable(exe):
            raise AssertionError(
                "未找到 ansible-playbook（{}）；smoke job 需安装 ansible-core".format(exe)
            )

    def setUp(self):
        self._stack = ExitStack()
        self.addCleanup(self._stack.close)
        self.tmpdir = self._stack.enter_context(
            tempfile.TemporaryDirectory(prefix="xhm_smoke_ansible_")
        )
        self.inventory = os.path.join(self.tmpdir, "inventory.ini")
        with open(self.inventory, "w", encoding="utf-8") as handle:
            handle.write(
                "[smoke]\n"
                "localhost ansible_connection=local ansible_python_interpreter={}\n".format(
                    sys.executable
                )
            )
        self.playbook = os.path.join(self.tmpdir, "smoke_playbook.yml")
        self._env = mock.patch.dict(
            os.environ,
            {
                "ANSIBLE_DISPLAY_OK_HOSTS": "1",
                "ANSIBLE_LOCALHOST_WARNING": "False",
                "ANSIBLE_INVENTORY_UNPARSED_WARNING": "False",
            },
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    def _write_playbook(self, tasks: str) -> None:
        with open(self.playbook, "w", encoding="utf-8") as handle:
            handle.write(_PLAYBOOK_HEADER + tasks)

    def _run(self):
        with (
            mock.patch.object(ansible_ops, "get_playbook_op_path", return_value=self.playbook),
            mock.patch.object(ansible_ops, "get_inventory_file", return_value=self.inventory),
        ):
            return ansible_ops.run_playbook_checked("smoke", {}, timeout=120, quiet=True)

    def test_get_ansible_env_points_at_project_config(self):
        env = ansible_ops.get_ansible_env({})
        self.assertTrue(
            env.get("ANSIBLE_CONFIG", "").endswith(os.path.join("ansible", "ansible.cfg"))
        )

    def test_temp_inventory_is_parsed_by_project_code(self):
        from common.inventory_parser import load_inventory_file

        groups, hosts, _addr_map = load_inventory_file(self.inventory)
        self.assertIn("localhost", hosts)
        self.assertIn("smoke", groups)
        self.assertEqual(groups["smoke"][0]["name"], "localhost")

    def test_debug_playbook_succeeds_with_marker(self):
        self._write_playbook(
            '    - name: emit marker\n      debug:\n        msg: "XHM_SMOKE_ANSIBLE_OK"\n'
        )
        ok, out = self._run()
        self.assertTrue(ok, out)
        self.assertIn("XHM_SMOKE_ANSIBLE_OK", out)
        self.assertIn("failed=0", out)

    def test_failing_playbook_returns_false(self):
        self._write_playbook("    - name: fail\n      command: /bin/false\n")
        ok, out = self._run()
        self.assertFalse(ok)
        self.assertTrue(out.strip())
