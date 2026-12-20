# -*- coding: utf-8 -*-
"""remote 路径判定归一化回归测试。

覆盖两类存量绕过：

1. 相对路径穿越：``../../etc/passwd``、``../etc/passwd``、``./../etc/shadow``
   经 ``posixpath.normpath`` 后仍是相对路径，前缀/正则比对永不命中，guard
   直接放行；修复后相对路径一律 fail-closed 拒绝，文案说明路径必须是绝对
   路径、无法确认相对路径的落点。
2. 大小写：拒绝名单常量是全小写，``/ETC/hosts``、``/Etc/shadow``、
   ``/Users/x/.SSH/id_rsa`` 大小写变体全部绕过；修复后归一化结果先
   ``casefold()`` 再与 ``DENY_SYSTEM_PREFIXES`` / ``DENY_SYSTEM_SUBPATHS`` /
   ``DENY_EXACT_PATHS`` / ``SENSITIVE_PATH_RE`` 比对。

除 guard 层外还包含一条真实链路用例：子进程跑 ``python -m xhm remote fetch``
（临时 YAML 清单 + ``ansible_connection: local``），相对路径源文件必须由 CLI
guard 在 playbook 之前拒绝，不能真的落到控制机。
"""

import io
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

from common import remote_ops
from common.remote_ops import (
    REJECT_REASON_KEY,
    _denied_transfer_path,
    _is_sensitive_path,
    apply_archive_guard,
    apply_clean_guard,
    apply_transfer_guard,
)


def _call_transfer_guard(extra, argv):
    stderr = io.StringIO()
    with ExitStack() as stack:
        stack.enter_context(mock.patch("sys.stdin.isatty", return_value=False))
        stack.enter_context(redirect_stderr(stderr))
        rc = apply_transfer_guard(extra, argv)
    return rc, stderr.getvalue()


def _call_guard_with_target_count(guard, extra, argv):
    stderr = io.StringIO()
    with ExitStack() as stack:
        stack.enter_context(mock.patch("sys.stdin.isatty", return_value=False))
        stack.enter_context(redirect_stderr(stderr))
        stack.enter_context(
            mock.patch.object(remote_ops, "_target_host_count", return_value=(1, ""))
        )
        rc = guard(extra, argv)
    return rc, stderr.getvalue()


def _copy_extra(src_path="/tmp/app.jar", dest_path="/projects/"):
    return {
        "src_host": "jara1",
        "src_path": src_path,
        "dest_host": "jarb1",
        "dest_path": dest_path,
    }


def _fetch_extra(src_path="/data/app.log", dest_path="/tmp/x"):
    return {
        "src_host": "jara1",
        "src_path": src_path,
        "dest": "local",
        "dest_host": "localhost",
        "dest_path": dest_path,
    }


class TransferRelativePathRejectedTest(unittest.TestCase):
    """相对路径穿越在 copy/fetch 的 src_path 与 dest_path 两侧都必须拒绝。"""

    _RELATIVE_PATHS = ("../../etc/passwd", "../etc/passwd", "./../etc/shadow")

    def _assert_relative_rejected(self, extra, argv):
        rc, stderr = _call_transfer_guard(extra, argv)
        self.assertEqual(rc, 2)
        self.assertIn(REJECT_REASON_KEY, extra)
        self.assertIn("绝对路径", stderr)
        self.assertIn("无法确认相对路径的落点", stderr)

    def test_copy_src_relative_path_rejected(self):
        for path in self._RELATIVE_PATHS:
            with self.subTest(src_path=path):
                extra = _copy_extra(src_path=path)
                self._assert_relative_rejected(
                    extra, ["copy", "jara1", path, "jarb1", "/projects/"]
                )

    def test_copy_dest_relative_path_rejected(self):
        for path in self._RELATIVE_PATHS:
            with self.subTest(dest_path=path):
                extra = _copy_extra(dest_path=path)
                self._assert_relative_rejected(
                    extra, ["copy", "jara1", "/tmp/app.jar", "jarb1", path]
                )

    def test_fetch_src_relative_path_rejected(self):
        for path in self._RELATIVE_PATHS:
            with self.subTest(src_path=path):
                extra = _fetch_extra(src_path=path)
                self._assert_relative_rejected(extra, ["fetch", "jara1", path, "/tmp/x"])

    def test_fetch_dest_relative_path_rejected(self):
        for path in self._RELATIVE_PATHS:
            with self.subTest(dest_path=path):
                extra = _fetch_extra(dest_path=path)
                self._assert_relative_rejected(extra, ["fetch", "jara1", "/data/app.log", path])


