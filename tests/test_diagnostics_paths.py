# -*- coding: utf-8 -*-
"""xhm/diagnostics 关键路径：ansible 可执行文件描述、生效路径收集与打印。

文件系统、PATH 探测与各模块的路径配置全部 mock；软链用 tempfile 目录
构造并在用例结束时清理，不依赖本机是否安装 ansible。
"""

import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from xhm import diagnostics


class DescribeAnsibleBinTest(unittest.TestCase):
    """缺失、裸命令名、绝对路径与软链四种展示。"""

    def test_missing_reports_not_found(self):
        with (
            mock.patch(
                "common.ansible_ops.get_ansible_bin",
                return_value="/opt/ansible-current/bin/ansible-playbook",
            ),
            mock.patch("common.ansible_ops.is_executable", return_value=False),
        ):
            text = diagnostics._describe_ansible_bin("playbook")
        self.assertEqual(text, "/opt/ansible-current/bin/ansible-playbook (未找到)")

    def test_absolute_path_without_symlink_returns_name(self):
        path = "/opt/ansible/bin/ansible-playbook"
        with (
            mock.patch("common.ansible_ops.get_ansible_bin", return_value=path),
            mock.patch("common.ansible_ops.is_executable", return_value=True),
            mock.patch.object(os.path, "realpath", return_value=path),
        ):
            self.assertEqual(diagnostics._describe_ansible_bin("playbook"), path)

    def test_symlink_shows_real_target(self):
        work = tempfile.mkdtemp(prefix="xhm_test_diag_")
        self.addCleanup(shutil.rmtree, work, True)
        target = os.path.join(work, "ansible-playbook-2.21")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\n")
        link = os.path.join(work, "ansible-playbook")
        os.symlink(target, link)
        with (
            mock.patch("common.ansible_ops.get_ansible_bin", return_value=link),
            mock.patch("common.ansible_ops.is_executable", return_value=True),
        ):
            text = diagnostics._describe_ansible_bin("playbook")
        # macOS 的 /var -> /private/var 等系统软链会参与 realpath，按真实目标断言
        self.assertEqual(text, "{} -> {}".format(link, os.path.realpath(target)))

    def test_bare_command_resolved_via_which(self):
        with (
            mock.patch("common.ansible_ops.get_ansible_bin", return_value="ansible-playbook"),
            mock.patch("common.ansible_ops.is_executable", return_value=True),
            mock.patch("shutil.which", return_value="/usr/bin/ansible-playbook"),
            mock.patch.object(os.path, "realpath", return_value="/usr/bin/ansible-playbook"),
        ):
            self.assertEqual(diagnostics._describe_ansible_bin("playbook"), "ansible-playbook")

    def test_bare_command_with_real_scope_shows_target(self):
        with (
            mock.patch("common.ansible_ops.get_ansible_bin", return_value="ansible-playbook"),
            mock.patch("common.ansible_ops.is_executable", return_value=True),
            mock.patch("shutil.which", return_value="/usr/bin/ansible-playbook"),
            mock.patch.object(
                os.path, "realpath", return_value="/opt/ansible/2.21/bin/ansible-playbook"
            ),
        ):
            self.assertEqual(
                diagnostics._describe_ansible_bin("playbook"),
                "ansible-playbook -> /opt/ansible/2.21/bin/ansible-playbook",
            )

    def test_bare_command_not_on_path_keeps_name(self):
        with (
            mock.patch("common.ansible_ops.get_ansible_bin", return_value="ansible-playbook"),
            mock.patch("common.ansible_ops.is_executable", return_value=True),
            mock.patch("shutil.which", return_value=None),
            mock.patch.object(os.path, "realpath", return_value="ansible-playbook"),
        ):
            self.assertEqual(diagnostics._describe_ansible_bin("playbook"), "ansible-playbook")


class CollectResolvedPathsTest(unittest.TestCase):
    """收集结果必须覆盖 9 个关键路径，并保持配置值的原样。"""

    def test_collects_all_entries_in_order(self):
        with (
            mock.patch("common.paths.get_repo_root", return_value="/repo"),
            mock.patch("common.paths.get_inventory_base", return_value="/repo/ansible/inventory"),
            mock.patch("common.paths.get_playbook_dir", return_value="/repo/ansible/playbook"),
            mock.patch.object(
                diagnostics,
                "_describe_ansible_bin",
                side_effect=lambda kind: "/bin/ansible-{}".format(kind),
            ),
            mock.patch.dict(
                "modules.deploy.config.__dict__",
                {"JAR_PLAYBOOK": "/pb/jar.yml", "SERVICE_PLAYBOOK": "/pb/service.yml"},
            ),
            mock.patch.dict(
                "modules.report.dpzs_data.config.__dict__", {"DEFAULT_SRC_DIR": "/dpzs/src"}
            ),
            mock.patch.dict(
                "modules.monitor.dispatch_monitor.config.__dict__",
                {"MONITOR_SCRIPT": "/mon/script.py"},
            ),
            mock.patch.dict("modules.monitor.gonghao.config.__dict__", {"BASE_DIR": "/gonghao"}),
        ):
            paths = diagnostics.collect_resolved_paths()

        self.assertEqual(
            paths,
            [
                ("repo_root", "/repo"),
                ("inventory", "/repo/ansible/inventory"),
                ("playbook_dir", "/repo/ansible/playbook"),
                ("ansible_playbook_bin", "/bin/ansible-playbook"),
                ("ansible_inventory_bin", "/bin/ansible-inventory"),
                ("jar_playbook", "/pb/jar.yml"),
                ("service_playbook", "/pb/service.yml"),
                ("dpzs_default_src_dir", "/dpzs/src"),
                ("dispatch_monitor_script", "/mon/script.py"),
                ("gonghao_base_dir", "/gonghao"),
            ],
        )


class PrintResolvedPathsTest(unittest.TestCase):
    def test_prints_header_and_aligned_entries(self):
        entries = [("repo_root", "/repo"), ("inventory", "/repo/ansible/inventory")]
        with mock.patch.object(diagnostics, "collect_resolved_paths", return_value=entries):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                diagnostics.print_resolved_paths()
        out = buffer.getvalue()
        self.assertIn("# 生效路径（配置留空时按仓库根派生）", out)
        self.assertIn("{:<24}: {}".format("repo_root", "/repo"), out)
        self.assertIn("{:<24}: {}".format("inventory", "/repo/ansible/inventory"), out)

    def test_empty_collection_still_prints_header(self):
        with mock.patch.object(diagnostics, "collect_resolved_paths", return_value=[]):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                diagnostics.print_resolved_paths()
        self.assertIn("# 生效路径", buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
