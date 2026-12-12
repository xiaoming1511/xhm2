# -*- coding: utf-8 -*-
"""deploy_sync（文件同步分发）关键路径测试。

rsync / 本地分发 / inventory 解析全部 mock：
- 参数解析与用法提示；
- 本地模式空匹配、部分失败、全部成功；
- 远程中转失败；
- 审计写入与 JSON 输出。
"""

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.deploy.deploy_sync import deploy_sync as ds


class AuditTest(unittest.TestCase):
    def test_success_and_failure_flags(self):
        with mock.patch.object(ds, "log_audit") as audit:
            ds._audit_sync("local", "/a", "grp", "/b", {"success": True, "fail": 0})
            ds._audit_sync("local", "/a", "grp", "/b", {"success": True, "fail": 2})
        first = audit.call_args_list[0]
        second = audit.call_args_list[1]
        self.assertTrue(first.args[3])
        self.assertFalse(second.args[3])
        self.assertEqual(first.args[:3], ("deploy.sync", "grp", "local /a -> /b"))


class MainTest(unittest.TestCase):
    def _run(self, argv):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["deploy_sync.py", *argv]),
            mock.patch.object(ds, "_audit_sync") as audit,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            try:
                ds.main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue() + stderr.getvalue(), audit

    def test_usage_when_argument_count_wrong(self):
        code, out, audit = self._run(["a", "b"])
        self.assertEqual(code, 0)
        self.assertIn("用法说明", out)
        audit.assert_not_called()

    def test_local_success(self):
        with (
            mock.patch.object(ds, "parse_ips", return_value=["1.1.1.1", "1.1.1.2"]) as parse,
            mock.patch.object(ds.glob, "glob", return_value=["/tmp/a.jar"]) as glob,
            mock.patch.object(ds, "dispatch_files", return_value=(2, [])) as dispatch,
        ):
            code, out, audit = self._run(["local", "/tmp/*.jar", "grp", "/app"])
        self.assertEqual(code, 0)
        self.assertIn("本地分发", out)
        self.assertIn("同步完成", out)
        parse.assert_called_once_with("grp")
        glob.assert_called_once_with("/tmp/*.jar")
        dispatch.assert_called_once_with(["/tmp/a.jar"], ["1.1.1.1", "1.1.1.2"], "/app")
        audit.assert_called_once()

    def test_local_empty_glob_is_config_error(self):
        with (
            mock.patch.object(ds, "parse_ips", return_value=["1.1.1.1"]),
            mock.patch.object(ds.glob, "glob", return_value=[]),
        ):
            code, out, audit = self._run(["local", "/tmp/*.jar", "grp", "/app"])
        self.assertEqual(code, 2)
        self.assertIn("未匹配到任何文件", out)
        audit.assert_not_called()

    def test_local_partial_failure_exits_nonzero(self):
        with (
            mock.patch.object(ds, "parse_ips", return_value=["1.1.1.1"]),
            mock.patch.object(ds.glob, "glob", return_value=["/tmp/a.jar"]),
            mock.patch.object(
                ds, "dispatch_files", return_value=(0, [("1.1.1.1", "rsync failed")])
            ),
        ):
            code, out, audit = self._run(["local", "/tmp/*.jar", "grp", "/app", "--json"])
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertFalse(payload["success"])
        self.assertEqual(payload["code"], 1)
        self.assertTrue(payload["errors"])
        audit.assert_called_once()
        self.assertFalse(audit.call_args.args[4]["success"])

    def test_remote_success(self):
        with mock.patch.object(ds, "parallel_sync", return_value=0) as sync:
            code, out, audit = self._run(["src", "/a", "grp", "/b", "--json"])
        self.assertEqual(code, 0)
        sync.assert_called_once_with("src", "/a", "grp", "/b")
        payload = json.loads(out)
        self.assertTrue(payload["data"]["success"])
        audit.assert_called_once()

    def test_remote_failure_exits_nonzero(self):
        with mock.patch.object(ds, "parallel_sync", return_value=1):
            code, out, audit = self._run(["src", "/a", "grp", "/b"])
        self.assertEqual(code, 1)
        self.assertIn("远程中转同步失败", out)
        audit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
