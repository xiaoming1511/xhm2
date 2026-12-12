# -*- coding: utf-8 -*-
"""common.audit 关键路径：操作人回退、写入失败、查询边界与 __main__ CLI。

内核 uid/getpass 与 os.write 用 mock 隔离；CLI 以子进程方式运行，审计目录
经 ``XHM_AUDIT_LOG_DIR`` 指向 tempfile 临时目录，不写真实用户目录。
"""

import io
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

try:
    import pwd as _pwd
except ImportError:  # pragma: no cover - Windows
    _pwd = None

from common import audit, framework_config


class CurrentUserTest(unittest.TestCase):
    def test_kernel_uid_wins_over_environment(self):
        if _pwd is None:
            self.skipTest("无 pwd 模块（非 POSIX）")
        fake_entry = types.SimpleNamespace(pw_name="kernel_user")
        with (
            mock.patch.object(_pwd, "getpwuid", return_value=fake_entry),
            mock.patch.dict(os.environ, {"LOGNAME": "root", "USER": "root"}),
        ):
            self.assertEqual(audit._current_user(), "kernel_user")

    def test_pwd_oserror_falls_back_to_getpass(self):
        if _pwd is None:
            self.skipTest("无 pwd 模块（非 POSIX）")
        with (
            mock.patch.object(_pwd, "getpwuid", side_effect=OSError("no entry")),
            mock.patch.object(audit.getpass, "getuser", return_value="gp_user"),
        ):
            self.assertEqual(audit._current_user(), "gp_user")

    def test_import_error_and_getpass_error_use_username(self):
        with (
            mock.patch.dict(sys.modules, {"pwd": None}),
            mock.patch.object(audit.getpass, "getuser", side_effect=OSError("no login")),
            mock.patch.dict(os.environ, {"USERNAME": "win_user"}),
        ):
            self.assertEqual(audit._current_user(), "win_user")

    def test_all_lookups_failing_returns_unknown(self):
        fake_pwd = types.ModuleType("pwd")
        fake_pwd.getpwuid = mock.Mock(side_effect=KeyError(1234))
        with (
            mock.patch.dict(sys.modules, {"pwd": fake_pwd}),
            mock.patch.object(audit.getpass, "getuser", side_effect=KeyError("no user")),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            self.assertEqual(audit._current_user(), "unknown")


class AuditWriteFailureTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_audit_fail_")
        self.addCleanup(shutil.rmtree, self.work, True)
        patcher = mock.patch.object(audit, "audit_dir", return_value=self.work)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_zero_length_write_warns_and_writes_nothing(self):
        out = io.StringIO()
        with mock.patch.object(audit.os, "write", return_value=0), redirect_stdout(out):
            audit.log_audit("a", "t", "c", True)
        self.assertIn("审计写入失败", out.getvalue())
        self.assertEqual(audit.query_audit(), [])


class AuditQueryBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_audit_bound_")
        self.addCleanup(shutil.rmtree, self.work, True)
        patcher = mock.patch.object(audit, "audit_dir", return_value=self.work)
        patcher.start()
        self.addCleanup(patcher.stop)
        for action in ("a", "b", "a"):
            audit.log_audit(action, "t", "c", True)

    def test_negative_limit_returns_empty(self):
        self.assertEqual(audit.query_audit(limit=-3), [])

    def test_newest_records_are_kept(self):
        records = audit.query_audit(limit=1)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["action"], "a")

    def test_action_filter_combines_with_limit(self):
        records = audit.query_audit(limit=10, action="a")
        self.assertEqual([record["action"] for record in records], ["a", "a"])


class AuditCliTest(unittest.TestCase):
    """以子进程运行 ``python -m common.audit``，验证输出与过滤。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_audit_cli_")
        self.addCleanup(shutil.rmtree, self.work, True)
        with mock.patch.object(audit, "audit_dir", return_value=self.work):
            audit.log_audit("a", "h1", "cmd1", True)
            audit.log_audit("b", "h2", "cmd2", True)
            audit.log_audit("a", "h3", "cmd3", False)

    def _run(self, *args):
        env = {key: value for key, value in os.environ.items() if not key.startswith("XHM_")}
        env["XHM_AUDIT_LOG_DIR"] = self.work
        return subprocess.run(
            [sys.executable, "-m", "common.audit", *args],
            cwd=_REPO_ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def test_limit_argument_controls_line_count(self):
        result = self._run("1")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["target"], "h3")

    def test_action_argument_filters_records(self):
        result = self._run("10", "a")
        self.assertEqual(result.returncode, 0, result.stderr)
        actions = [
            json.loads(line)["action"] for line in result.stdout.splitlines() if line.strip()
        ]
        self.assertEqual(actions, ["a", "a"])


class AuditMainBlockTest(unittest.TestCase):
    """在本进程内执行 ``__main__`` 代码块，覆盖 CLI 参数解析分支。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_audit_main_")
        self.addCleanup(shutil.rmtree, self.work, True)
        with mock.patch.object(audit, "audit_dir", return_value=self.work):
            self.path = audit._audit_file_path()
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"action": "a", "target": "h1"}) + "\n")
            handle.write(json.dumps({"action": "a", "target": "h3"}) + "\n")

    def test_argv_limit_and_action_are_applied(self):
        def fake_get(section, key, default=None):
            if (section, key) == ("audit", "log_dir"):
                return self.work
            return default

        out = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["common.audit", "1", "a"]),
            mock.patch.object(framework_config, "get", side_effect=fake_get),
            redirect_stdout(out),
        ):
            runpy.run_module("common.audit", run_name="__main__")
        lines = [line for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["target"], "h3")


if __name__ == "__main__":
    unittest.main()