class TransferCaseInsensitiveRejectedTest(unittest.TestCase):
    """大小写变体的系统目录与用户级敏感路径同样拒绝（src/dest 两侧）。"""

    def _assert_system_rejected(self, extra, argv):
        rc, stderr = _call_transfer_guard(extra, argv)
        self.assertEqual(rc, 2)
        self.assertIn(REJECT_REASON_KEY, extra)
        self.assertIn("系统目录", stderr)

    def _assert_sensitive_rejected(self, extra, argv):
        rc, stderr = _call_transfer_guard(extra, argv)
        self.assertEqual(rc, 2)
        self.assertIn(REJECT_REASON_KEY, extra)
        self.assertIn("敏感", stderr)

    def test_copy_src_case_variants_rejected(self):
        for path in ("/ETC/hosts", "/Etc/shadow"):
            with self.subTest(src_path=path):
                extra = _copy_extra(src_path=path)
                self._assert_system_rejected(extra, ["copy", "jara1", path, "jarb1", "/projects/"])
        extra = _copy_extra(src_path="/Users/x/.SSH/id_rsa")
        self._assert_sensitive_rejected(
            extra, ["copy", "jara1", "/Users/x/.SSH/id_rsa", "jarb1", "/projects/"]
        )

    def test_copy_dest_case_variants_rejected(self):
        for path in ("/ETC/hosts", "/Etc/shadow"):
            with self.subTest(dest_path=path):
                extra = _copy_extra(dest_path=path)
                self._assert_system_rejected(
                    extra, ["copy", "jara1", "/tmp/app.jar", "jarb1", path]
                )
        extra = _copy_extra(dest_path="/Users/x/.SSH/id_rsa")
        self._assert_sensitive_rejected(
            extra, ["copy", "jara1", "/tmp/app.jar", "jarb1", "/Users/x/.SSH/id_rsa"]
        )

    def test_fetch_src_case_variants_rejected(self):
        for path in ("/ETC/hosts", "/Etc/shadow"):
            with self.subTest(src_path=path):
                extra = _fetch_extra(src_path=path)
                self._assert_system_rejected(extra, ["fetch", "jara1", path, "/tmp/x"])
        extra = _fetch_extra(src_path="/Users/x/.SSH/id_rsa")
        self._assert_sensitive_rejected(extra, ["fetch", "jara1", "/Users/x/.SSH/id_rsa", "/tmp/x"])

    def test_fetch_dest_case_variants_rejected(self):
        for path in ("/ETC/hosts", "/Etc/shadow"):
            with self.subTest(dest_path=path):
                extra = _fetch_extra(dest_path=path)
                self._assert_system_rejected(extra, ["fetch", "jara1", "/data/app.log", path])
        extra = _fetch_extra(dest_path="/Users/x/.SSH/id_rsa")
        self._assert_sensitive_rejected(
            extra, ["fetch", "jara1", "/data/app.log", "/Users/x/.SSH/id_rsa"]
        )


