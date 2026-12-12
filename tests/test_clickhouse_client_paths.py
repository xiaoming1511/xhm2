#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""common/clickhouse_client.py 关键路径测试。

不启动真实 clickhouse-client、不联网：命令构造、子进程启动/收尾、临时文件
落位全部 mock，只断言用户可见行为（命令参数、stdout 文案、输出文件内容、
返回的 (ok, rows, error)）。
"""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common import clickhouse_client as ch
from common.exceptions import XhmError


def _config(**values):
    """构造 patch 用 get_config（按 key 返回，未给的键回落 default）。"""

    def _fake(section, key=None, default=None):
        if key is None:
            return values.get(section, {})
        return values.get(key, default)

    return _fake


class GetChCmdTest(unittest.TestCase):
    """客户端路径查找：绝对路径 / PATH 查找 / 兜底 / 缓存 / 静默。"""

    def setUp(self):
        ch._ch_cmd_cache = None
        self.addCleanup(setattr, ch, "_ch_cmd_cache", None)

    def test_absolute_existing_path_wins(self):
        config = _config(client_paths=["/opt/ch/clickhouse-client", "clickhouse-client"])
        with (
            mock.patch.object(ch, "get_config", side_effect=config),
            mock.patch.object(ch.os.path, "exists", return_value=True),
            mock.patch.object(ch.shutil, "which") as which,
        ):
            result = ch.get_ch_cmd(verbose=False)
        self.assertEqual(result, "/opt/ch/clickhouse-client")
        which.assert_not_called()

    def test_relative_name_resolved_via_path(self):
        config = _config(client_paths=["/missing/abs", "clickhouse-client"])
        with (
            mock.patch.object(ch, "get_config", side_effect=config),
            mock.patch.object(ch.os.path, "exists", return_value=False),
            mock.patch.object(ch.shutil, "which", return_value="/usr/local/bin/clickhouse-client"),
        ):
            result = ch.get_ch_cmd(verbose=False)
        self.assertEqual(result, "/usr/local/bin/clickhouse-client")

    def test_falls_back_to_bare_command(self):
        config = _config(client_paths=["/missing/abs", "not-found"])
        with (
            mock.patch.object(ch, "get_config", side_effect=config),
            mock.patch.object(ch.os.path, "exists", return_value=False),
            mock.patch.object(ch.shutil, "which", return_value=None),
        ):
            result = ch.get_ch_cmd(verbose=False)
        self.assertEqual(result, "clickhouse-client")

    def test_cache_avoids_repeated_config_and_output(self):
        config = _config(client_paths=["/opt/ch"])
        buffer = io.StringIO()
        with (
            mock.patch.object(ch, "get_config", side_effect=config) as getter,
            mock.patch.object(ch.os.path, "exists", return_value=True),
            redirect_stdout(buffer),
        ):
            first = ch.get_ch_cmd()
            second = ch.get_ch_cmd()
        self.assertEqual(first, second)
        self.assertEqual(getter.call_count, 1)
        self.assertEqual(buffer.getvalue().count("使用 ClickHouse 客户端"), 1)

    def test_verbose_false_silences_banner(self):
        config = _config(client_paths=["/opt/ch"])
        buffer = io.StringIO()
        with (
            mock.patch.object(ch, "get_config", side_effect=config),
            mock.patch.object(ch.os.path, "exists", return_value=True),
            redirect_stdout(buffer),
        ):
            ch.get_ch_cmd(verbose=False)
        self.assertEqual(buffer.getvalue(), "")


class DecryptExtraBranchesTest(unittest.TestCase):
    """解密工具的剩余分支：空密文、不可执行、缓存命中。"""

    def setUp(self):
        ch._DECRYPT_CACHE.clear()
        self.addCleanup(ch._DECRYPT_CACHE.clear)

    def test_empty_cipher_returns_empty_without_tool(self):
        with mock.patch.object(ch, "get_config") as getter:
            self.assertEqual(ch.decrypt_secret(""), "")
            self.assertEqual(ch.decrypt_secret(None), "")
        getter.assert_not_called()

    def test_non_executable_tool_rejected(self):
        config = _config(decrypt_tool="/opt/tool", decrypt_stdin=False)
        with (
            mock.patch.object(ch, "get_config", side_effect=config),
            mock.patch.object(ch, "check_decrypt_tool", return_value="not_executable"),
        ):
            with self.assertRaises(XhmError) as ctx:
                ch.decrypt_secret("cipher")
        self.assertIn("不可执行", str(ctx.exception))

    def test_cache_short_circuits_tool_invocation(self):
        ch._DECRYPT_CACHE["cipher"] = "cached-plain"
        with mock.patch.object(ch, "invoke_decrypt_tool") as invoker:
            self.assertEqual(ch.decrypt_secret("cipher"), "cached-plain")
        invoker.assert_not_called()


class ResolvePasswordExtraTest(unittest.TestCase):
    """任务级明文口令的显式 opt-in 与提示文案。"""

    def test_plaintext_opt_in_is_used_with_warning(self):
        buffer = io.StringIO()
        with mock.patch.dict(os.environ, {"XHM_ALLOW_TASK_PASSWORD": "1"}, clear=False):
            with redirect_stdout(buffer):
                result = ch.resolve_task_password({"password": "  plain  "})
        self.assertEqual(result, "plain")
        self.assertIn("正在使用任务配置里的明文口令", buffer.getvalue())

    def test_ignored_plaintext_message_mentions_task_comment(self):
        config = _config(encrypted_password="", default_password="cfg")
        env = {k: v for k, v in os.environ.items() if k != "XHM_ALLOW_TASK_PASSWORD"}
        buffer = io.StringIO()
        with (
            mock.patch.object(ch, "get_config", side_effect=config),
            mock.patch.dict(os.environ, env, clear=True),
            redirect_stdout(buffer),
        ):
            result = ch.resolve_task_password({"password": "plain", "_comment": "任务A"})
        self.assertEqual(result, "cfg")
        self.assertIn("任务A", buffer.getvalue())
        self.assertIn("XHM_ALLOW_TASK_PASSWORD", buffer.getvalue())


class BuildCmdTest(unittest.TestCase):
    """命令参数拼接：覆盖项、格式、database 不被当作选项、口令不进 argv。"""

    def _build(self, task, config=None):
        config = config or _config(
            default_host="db.local",
            default_port=9000,
            default_user="prod",
            default_database="logs",
        )
        with (
            mock.patch.object(ch, "get_config", side_effect=config),
            mock.patch.object(ch, "get_ch_cmd", return_value="clickhouse-client"),
        ):
            return ch.build_ch_cmd(task)

    def test_task_values_override_defaults(self):
        cmd = self._build(
            {
                "host": "h1",
                "port": 9440,
                "user": "u1",
                "database": "db1",
                "format": "TabSeparatedWithNames",
            }
        )
        self.assertIn("--host=h1", cmd)
        self.assertIn("--port=9440", cmd)
        self.assertIn("--user=u1", cmd)
        self.assertIn("--database=db1", cmd)
        self.assertIn("--format=TabSeparatedWithNames", cmd)

    def test_defaults_used_when_task_omits_connection(self):
        cmd = self._build({})
        self.assertIn("--host=db.local", cmd)
        self.assertIn("--port=9000", cmd)
        self.assertIn("--user=prod", cmd)
        self.assertIn("--database=logs", cmd)
        self.assertIn("--format=TabSeparated", cmd)

    def test_database_leading_dash_stays_inside_equals_form(self):
        cmd = self._build({"database": "--host=evil"})
        self.assertIn("--database=--host=evil", cmd)
        self.assertNotIn("--host=evil", cmd)

    def test_password_never_appears_in_argv(self):
        task = {"host": "h", "password": "${XHM_TEST_CH_PWD_BUILD}"}
        with mock.patch.dict(os.environ, {"XHM_TEST_CH_PWD_BUILD": "s3cr3t"}):
            cmd = self._build(task)
        self.assertNotIn("s3cr3t", " ".join(cmd))
        self.assertFalse(any("password" in part.lower() for part in cmd))

    def test_empty_database_is_omitted(self):
        cmd = self._build({}, config=_config(default_host="h", default_database=""))
        self.assertFalse(any(part.startswith("--database") for part in cmd))


class RunChStreamingTest(unittest.TestCase):
    """流式执行：成功落位、非零退出、启动失败、异常清理。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="xhm_test_ch_")
        self.addCleanup(self._cleanup)
        self.output = os.path.join(self.dir, "result.txt")
        self.proc = object()

    def _cleanup(self):
        import shutil

        shutil.rmtree(self.dir, ignore_errors=True)

    def _patches(self, *, finalize=(0, ""), stream=None, password="pwd", start=None):
        """安装子进程相关 mock，返回 (contextmanager, recorder)。"""
        record = {"cmd": None, "stdin": None, "env": None}

        def fake_start(cmd, timeout, stdin_data=None, extra_env=None):
            record["cmd"] = list(cmd)
            record["stdin"] = stdin_data
            record["env"] = extra_env
            if start is not None:
                return start(cmd, timeout, stdin_data, extra_env)
            return self.proc, None, None, {}

        def real_tmp(_output_path):
            return tempfile.mkstemp(prefix=".tmp_ch_", dir=self.dir)

        def default_stream(proc, out_f, separator, label):
            out_f.write(b"row1\trow2\n")
            return 3

        stack = contextlib.ExitStack()
        stack.enter_context(
            mock.patch.object(ch, "build_ch_cmd", return_value=["clickhouse-client"])
        )
        stack.enter_context(mock.patch.object(ch, "resolve_task_password", return_value=password))
        stack.enter_context(mock.patch.object(ch, "_start_proc", side_effect=fake_start))
        stack.enter_context(mock.patch.object(ch, "create_secure_tmp", side_effect=real_tmp))
        stack.enter_context(
            mock.patch.object(ch, "_stream_output_to_file", side_effect=stream or default_stream)
        )
        stack.enter_context(mock.patch.object(ch, "_finalize_mysql_proc", return_value=finalize))
        stack.enter_context(mock.patch.object(ch, "_remove_tmp_file", wraps=ch._remove_tmp_file))
        stack.enter_context(mock.patch.object(ch, "_cleanup_on_exception"))
        return stack, record

    def test_success_streams_stdin_and_moves_output(self):
        stack, record = self._patches()
        with stack:
            ok, rows, err = ch.run_ch_streaming(
                {"host": "h"}, "SELECT 1", self.output, "\t", 30, "任务", verbose=False
            )
        self.assertTrue(ok)
        self.assertEqual(rows, 3)
        self.assertEqual(err, "")
        self.assertEqual(record["cmd"], ["clickhouse-client", "--multiquery"])
        self.assertEqual(record["stdin"], b"SELECT 1")
        self.assertEqual(record["env"], {"CLICKHOUSE_PASSWORD": "pwd"})
        self.assertNotIn("pwd", " ".join(record["cmd"]))
        with open(self.output, "rb") as handle:
            self.assertEqual(handle.read(), b"row1\trow2\n")

    def test_no_password_means_no_extra_env(self):
        stack, record = self._patches(password="")
        with stack:
            ok, _rows, _err = ch.run_ch_streaming(
                {"host": "h"}, "SELECT 1", self.output, "\t", 30, "任务", verbose=False
            )
        self.assertTrue(ok)
        self.assertIsNone(record["env"])

    def test_nonzero_exit_keeps_stderr_and_removes_tmp(self):
        stack, _record = self._patches(finalize=(2, "permission denied"))
        with stack:
            ok, rows, err = ch.run_ch_streaming(
                {"host": "h"}, "SELECT 1", self.output, "\t", 30, "任务", verbose=False
            )
        self.assertFalse(ok)
        self.assertEqual(rows, 3)
        self.assertEqual(err, "permission denied")
        self.assertFalse(os.path.exists(self.output))
        self.assertEqual([n for n in os.listdir(self.dir) if n.startswith(".tmp_ch_")], [])

    def test_nonzero_exit_without_stderr_mentions_returncode(self):
        stack, _record = self._patches(finalize=(7, ""))
        with stack:
            ok, _rows, err = ch.run_ch_streaming(
                {"host": "h"}, "SELECT 1", self.output, "\t", 30, "任务", verbose=False
            )
        self.assertFalse(ok)
        self.assertEqual(err, "clickhouse-client 退出码 7")

    def test_start_failure_is_contained(self):
        def fail_start(*_args):
            raise OSError("no exec")

        stack, _record = self._patches(start=fail_start)
        with stack:
            ok, rows, err = ch.run_ch_streaming(
                {"host": "h"}, "SELECT 1", self.output, "\t", 30, "任务", verbose=False
            )
            cleanup = ch._cleanup_on_exception
        self.assertFalse(ok)
        self.assertEqual(rows, 0)
        self.assertIn("no exec", err)
        cleanup.assert_called_once_with(None, "")

    def test_business_error_from_build_is_contained(self):
        stack, _record = self._patches()
        with stack:
            with mock.patch.object(ch, "build_ch_cmd", side_effect=XhmError("未配置客户端")):
                ok, rows, err = ch.run_ch_streaming(
                    {"host": "h"}, "SELECT 1", self.output, "\t", 30, "任务", verbose=False
                )
            cleanup = ch._cleanup_on_exception
        self.assertFalse(ok)
        self.assertEqual(rows, 0)
        self.assertIn("未配置客户端", err)
        cleanup.assert_called_once_with(None, "")

    def test_tmp_creation_failure_is_contained(self):
        stack, _record = self._patches()
        with stack:
            with mock.patch.object(ch, "create_secure_tmp", side_effect=OSError("disk full")):
                ok, _rows, err = ch.run_ch_streaming(
                    {"host": "h"}, "SELECT 1", self.output, "\t", 30, "任务", verbose=False
                )
            cleanup = ch._cleanup_on_exception
        self.assertFalse(ok)
        self.assertIn("disk full", err)
        cleanup.assert_called_once_with(self.proc, "")

    def test_stream_failure_still_finalizes_and_cleans_up(self):
        def boom(proc, out_f, separator, label):
            raise ch.subprocess.SubprocessError("pipe broke")

        stack, _record = self._patches(stream=boom)
        with stack:
            ok, _rows, err = ch.run_ch_streaming(
                {"host": "h"}, "SELECT 1", self.output, "\t", 30, "任务", verbose=False
            )
            finalize = ch._finalize_mysql_proc
            cleanup = ch._cleanup_on_exception
        self.assertFalse(ok)
        self.assertIn("pipe broke", err)
        finalize.assert_called_once()
        cleanup.assert_called_once()
        self.assertFalse(os.path.exists(self.output))

    def test_nested_output_dir_is_created(self):
        nested = os.path.join(self.dir, "a", "b", "out.txt")
        stack, _record = self._patches()
        with stack:
            ok, _rows, _err = ch.run_ch_streaming(
                {"host": "h"}, "SELECT 1", nested, "\t", 30, "任务", verbose=False
            )
        self.assertTrue(ok)
        self.assertTrue(os.path.isfile(nested))


if __name__ == "__main__":
    unittest.main(verbosity=2)
