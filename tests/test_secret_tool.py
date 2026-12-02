#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""secret_tool 解密工具协议测试。

覆盖评审 P4 指出的 docstring 与实际返回值不一致问题：``check_decrypt_tool``
除 ``missing`` / ``not_executable`` 外还会返回 ``not_found``（路径不存在），
调用方（ClickHouse / Redis）对这三种原因给不同错误文案，契约不能漂移。
另验证 ``invoke_decrypt_tool`` 的 fail-closed 阶段划分。
"""

import os
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common.secret_tool import (
    STAGE_EMPTY,
    STAGE_OK,
    STAGE_RUN_FAILED,
    check_decrypt_tool,
    invoke_decrypt_tool,
)


class CheckDecryptToolTest(unittest.TestCase):
    """check_decrypt_tool：未配置 / 不存在 / 不可执行 / 可用 四种结果。"""

    def test_empty_path_means_missing(self):
        for tool in ("", "   ", None):
            self.assertEqual(check_decrypt_tool(tool), "missing", repr(tool))

    def test_nonexistent_path_is_not_found(self):
        # pickle 固定带真实文件系统确认，避免依赖当前目录里恰好有没有同名文件
        path = os.path.join(REPO_ROOT, "no-such-decrypt-tool-xyz")
        self.assertFalse(os.path.exists(path))
        self.assertEqual(check_decrypt_tool(path), "not_found")

    def test_directory_is_not_found(self):
        """目录不是可执行文件，按 not_found 处理（isfile 为假）。"""
        self.assertEqual(check_decrypt_tool(REPO_ROOT), "not_found")

    def test_existing_but_not_executable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "decrypt-tool")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("#!/bin/sh\n")
            os.chmod(path, 0o644)
            self.assertEqual(check_decrypt_tool(path), "not_executable")

    def test_executable_file_is_ok(self):
        self.assertIsNone(check_decrypt_tool(sys.executable))


class InvokeDecryptToolTest(unittest.TestCase):
    """invoke_decrypt_tool：成功 / 执行失败 / 空输出，失败时不带出明文。"""

    def test_ok_trims_stdout(self):
        outcome = invoke_decrypt_tool(
            "cipher", "/tool", lambda cmd, **kw: (True, " secret \n", ""))
        self.assertEqual(outcome.stage, STAGE_OK)
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.plain, "secret")

    def test_run_failure_is_fail_closed(self):
        outcome = invoke_decrypt_tool(
            "cipher", "/tool", lambda cmd, **kw: (False, "partial", "bad cipher"))
        self.assertEqual(outcome.stage, STAGE_RUN_FAILED)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.plain, "")
        self.assertEqual(outcome.detail, "bad cipher")

    def test_empty_output_is_fail_closed(self):
        outcome = invoke_decrypt_tool(
            "cipher", "/tool", lambda cmd, **kw: (True, "  \n", ""))
        self.assertEqual(outcome.stage, STAGE_EMPTY)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.plain, "")

    def test_stdin_mode_keeps_cipher_out_of_argv(self):
        calls = {}

        def _run(cmd, **kwargs):
            calls["cmd"] = cmd
            calls.update(kwargs)
            return True, "secret", ""

        invoke_decrypt_tool("cipher", "/tool", _run, use_stdin=True)
        self.assertEqual(calls["cmd"], ["/tool"])
        self.assertEqual(calls["stdin_data"], "cipher")

    def test_argv_mode_passes_cipher_as_argument(self):
        calls = {}

        def _run(cmd, **kwargs):
            calls["cmd"] = cmd
            calls.update(kwargs)
            return True, "secret", ""

        invoke_decrypt_tool("cipher", "/tool", _run)
        self.assertEqual(calls["cmd"], ["/tool", "cipher"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