class ArchiveTransferSourcePathTest(unittest.TestCase):
    """archive 带 transfer_to 时 src 与 fetch 的 src_path 同口径归一化校验。"""

    _BASE = {
        "target": "jara1",
        "dest": "/tmp/out.tar.gz",
        "remove_source": "false",
        "transfer_to": "local2",
        "transfer_dest": "/tmp/arch/",
    }

    def _run_transfer(self, src):
        extra = dict(self._BASE, src=src)
        argv = [
            "archive",
            "jara1",
            src,
            "/tmp/out.tar.gz",
            "transfer_to=local2",
            "transfer_dest=/tmp/arch/",
        ]
        return _call_guard_with_target_count(apply_archive_guard, extra, argv)

    def test_transfer_to_rejects_relative_source(self):
        for src in ("../../etc/hosts", "../etc/passwd", "./../etc/shadow"):
            with self.subTest(src=src):
                rc, stderr = self._run_transfer(src)
                self.assertEqual(rc, 2)
                self.assertIn("绝对路径", stderr)
                self.assertIn("无法确认相对路径的落点", stderr)

    def test_transfer_to_rejects_case_variant_system_source(self):
        for src in ("/ETC/hosts", "/Etc/shadow"):
            with self.subTest(src=src):
                rc, stderr = self._run_transfer(src)
                self.assertEqual(rc, 2)
                self.assertIn("transfer_to", stderr)
                self.assertIn("fetch", stderr)
                self.assertIn("系统目录", stderr)

    def test_remove_source_case_variant_system_dirs_rejected(self):
        for src in ("/ETC", "/Etc/shadow", "//ETC/hosts", "/TMP"):
            with self.subTest(src=src):
                extra = {
                    "target": "jara1",
                    "src": src,
                    "dest": "/tmp/out.tar.gz",
                    "remove_source": "true",
                }
                rc, stderr = _call_guard_with_target_count(
                    apply_archive_guard,
                    extra,
                    ["archive", "jara1", src, "/tmp/out.tar.gz", "--yes"],
                )
                self.assertEqual(rc, 2)
                self.assertIn(REJECT_REASON_KEY, extra)
                self.assertIn("系统", stderr)


class CleanPathNormalizationTest(unittest.TestCase):
    """clean 的 CLI guard 也必须拒绝相对路径与大小写变体系统目录。"""

    def _run(self, clean_path):
        extra = {"target": "jara1", "clean_path": clean_path}
        return _call_guard_with_target_count(
            apply_clean_guard,
            extra,
            ["clean", "jara1", clean_path, "--yes"],
        )

    def test_case_variant_system_dir_rejected(self):
        rc, stderr = self._run("/ETC")
        self.assertEqual(rc, 2)
        self.assertIn("禁止删除系统目录", stderr)

    def test_relative_path_rejected(self):
        for path in ("../../etc", "../etc", "./../etc"):
            with self.subTest(clean_path=path):
                rc, stderr = self._run(path)
                self.assertEqual(rc, 2)
                self.assertIn("绝对路径", stderr)
                self.assertIn("无法确认相对路径的落点", stderr)

    def test_normal_clean_paths_allowed(self):
        for path in ("/tmp/x", "/projects/x"):
            with self.subTest(clean_path=path):
                rc, _stderr = self._run(path)
                self.assertIsNone(rc)


class TransferAllowedPathsPreservedTest(unittest.TestCase):
    """工作根、近似前缀与 local 主机标记继续放行。"""

    def test_work_roots_and_near_prefix_allowed_both_directions(self):
        for path in (
            "/tmp/x",
            "/projects/x",
            "/home/app/x",
            "/var/tmp/x",
            "/var/spool/cronx",
        ):
            with self.subTest(path=path, side="copy-src"):
                extra = _copy_extra(src_path=path)
                rc, _stderr = _call_transfer_guard(
                    extra, ["copy", "jara1", path, "jarb1", "/projects/"]
                )
                self.assertIsNone(rc)
                self.assertNotIn(REJECT_REASON_KEY, extra)
            with self.subTest(path=path, side="copy-dest"):
                extra = _copy_extra(dest_path=path)
                rc, _stderr = _call_transfer_guard(
                    extra, ["copy", "jara1", "/tmp/app.jar", "jarb1", path]
                )
                self.assertIsNone(rc)
                self.assertNotIn(REJECT_REASON_KEY, extra)
            with self.subTest(path=path, side="fetch-src"):
                extra = _fetch_extra(src_path=path)
                rc, _stderr = _call_transfer_guard(extra, ["fetch", "jara1", path, "/tmp/x"])
                self.assertIsNone(rc)
                self.assertNotIn(REJECT_REASON_KEY, extra)
            with self.subTest(path=path, side="fetch-dest"):
                extra = _fetch_extra(dest_path=path)
                rc, _stderr = _call_transfer_guard(extra, ["fetch", "jara1", "/data/app.log", path])
                self.assertIsNone(rc)
                self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_local_host_marker_still_allowed(self):
        extra = {
            "src_host": "local",
            "src_path": "/tmp/x",
            "dest_host": "local",
            "dest_path": "/tmp/y",
        }
        rc, _stderr = _call_transfer_guard(extra, ["copy", "local", "/tmp/x", "local", "/tmp/y"])
        self.assertIsNone(rc)
        self.assertNotIn(REJECT_REASON_KEY, extra)


