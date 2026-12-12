# -*- coding: utf-8 -*-
"""审计与远程日志搜索的关键路径测试。

审计：按日 JSONL 落盘、权限、截断、损坏行降级、查询过滤。
日志搜索：命令构造（含 gzip/时间过滤/max_lines）、成功/失败/无匹配文案、
并行聚合与单主机异常隔离。子进程与 SSH 全部 mock。
"""

import datetime
import io
import os
import shutil
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import audit, log_search


class AuditPathTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_audit_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def test_audit_dir_prefers_config(self):
        with mock.patch.object(audit, "get_config", return_value="/custom/audit"):
            self.assertEqual(audit.audit_dir(), "/custom/audit")
        with mock.patch.object(audit, "get_config", return_value=None):
            self.assertEqual(audit.audit_dir(), audit.DEFAULT_AUDIT_DIR)

    def test_audit_file_path_by_day(self):
        dt = datetime.datetime(2026, 12, 3, 1, 2, 3)
        with mock.patch.object(audit, "audit_dir", return_value=self.work):
            path = audit._audit_file_path(dt)
        self.assertEqual(path, os.path.join(self.work, "audit-20261203.jsonl"))

    @unittest.skipIf(os.name == "nt", "Windows 的 chmod 只切换只读位")
    def test_ensure_dir_mode(self):
        with mock.patch.object(audit, "audit_dir", return_value=self.work):
            path = audit._audit_file()
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode), 0o700)

    def test_current_user_is_string(self):
        self.assertTrue(audit._current_user())


class AuditWriteReadTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_audit_rw_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.patch = mock.patch.object(audit, "audit_dir", return_value=self.work)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def _path(self):
        return audit._audit_file_path()

    def test_log_and_query_roundtrip(self):
        audit.log_audit("remote.cmd", "h1", "uptime", True, "ok")
        audit.log_audit("sql.dml", None, None, False)
        records = audit.query_audit()
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["action"], "remote.cmd")
        self.assertEqual(records[0]["target"], "h1")
        self.assertEqual(records[0]["detail"], "ok")
        self.assertTrue(records[0]["ok"])
        self.assertEqual(records[1]["target"], "-")
        self.assertEqual(records[1]["command"], "")

    def test_detail_and_command_truncated(self):
        audit.log_audit("a", "t", "x" * 700, True, "y" * 700)
        record = audit.query_audit()[0]
        self.assertEqual(len(record["command"]), 500)
        self.assertEqual(len(record["detail"]), 500)

    def test_file_mode_is_0600(self):
        audit.log_audit("a", "t", "c", True)
        if os.name == "nt":
            self.skipTest("Windows 无 POSIX 权限位")
        self.assertEqual(stat.S_IMODE(os.stat(self._path()).st_mode), 0o600)

    def test_query_filters_and_limits(self):
        for action in ("a", "b", "a", "a"):
            audit.log_audit(action, "t", "c", True)
        self.assertEqual(len(audit.query_audit(limit=2)), 2)
        self.assertEqual([r["action"] for r in audit.query_audit(action="a")], ["a", "a", "a"])
        self.assertEqual(audit.query_audit(limit=0), [])

    def test_query_skips_malformed_lines(self):
        with open(self._path(), "w", encoding="utf-8") as handle:
            handle.write('\n{not json\n123\n["list"]\n{"ts": "x", "action": "good"}\n')
        records = audit.query_audit()
        self.assertEqual(records, [{"ts": "x", "action": "good"}])

    def test_query_missing_file_returns_empty(self):
        self.assertEqual(audit.query_audit(), [])

    def test_query_read_error_warns(self):
        open(self._path(), "w", encoding="utf-8").close()
        out = io.StringIO()
        with mock.patch("builtins.open", side_effect=OSError("denied")), redirect_stdout(out):
            self.assertEqual(audit.query_audit(), [])
        self.assertIn("审计读取失败", out.getvalue())

    def test_write_error_does_not_raise(self):
        out = io.StringIO()
        with (
            mock.patch.object(audit.os, "open", side_effect=OSError("disk full")),
            redirect_stdout(out),
        ):
            audit.log_audit("a", "t", "c", True)
        self.assertIn("审计写入失败", out.getvalue())

    def test_short_write_is_retried_until_complete(self):
        real_write = audit.os.write

        def short_write(fd, data):
            return real_write(fd, data[:3])

        audit.log_audit("a", "t", "c", True)
        with mock.patch.object(audit.os, "write", side_effect=short_write):
            audit.log_audit("b", "t", "c", True)
        actions = [r["action"] for r in audit.query_audit()]
        self.assertEqual(actions, ["a", "b"])


