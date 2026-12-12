# -*- coding: utf-8 -*-
"""beifen_checksum（MD5 校验与远程备份）关键路径测试。

本地/远端 MD5 与 SSH/SCP 全部 mock 或使用临时文件：
- 本地 MD5 计算与按 (路径, mtime, size) 缓存；
- 远端三态（OK / MISSING / ERROR）分支；
- MD5 一致跳过、不一致先备份、备份失败中止；
- SCP 上传目标文件名的显式拼接。
"""

import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common.checksum import MD5_ERROR, MD5_MISSING, MD5_OK
from modules.deploy.beifen import beifen_checksum as bc


class LocalMd5Test(unittest.TestCase):
    def setUp(self):
        bc._local_md5_cache.clear()
        self.addCleanup(bc._local_md5_cache.clear)
        self.work = tempfile.mkdtemp(prefix="xhm_checksum_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.path = os.path.join(self.work, "a.jar")
        with open(self.path, "wb") as handle:
            handle.write(b"abc")

    def test_computes_md5_of_real_file(self):
        self.assertEqual(bc.get_local_md5(self.path), hashlib.md5(b"abc").hexdigest())

    def test_cache_avoids_rehashing_same_file(self):
        with mock.patch.object(bc, "compute_md5", return_value="cached") as compute:
            self.assertEqual(bc.get_local_md5(self.path), "cached")
            self.assertEqual(bc.get_local_md5(self.path), "cached")
        compute.assert_called_once_with(self.path)

    def test_missing_file_returns_none_and_warns(self):
        with (
            mock.patch.object(bc, "compute_md5", return_value=None),
            mock.patch.object(bc, "safe_print") as printer,
        ):
            self.assertIsNone(bc.get_local_md5(os.path.join(self.work, "missing.jar")))
        self.assertIn("计算本地 MD5 失败", printer.call_args.args[0])


class RemoteDelegatesTest(unittest.TestCase):
    def test_remote_md5_delegates(self):
        with mock.patch.object(bc, "compute_remote_md5", return_value="abc") as compute:
            self.assertEqual(bc.get_remote_md5("h", "/p", "u"), "abc")
        compute.assert_called_once_with("h", "/p", "u")

    def test_remote_status_delegates(self):
        with mock.patch.object(
            bc, "compute_remote_md5_status", return_value=(MD5_OK, "abc")
        ) as compute:
            self.assertEqual(bc.get_remote_md5_status("h", "/p", "u"), (MD5_OK, "abc"))
        compute.assert_called_once_with("h", "/p", "u")


class BackupCheckTest(unittest.TestCase):
    def test_local_md5_failure_is_error(self):
        with mock.patch.object(bc, "get_local_md5", return_value=None):
            self.assertEqual(
                bc.process_backup_and_md5_check(
                    "h", "/app", "a.jar", "/tmp/a.jar", "u", "20260101"
                ),
                "ERROR",
            )

    def test_remote_probe_error_aborts(self):
        with (
            mock.patch.object(bc, "get_local_md5", return_value="aaa"),
            mock.patch.object(bc, "get_remote_md5_status", return_value=(MD5_ERROR, None)),
            mock.patch.object(bc, "safe_print") as printer,
        ):
            result = bc.process_backup_and_md5_check(
                "h", "/app", "a.jar", "/tmp/a.jar", "u", "20260101"
            )
        self.assertEqual(result, "ERROR")
        self.assertIn("探测远端文件失败", printer.call_args.args[0])

    def test_missing_remote_file_is_new_file(self):
        with (
            mock.patch.object(bc, "get_local_md5", return_value="aaa"),
            mock.patch.object(bc, "get_remote_md5_status", return_value=(MD5_MISSING, None)),
            mock.patch.object(bc, "safe_print") as printer,
        ):
            result = bc.process_backup_and_md5_check(
                "h", "/app", "a.jar", "/tmp/a.jar", "u", "20260101"
            )
        self.assertEqual(result, "NEW_FILE")
        self.assertIn("远端文件不存在", printer.call_args.args[0])

    def test_equal_md5_skips(self):
        with (
            mock.patch.object(bc, "get_local_md5", return_value="aaa"),
            mock.patch.object(bc, "get_remote_md5_status", return_value=(MD5_OK, "aaa")),
            mock.patch.object(bc, "run_remote_command") as remote,
            mock.patch.object(bc, "safe_print"),
        ):
            result = bc.process_backup_and_md5_check(
                "h", "/app/", "a.jar", "/tmp/a.jar", "u", "20260101"
            )
        self.assertEqual(result, "SKIP")
        remote.assert_not_called()

    def test_different_md5_copies_backup(self):
        with (
            mock.patch.object(bc, "get_local_md5", return_value="aaa"),
            mock.patch.object(bc, "get_remote_md5_status", return_value=(MD5_OK, "bbb")),
            mock.patch.object(bc, "run_remote_command", return_value=(True, "OK")) as remote,
            mock.patch.object(bc, "safe_print"),
        ):
            result = bc.process_backup_and_md5_check(
                "h", "/app/", "a.jar", "/tmp/a.jar", "u", "20260101"
            )
        self.assertEqual(result, "BACKUP_DONE")
        cmd = remote.call_args.args[1]
        self.assertIn("/app/a.jar_20260101", cmd)
        self.assertEqual(remote.call_args.kwargs["user"], "u")
        self.assertEqual(remote.call_args.kwargs["timeout"], 60)

    def test_backup_command_failure_is_error(self):
        for reply in ((False, "cp failed"), (True, "no-ok-marker")):
            with (
                mock.patch.object(bc, "get_local_md5", return_value="aaa"),
                mock.patch.object(bc, "get_remote_md5_status", return_value=(MD5_OK, "bbb")),
                mock.patch.object(bc, "run_remote_command", return_value=reply),
                mock.patch.object(bc, "safe_print"),
            ):
                result = bc.process_backup_and_md5_check(
                    "h", "/app", "a.jar", "/tmp/a.jar", "u", "20260101"
                )
            self.assertEqual(result, "ERROR")


class ScpTest(unittest.TestCase):
    def test_scp_target_includes_filename(self):
        with mock.patch.object(bc, "run_scp_command", return_value=(True, "", "")) as scp:
            self.assertEqual(
                bc.deploy_jar_to_remote("h", "/app/", "/tmp/other-name.jar", "a.jar", "u"),
                (True, ""),
            )
        scp.assert_called_once_with(
            "/tmp/other-name.jar", "/app/a.jar", host="h", user="u", timeout=60
        )

    def test_scp_failure_returns_error(self):
        with mock.patch.object(bc, "run_scp_command", return_value=(False, "", "scp boom")):
            self.assertEqual(
                bc.deploy_jar_to_remote("h", "/app", "/tmp/a.jar", "a.jar", "u"),
                (False, "scp boom"),
            )


if __name__ == "__main__":
    unittest.main()