class DoubleDotSegmentGuardTest(unittest.TestCase):
    """#124 回归：'..' 按路径段判定，文件名含 '..' 的合法路径不得被误拒。"""

    def test_transfer_guard_allows_double_dot_in_filename(self):
        for path in ("/tmp/my..file", "/tmp/a..b/f.txt", "/tmp/out..tgz"):
            with self.subTest(side="src", path=path):
                extra = _copy_extra(src_path=path)
                rc, stderr = _call_transfer_guard(
                    extra, ["copy", "jara1", path, "jarb1", "/projects/"]
                )
                self.assertIsNone(rc, stderr)
                self.assertNotIn(REJECT_REASON_KEY, extra)
            with self.subTest(side="dest", path=path):
                extra = _copy_extra(dest_path=path)
                rc, stderr = _call_transfer_guard(
                    extra, ["copy", "jara1", "/tmp/my..file", "jarb1", path]
                )
                self.assertIsNone(rc, stderr)
                self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_archive_guard_allows_double_dot_in_names(self):
        extra = {
            "target": "jara1",
            "src": "/tmp/my..file",
            "dest": "/tmp/out..tgz",
            "remove_source": "false",
            "transfer_to": "local2",
            "transfer_dest": "/tmp/recv..dir/",
        }
        argv = [
            "archive",
            "jara1",
            "/tmp/my..file",
            "/tmp/out..tgz",
            "transfer_to=local2",
            "transfer_dest=/tmp/recv..dir/",
        ]
        rc, stderr = _call_guard_with_target_count(apply_archive_guard, extra, argv)
        self.assertIsNone(rc, stderr)
        self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_clean_guard_allows_double_dot_in_filename(self):
        extra = {"target": "jara1", "clean_path": "/tmp/a..b.txt"}
        rc, stderr = _call_guard_with_target_count(
            apply_clean_guard, extra, ["clean", "jara1", "/tmp/a..b.txt", "--yes"]
        )
        self.assertIsNone(rc, stderr)
        self.assertNotIn(REJECT_REASON_KEY, extra)

    def test_transfer_guard_still_rejects_dotdot_traversal(self):
        for path in ("/tmp/../etc/hosts", "../../etc/passwd"):
            with self.subTest(path=path):
                extra = _copy_extra(src_path=path)
                rc, _stderr = _call_transfer_guard(
                    extra, ["copy", "jara1", path, "jarb1", "/projects/"]
                )
                self.assertEqual(rc, 2)
                self.assertIn(REJECT_REASON_KEY, extra)


