#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""xhm/env_check.py 单测：每项自检的通过/失败分支与汇总退出码。

子进程与 ansible 均为 mock；不执行真实 ansible、不读取真实清单。
"""

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from xhm import env_check as ec


def _completed(stdout=b"", stderr=b"", returncode=0):
    return subprocess.CompletedProcess(
        args=["x"], returncode=returncode, stdout=stdout, stderr=stderr
    )


class PadTest(unittest.TestCase):
    def test_pads_ascii(self):
        self.assertEqual(ec._pad("ab", 5), "ab   ")

    def test_pads_full_width(self):
        # 中文按 2 列计：2 个汉字 = 4 列
        self.assertEqual(ec._pad("中文", 6), "中文  ")

    def test_never_truncates(self):
        self.assertEqual(ec._pad("abcdef", 3), "abcdef")


class CheckRepoTest(unittest.TestCase):
    def test_missing_framework_yaml(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("common.paths.get_repo_root", return_value=tmp):
                ok, name, detail = ec._check_repo()
        self.assertFalse(ok)
        self.assertEqual(name, "仓库根")
        self.assertIn("缺少 framework.yaml", detail)

    def test_existing_framework_yaml(self):
        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, "framework.yaml"), "w").close()
            with mock.patch("common.paths.get_repo_root", return_value=tmp):
                ok, name, detail = ec._check_repo()
        self.assertTrue(ok)
        self.assertEqual(name, "仓库根")
        self.assertEqual(detail, tmp)


class CheckPythonTest(unittest.TestCase):
    # 全部用例显式 mock sys.version_info，不依赖宿主解释器真实版本：
    # 本机 python3 可能是 3.9，CI 上是 3.13.17/3.14，边界判定必须与宿主解耦。

    def test_minimum_version_ok(self):
        with mock.patch.object(sys, "version_info", (3, 13, 17)):
            ok, name, detail = ec._check_python()
        self.assertTrue(ok)
        self.assertEqual(name, "解释器")
        self.assertIn(sys.executable, detail)

    def test_newer_version_ok(self):
        with mock.patch.object(sys, "version_info", (3, 14, 0)):
            ok, _, detail = ec._check_python()
        self.assertTrue(ok)
        self.assertIn(sys.executable, detail)

    def test_old_interpreter(self):
        with mock.patch.object(sys, "version_info", (3, 13, 16)):
            ok, _, detail = ec._check_python()
        self.assertFalse(ok)
        self.assertIn("需要 3.13.17+", detail)

    def test_yaml_missing(self):
        with (
            mock.patch.object(sys, "version_info", (3, 13, 17)),
            mock.patch.dict(sys.modules, {"yaml": None}),
        ):
            ok, _, detail = ec._check_python()
        self.assertFalse(ok)
        self.assertIn("缺少 PyYAML", detail)


class CheckLocaleTest(unittest.TestCase):
    PROBE_OK = _completed(stdout="UTF-8\n".encode())

    def test_utf8_locale_passes(self):
        with (
            mock.patch.object(ec, "get_ansible_env", return_value={"LC_ALL": "C.UTF-8"}),
            mock.patch.object(ec.subprocess, "run", return_value=self.PROBE_OK) as run,
        ):
            ok, name, detail = ec._check_locale()
        self.assertTrue(ok)
        self.assertEqual(name, "UTF-8 locale")
        self.assertIn("C.UTF-8", detail)
        self.assertEqual(run.call_args.kwargs["timeout"], 15)

    def test_effective_locale_falls_back_through_env_chain(self):
        with (
            mock.patch.object(ec, "get_ansible_env", return_value={"LANG": "en_US.UTF-8"}),
            mock.patch.object(ec.subprocess, "run", return_value=self.PROBE_OK),
        ):
            ok, _, detail = ec._check_locale()
        self.assertTrue(ok)
        self.assertIn("en_US.UTF-8", detail)

    def test_unset_locale_rendered(self):
        with (
            mock.patch.object(ec, "get_ansible_env", return_value={}),
            mock.patch.object(ec.subprocess, "run", return_value=_completed(stdout=b"UTF-8")),
        ):
            ok, _, detail = ec._check_locale()
        self.assertTrue(ok)
        self.assertIn("(未设置)", detail)

    def test_non_utf8_locale_fails(self):
        with (
            mock.patch.object(ec, "get_ansible_env", return_value={"LC_ALL": "zh_CN.GBK"}),
            mock.patch.object(ec.subprocess, "run", return_value=_completed(stdout=b"GBK\n")),
        ):
            ok, _, detail = ec._check_locale()
        self.assertFalse(ok)
        self.assertIn("非 UTF-8", detail)
        self.assertIn("GBK", detail)

    def test_empty_probe_output_renders_placeholder(self):
        with (
            mock.patch.object(ec, "get_ansible_env", return_value={}),
            mock.patch.object(ec.subprocess, "run", return_value=_completed(stdout=b"")),
        ):
            ok, _, detail = ec._check_locale()
        self.assertFalse(ok)
        self.assertIn("(空)", detail)

    def test_probe_oserror(self):
        with (
            mock.patch.object(ec, "get_ansible_env", return_value={}),
            mock.patch.object(ec.subprocess, "run", side_effect=OSError("no exec")),
        ):
            ok, _, detail = ec._check_locale()
        self.assertFalse(ok)
        self.assertIn("探测失败", detail)


class AnsibleVersionTest(unittest.TestCase):
    def test_success_first_line(self):
        proc = _completed(stdout=b"ansible-playbook [core 2.15.3]\nsecond line\n")
        with (
            mock.patch.object(ec, "get_ansible_env", return_value={}),
            mock.patch.object(ec.subprocess, "run", return_value=proc),
        ):
            ok, text = ec._ansible_version("/opt/bin/ansible-playbook")
        self.assertTrue(ok)
        self.assertEqual(text, "ansible-playbook [core 2.15.3]")

    def test_empty_stdout(self):
        with (
            mock.patch.object(ec, "get_ansible_env", return_value={}),
            mock.patch.object(ec.subprocess, "run", return_value=_completed(stdout=b"")),
        ):
            ok, text = ec._ansible_version("ansible-playbook")
        self.assertTrue(ok)
        self.assertEqual(text, "(无输出)")

    def test_nonzero_exit_uses_stderr_first_line(self):
        proc = _completed(stderr=b"Permission denied\nmore\n", returncode=126)
        with (
            mock.patch.object(ec, "get_ansible_env", return_value={}),
            mock.patch.object(ec.subprocess, "run", return_value=proc),
        ):
            ok, text = ec._ansible_version("/opt/bin/ansible-playbook")
        self.assertFalse(ok)
        self.assertIn("退出码 126", text)
        self.assertIn("Permission denied", text)

    def test_nonzero_exit_without_stderr(self):
        with (
            mock.patch.object(ec, "get_ansible_env", return_value={}),
            mock.patch.object(ec.subprocess, "run", return_value=_completed(returncode=2)),
        ):
            ok, text = ec._ansible_version("ansible-playbook")
        self.assertFalse(ok)
        self.assertIn("(无 stderr)", text)

    def test_oserror(self):
        with (
            mock.patch.object(ec, "get_ansible_env", return_value={}),
            mock.patch.object(ec.subprocess, "run", side_effect=OSError("boom")),
        ):
            ok, text = ec._ansible_version("ansible-playbook")
        self.assertFalse(ok)
        self.assertIn("调用失败", text)


class ParseVersionTest(unittest.TestCase):
    def test_parses_anchorless_format(self):
        self.assertEqual(ec._parse_version("ansible-playbook [core 2.15.3]"), (2, 15))
        self.assertEqual(ec._parse_version("2.9.0"), (2, 9))

    def test_returns_none_when_unparseable(self):
        self.assertIsNone(ec._parse_version(""))
        self.assertIsNone(ec._parse_version(None))
        self.assertIsNone(ec._parse_version("ansible-playbook [core]"))


class CheckAnsibleTest(unittest.TestCase):
    def test_missing_binary_path(self):
        with mock.patch.object(ec, "get_ansible_bin", return_value="/no/such/ansible-playbook"):
            ok, name, detail = ec._check_ansible("playbook")
        self.assertFalse(ok)
        self.assertEqual(name, "ansible-playbook")
        self.assertIn("文件不存在", detail)

    def test_binary_without_exec_permission(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ansible-inventory")
            with open(path, "w") as handle:
                handle.write("#!/bin/sh\n")
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
            with mock.patch.object(ec, "get_ansible_bin", return_value=path):
                ok, _, detail = ec._check_ansible("inventory")
        self.assertFalse(ok)
        self.assertIn("无执行权限", detail)

    def test_version_probe_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ansible-playbook")
            with open(path, "w") as handle:
                handle.write("#!/bin/sh\n")
            os.chmod(path, 0o755)
            with (
                mock.patch.object(ec, "get_ansible_bin", return_value=path),
                mock.patch.object(ec, "_ansible_version", return_value=(False, "退出码 1，denied")),
            ):
                ok, _, detail = ec._check_ansible("playbook")
        self.assertFalse(ok)
        self.assertIn("退出码 1，denied", detail)

    def test_unparseable_version(self):
        with (
            mock.patch.object(ec, "get_ansible_bin", return_value="ansible-playbook"),
            mock.patch.object(ec, "_ansible_version", return_value=(True, "no digits")),
        ):
            ok, _, detail = ec._check_ansible("playbook")
        self.assertFalse(ok)
        self.assertIn("无法识别版本", detail)

    def test_version_too_old(self):
        with (
            mock.patch.object(ec, "get_ansible_bin", return_value="ansible-playbook"),
            mock.patch.object(ec, "_ansible_version", return_value=(True, "ansible 2.8.7")),
        ):
            ok, _, detail = ec._check_ansible("playbook")
        self.assertFalse(ok)
        self.assertIn("低于 2.9", detail)

    def test_bare_name_resolved_via_which(self):
        with (
            mock.patch.object(ec, "get_ansible_bin", return_value="ansible-playbook"),
            mock.patch.object(
                ec, "_ansible_version", return_value=(True, "ansible-playbook 2.16.1")
            ),
            mock.patch.object(ec.shutil, "which", return_value="/opt/bin/ansible-playbook"),
        ):
            ok, name, detail = ec._check_ansible("playbook")
        self.assertTrue(ok)
        self.assertEqual(name, "ansible-playbook")
        self.assertIn("ansible-playbook 2.16.1", detail)

    def test_explicit_path_reports_realpath(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ansible-playbook")
            with open(path, "w") as handle:
                handle.write("#!/bin/sh\n")
            os.chmod(path, 0o755)
            with (
                mock.patch.object(ec, "get_ansible_bin", return_value=path),
                mock.patch.object(
                    ec, "_ansible_version", return_value=(True, "ansible-playbook 2.16.1")
                ),
            ):
                ok, _, detail = ec._check_ansible("playbook")
        self.assertTrue(ok)
        self.assertIn("ansible-playbook 2.16.1", detail)


class CheckInventoryTest(unittest.TestCase):
    def test_missing_inventory(self):
        with mock.patch.object(ec, "get_inventory_file", return_value="/no/such/hosts.yml"):
            ok, name, detail = ec._check_inventory()
        self.assertFalse(ok)
        self.assertEqual(name, "清单")
        self.assertIn("不存在", detail)

    def test_parse_failure(self):
        with (
            tempfile.NamedTemporaryFile(suffix=".yml") as handle,
            mock.patch.object(ec, "get_inventory_file", return_value=handle.name),
            mock.patch(
                "common.inventory_utils.get_raw_inventory", side_effect=ValueError("bad yaml")
            ),
        ):
            ok, _, detail = ec._check_inventory()
        self.assertFalse(ok)
        self.assertIn("解析失败", detail)

    def test_empty_inventory(self):
        with (
            tempfile.NamedTemporaryFile(suffix=".yml") as handle,
            mock.patch.object(ec, "get_inventory_file", return_value=handle.name),
            mock.patch(
                "common.inventory_utils.get_raw_inventory",
                return_value={"hosts_by_group": {"g1": []}, "hosts": {}},
            ),
        ):
            ok, _, detail = ec._check_inventory()
        self.assertFalse(ok)
        self.assertIn("解析出 0 台主机", detail)

    def test_success_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "hosts.yml")
            open(path, "w").close()
            with (
                mock.patch.object(ec, "get_inventory_file", return_value=path),
                mock.patch(
                    "common.inventory_utils.get_raw_inventory",
                    return_value={"hosts_by_group": {"g1": [], "g2": []}, "hosts": {"h1": {}}},
                ),
            ):
                ok, _, detail = ec._check_inventory()
        self.assertTrue(ok)
        self.assertIn("hosts.yml（2 组 / 1 主机）", detail)


class CollectAndRunTest(unittest.TestCase):
    def test_collect_order(self):
        names = ["repo", "python", "locale", "playbook", "inventory", "inv"]
        check_ansible = mock.patch.object(
            ec, "_check_ansible", side_effect=[(True, names[3], ""), (True, names[4], "")]
        )
        patches = [
            mock.patch.object(ec, "_check_repo", return_value=(True, names[0], "")),
            mock.patch.object(ec, "_check_python", return_value=(True, names[1], "")),
            mock.patch.object(ec, "_check_locale", return_value=(True, names[2], "")),
            check_ansible,
            mock.patch.object(ec, "_check_inventory", return_value=(True, names[5], "")),
        ]
        started = []
        for patcher in patches:
            started.append(patcher.start())
            self.addCleanup(patcher.stop)
        results = ec.collect()
        self.assertEqual([item[1] for item in results], names)
        check_ansible_mock = started[3]
        self.assertEqual(
            [call.args for call in check_ansible_mock.call_args_list],
            [("playbook",), ("inventory",)],
        )

    def test_run_all_pass(self):
        results = [(True, "仓库根", "/repo"), (None, "警告", "detail")]
        with mock.patch.object(ec, "collect", return_value=results):
            code = ec.run(["--anything"])
        self.assertEqual(code, 0)

    def test_run_failure_lists_names(self):
        results = [(True, "仓库根", "/repo"), (False, "清单", "missing")]
        with mock.patch.object(ec, "collect", return_value=results):
            code = ec.run([])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