class LogSearchCommandTest(unittest.TestCase):
    def test_build_cmd_plain(self):
        cmd = log_search._build_search_cmd("ERROR", "/var/log/", "*.log", 0, 50)
        self.assertIn("find /var/log -name '*.log' -type f -print0", cmd)
        self.assertIn("xargs -0 -r grep -h -- ERROR", cmd)
        self.assertIn("head -50", cmd)
        self.assertNotIn("-mmin", cmd)

    def test_build_cmd_gzip_and_recent(self):
        cmd = log_search._build_search_cmd("a b", "/logs/", "*.gz", 30, 10)
        self.assertIn("-mmin -30", cmd)
        self.assertIn("zgrep -h -- 'a b'", cmd)
        # 根目录写法与引号
        self.assertIn("find / ", log_search._build_search_cmd("x", "/", "*.log", 0, 1))


class LogSearchRuntimeTest(unittest.TestCase):
    def setUp(self):
        self._saved_cache = log_search._user_cache
        log_search._user_cache = None

    def tearDown(self):
        log_search._user_cache = self._saved_cache

    def test_resolve_user_priority(self):
        with mock.patch.object(log_search, "get_ssh_user", return_value="cfg"):
            self.assertEqual(log_search._resolve_user("explicit"), "explicit")
            self.assertEqual(log_search._resolve_user(None), "cfg")
            log_search.refresh_runtime_config()
            self.assertEqual(log_search._user_cache, "cfg")
            self.assertEqual(log_search._resolve_user(None), "cfg")

    def test_search_logs_calls_remote_with_built_command(self):
        calls = {}

        def fake(host, cmd, user=None, timeout=None):
            calls.update(host=host, cmd=cmd, user=user, timeout=timeout)
            return True, "hit"

        with mock.patch.object(log_search, "run_remote_command", side_effect=fake):
            self.assertEqual(
                log_search.search_logs("h1", "kw", user="u", max_lines=7), (True, "hit")
            )
        self.assertEqual(calls["host"], "h1")
        self.assertEqual(calls["user"], "u")
        self.assertEqual(calls["timeout"], 120)
        self.assertIn("head -7", calls["cmd"])

    def test_process_result_messages(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(
                log_search._process_search_result("h", False, " boom "), (False, " boom ")
            )
            log_search._process_search_result("h", True, "a\nb\n")
            log_search._process_search_result("h", True, "(无匹配)")
            log_search._process_search_result("h", True, "")
        text = out.getvalue()
        self.assertIn("搜索失败: boom", text)
        self.assertIn("匹配 2 行", text)
        self.assertIn("无匹配", text)

    def test_search_logs_parallel_aggregates(self):
        def fake(host, *args, **kwargs):
            if host == "bad":
                raise RuntimeError("ssh down")
            return True, "line1\nline2\n" if host == "ok" else ""

        out = io.StringIO()
        with mock.patch.object(log_search, "search_logs", side_effect=fake), redirect_stdout(out):
            results = log_search.search_logs_parallel(["ok", "none", "bad"], "kw")
        self.assertEqual(results["ok"], (True, "line1\nline2\n"))
        self.assertEqual(results["none"], (True, ""))
        self.assertEqual(results["bad"], (False, "ssh down"))
        self.assertIn("搜索异常", out.getvalue())


if __name__ == "__main__":
    unittest.main()