class GuardHelperNormalizationTest(unittest.TestCase):
    """底层判定函数的直接断言（空值、相对路径、大小写、近似前缀）。"""

    def test_relative_path_rejected_direct(self):
        reason = _denied_transfer_path("relative/path")
        self.assertIsNotNone(reason)
        self.assertIn("绝对路径", reason)
        self.assertIn("无法确认相对路径的落点", reason)
        self.assertTrue(_is_sensitive_path("relative/path"))
        self.assertTrue(_is_sensitive_path("../../home/app/.ssh/id_rsa"))

    def test_empty_path_is_not_treated_as_path(self):
        self.assertIsNone(_denied_transfer_path(""))
        self.assertFalse(_is_sensitive_path(""))

    def test_case_variants_rejected_direct(self):
        self.assertEqual(_denied_transfer_path("/ETC/hosts"), "系统目录")
        self.assertEqual(_denied_transfer_path("/Etc/Shadow"), "系统目录")
        self.assertEqual(_denied_transfer_path("/VAR/SPOOL/CRON/root"), "系统目录")
        self.assertTrue(_is_sensitive_path("/Users/x/.SSH/id_rsa"))
        self.assertTrue(_is_sensitive_path("/HOME/app/.Bashrc"))

    def test_near_prefix_case_variant_allowed_direct(self):
        self.assertIsNone(_denied_transfer_path("/var/spool/cronx"))
        self.assertIsNone(_denied_transfer_path("/VAR/SPOOL/CRONX"))

    def test_nul_byte_paths_rejected_direct(self):
        for path in ("/tmp/\x00etc", "/etc\x00/x", "\x00/tmp/x"):
            with self.subTest(path=path):
                reason = _denied_transfer_path(path)
                self.assertIsNotNone(reason)
                self.assertNotEqual(reason, "系统目录")
                self.assertTrue(_is_sensitive_path(path))

    def test_normal_paths_unchanged_by_nul_guard(self):
        for path in ("/tmp/x", "/projects/app.jar"):
            with self.subTest(path=path):
                self.assertIsNone(_denied_transfer_path(path))
                self.assertFalse(_is_sensitive_path(path))
        # 用户级敏感路径仍由敏感名单拒绝（不因 NUL 判定改变分类）。
        self.assertIsNone(_denied_transfer_path("/home/u/.ssh/id_rsa"))
        self.assertTrue(_is_sensitive_path("/home/u/.ssh/id_rsa"))


def _ansible_playbook_bin():
    candidate = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return shutil.which("ansible-playbook")


ANSIBLE_PLAYBOOK = _ansible_playbook_bin()


@unittest.skipUnless(ANSIBLE_PLAYBOOK, "ansible-playbook 不可用")
class RemoteFetchPathRealChainTest(unittest.TestCase):
    """真实链路：临时清单 + local 连接，子进程跑 ``python -m xhm remote fetch``。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="xhm_path_norm_e2e_", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmpdir, True)
        self.inventory_base = os.path.join(self.tmpdir, "inv")
        os.makedirs(self.inventory_base)
        with open(os.path.join(self.inventory_base, "hosts.yml"), "w", encoding="utf-8") as fh:
            fh.write(
                "all:\n"
                "  children:\n"
                "    grp_a:\n"
                "      hosts:\n"
                "        local1:\n"
                "          ansible_connection: local\n"
                "        local2:\n"
                "          ansible_connection: local\n"
            )

    def _run_cli(self, src_path, dest_dir):
        env = dict(os.environ)
        env["ANSIBLE_INVENTORY_BASE"] = self.inventory_base
        env["PYTHONPATH"] = _ROOT + os.pathsep + env.get("PYTHONPATH", "")
        env["PATH"] = os.path.dirname(sys.executable) + os.pathsep + env.get("PATH", "")
        env["PYTHONIOENCODING"] = "utf-8"
        env["XHM_PYTHONIO_ENCODING"] = "utf-8"
        env.pop("PYTHONWARNINGS", None)
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "xhm",
                "remote",
                "fetch",
                "local1",
                src_path,
                dest_dir + "/",
            ],
            cwd=_ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )

    def test_fetch_relative_traversal_rejected_before_playbook(self):
        # local 连接的远端 cwd 是 playbook 所在目录；相对路径按该目录解析。
        playbook_dir = os.path.join(_ROOT, "ansible", "playbook")
        relative_src = os.path.relpath("/etc/hosts", playbook_dir)
        self.assertTrue(relative_src.startswith("../"))
        dest = os.path.join(self.tmpdir, "loot")
        proc = self._run_cli(relative_src, dest)
        self.assertEqual(proc.returncode, 2, proc.stdout[-3000:] + proc.stderr[-3000:])
        self.assertIn("绝对路径", proc.stderr)
        self.assertIn("无法确认相对路径的落点", proc.stderr)
        self.assertFalse(
            os.path.exists(os.path.join(dest, "local1", "hosts")),
            "相对路径穿越仍被放行并落地",
        )

    def test_fetch_case_variant_absolute_rejected_before_playbook(self):
        dest = os.path.join(self.tmpdir, "loot_case")
        proc = self._run_cli("/ETC/hosts", dest)
        self.assertEqual(proc.returncode, 2, proc.stdout[-3000:] + proc.stderr[-3000:])
        self.assertIn("系统目录", proc.stderr)
        self.assertFalse(
            os.path.exists(os.path.join(dest, "local1", "hosts")),
            "大小写变体仍被放行并落地",
        )

    def test_fetch_absolute_etc_control_still_rejected(self):
        dest = os.path.join(self.tmpdir, "loot_control")
        proc = self._run_cli("/etc/hosts", dest)
        self.assertEqual(proc.returncode, 2, proc.stdout[-3000:] + proc.stderr[-3000:])
        self.assertIn("系统目录", proc.stderr)


@unittest.skipUnless(ANSIBLE_PLAYBOOK, "ansible-playbook 不可用")
class RemoteDoubleDotPathRealChainTest(unittest.TestCase):
    """真实链路：#124 回归，CLI 放行含 '..' 的合法文件名、拒绝 '..' 路径段。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="xhm_dotdot_e2e_", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmpdir, True)
        self.inventory_base = os.path.join(self.tmpdir, "inv")
        os.makedirs(self.inventory_base)
        with open(os.path.join(self.inventory_base, "hosts.yml"), "w", encoding="utf-8") as fh:
            fh.write(
                "all:\n"
                "  children:\n"
                "    grp_a:\n"
                "      hosts:\n"
                "        local1:\n"
                "          ansible_connection: local\n"
                "        local2:\n"
                "          ansible_connection: local\n"
            )

    def _cli_env(self):
        env = dict(os.environ)
        env["ANSIBLE_INVENTORY_BASE"] = self.inventory_base
        env["PYTHONPATH"] = _ROOT + os.pathsep + env.get("PYTHONPATH", "")
        env["PATH"] = os.path.dirname(sys.executable) + os.pathsep + env.get("PATH", "")
        env["PYTHONIOENCODING"] = "utf-8"
        env["XHM_PYTHONIO_ENCODING"] = "utf-8"
        env.pop("PYTHONWARNINGS", None)
        return env

    def _run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "xhm", "remote", *args],
            cwd=_ROOT,
            env=self._cli_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )

    def _make_file(self, relative, content="payload"):
        path = os.path.join(self.tmpdir, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    def test_copy_fetch_archive_clean_double_dot_names_succeed(self):
        src = self._make_file("src/my..file")

        copy_dest = os.path.join(self.tmpdir, "copy_out..dir") + "/"
        proc = self._run_cli("copy", "local", src, "local1", copy_dest)
        self.assertEqual(proc.returncode, 0, proc.stdout[-3000:] + proc.stderr[-3000:])
        copy_landed = os.path.join(copy_dest, "my..file")
        self.assertTrue(os.path.isfile(copy_landed), copy_landed)
        with open(copy_landed, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "payload")

        fetch_dest = os.path.join(self.tmpdir, "fetch_out..dir")
        proc = self._run_cli("fetch", "local1", src, fetch_dest)
        self.assertEqual(proc.returncode, 0, proc.stdout[-3000:] + proc.stderr[-3000:])
        fetch_landed = os.path.join(fetch_dest, "local1", "my..file")
        self.assertTrue(os.path.isfile(fetch_landed), fetch_landed)

        archive_dest = os.path.join(self.tmpdir, "archive_out", "out..tgz")
        os.makedirs(os.path.dirname(archive_dest), exist_ok=True)
        proc = self._run_cli("archive", "local1", src, archive_dest)
        self.assertEqual(proc.returncode, 0, proc.stdout[-3000:] + proc.stderr[-3000:])
        self.assertTrue(os.path.isfile(archive_dest), archive_dest)

        clean_target = self._make_file("clean/a..b.txt")
        proc = self._run_cli("clean", "local1", clean_target, "--yes")
        self.assertEqual(proc.returncode, 0, proc.stdout[-3000:] + proc.stderr[-3000:])
        self.assertFalse(os.path.exists(clean_target), "a..b.txt 未被清理")

    def test_cli_fetch_nul_path_rejected(self):
        dest = os.path.join(self.tmpdir, "nul_out")
        # POSIX argv 不能携带 NUL 字节，在子进程内构造带 \x00 的 argv 调用同一
        # ``xhm.remote_cmd.run`` 入口。
        code = (
            "import sys; from xhm.remote_cmd import run; "
            "sys.exit(run(['fetch', 'local1', '/tmp/' + chr(0) + 'etc', sys.argv[1]]))"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code, dest],
            cwd=_ROOT,
            env=self._cli_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-3000:] + proc.stderr[-3000:])
        # 必须由 CLI guard 在 playbook 之前拒绝，而不是 playbook 运行出错。
        self.assertIn("涉及敏感文件/目录", proc.stderr)
        self.assertNotIn("[*]", proc.stdout)
        self.assertFalse(
            os.path.exists(os.path.join(dest, "local1")),
            "含 NUL 字节的路径仍被放行并落地",
        )

    def test_cli_copy_dotdot_traversal_rejected(self):
        src = self._make_file("copy_bad/my..file")
        dest = os.path.join(self.tmpdir, "copy_bad_out") + "/"
        nested = os.path.join(self.tmpdir, "copy_bad_dotdot", "sub")
        os.makedirs(nested, exist_ok=True)
        # /tmp/../etc/hosts 归一化后是 /etc/hosts，../../etc/passwd 是相对路径，
        # 均被 CLI guard 在 playbook 之前拒绝。
        for bad in ("/tmp/../etc/hosts", "../../etc/passwd"):
            with self.subTest(src_path=bad):
                proc = self._run_cli("copy", "local", bad, "local1", dest)
                self.assertEqual(proc.returncode, 2, proc.stdout[-3000:] + proc.stderr[-3000:])
                self.assertNotIn("[完成]", proc.stdout)
        # <dir>/.. 经 CLI normpath 后仍在工作根内，CLI 放行，playbook 段判定拒绝。
        proc = self._run_cli("copy", "local", src, "local1", nested + "/..")
        self.assertEqual(proc.returncode, 2, proc.stdout[-3000:] + proc.stderr[-3000:])
        self.assertIn("[安全拦截]", proc.stdout)
        self.assertFalse(os.path.exists(dest))

    def test_cli_fetch_and_archive_dotdot_traversal_rejected(self):
        src = self._make_file("bad_op/src.txt")
        nested = os.path.join(self.tmpdir, "bad_op_dotdot", "sub")
        os.makedirs(nested, exist_ok=True)
        fetch_dest = os.path.join(self.tmpdir, "bad_fetch_out")
        for bad in ("/tmp/../etc/hosts", "../../etc/passwd"):
            with self.subTest(op="fetch", path=bad):
                proc = self._run_cli("fetch", "local1", bad, fetch_dest)
                self.assertEqual(proc.returncode, 2, proc.stdout[-3000:] + proc.stderr[-3000:])
                self.assertFalse(os.path.exists(os.path.join(fetch_dest, "local1")))
            with self.subTest(op="archive-dest", path=bad):
                proc = self._run_cli("archive", "local1", src, bad)
                self.assertEqual(proc.returncode, 2, proc.stdout[-3000:] + proc.stderr[-3000:])
        with self.subTest(op="fetch", path="<dir>/.."):
            proc = self._run_cli("fetch", "local1", src, nested + "/..")
            self.assertEqual(proc.returncode, 2, proc.stdout[-3000:] + proc.stderr[-3000:])
            self.assertIn("[安全拦截]", proc.stdout)
        with self.subTest(op="archive-dest", path="<dir>/.."):
            proc = self._run_cli("archive", "local1", src, nested + "/..")
            self.assertEqual(proc.returncode, 2, proc.stdout[-3000:] + proc.stderr[-3000:])
            self.assertIn("[安全拦截]", proc.stdout)


if __name__ == "__main__":
    unittest.main()
