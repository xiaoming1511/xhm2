#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ClickHouse 口令密文方案（clickhouse.encrypted_password + decrypt_tool）测试。

不连接数据库、不执行真实解密工具：``run_command`` 全程被 mock，
只验证优先级、缓存、fail-closed 与日志不泄露明文。
"""

import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common.clickhouse_client import (  # noqa: E402
    _DECRYPT_CACHE,
    decrypt_secret,
    resolve_task_password,
)
from common.exceptions import XhmError  # noqa: E402

CIPHER = "U2FsdGVkX1+FakeCipherText=="
PLAIN = "s3cr3t-P@ss"


def _config(**values):
    """构造一个 patch 用 get_config：按 key 返回，未给的键回落 default。"""

    def _fake(section, key=None, default=None):
        """fake get_config"""
        if key is None:
            return values.get("__section__", {})
        return values.get(key, default)

    return _fake


class DecryptSecretTest(unittest.TestCase):
    """decrypt_secret：调用工具、缓存、失败处理。"""

    def setUp(self):
        _DECRYPT_CACHE.clear()

    def test_decrypt_uses_tool_output(self):
        config = _config(decrypt_tool=sys.executable, decrypt_stdin=False)
        with patch("common.clickhouse_client.get_config", side_effect=config), \
                patch("common.clickhouse_client.run_command",
                      return_value=(True, PLAIN + "\n", "")) as runner:
            self.assertEqual(decrypt_secret(CIPHER), PLAIN)
        cmd = runner.call_args.args[0]
        self.assertEqual(cmd, [sys.executable, CIPHER])
        self.assertNotIn("stdin_data", runner.call_args.kwargs)

    def test_decrypt_stdin_mode_keeps_cipher_out_of_argv(self):
        config = _config(decrypt_tool=sys.executable, decrypt_stdin=True)
        with patch("common.clickhouse_client.get_config", side_effect=config), \
                patch("common.clickhouse_client.run_command",
                      return_value=(True, PLAIN, "")) as runner:
            self.assertEqual(decrypt_secret(CIPHER), PLAIN)
        self.assertEqual(runner.call_args.args[0], [sys.executable])
        self.assertEqual(runner.call_args.kwargs.get("stdin_data"), CIPHER)

    def test_decrypt_cached_per_process(self):
        config = _config(decrypt_tool=sys.executable, decrypt_stdin=False)
        with patch("common.clickhouse_client.get_config", side_effect=config), \
                patch("common.clickhouse_client.run_command",
                      return_value=(True, PLAIN, "")) as runner:
            decrypt_secret(CIPHER)
            decrypt_secret(CIPHER)
        self.assertEqual(runner.call_count, 1)

    def test_missing_tool_rejected(self):
        config = _config(decrypt_tool="", decrypt_stdin=False)
        with patch("common.clickhouse_client.get_config", side_effect=config):
            with self.assertRaises(XhmError) as ctx:
                decrypt_secret(CIPHER)
        self.assertIn("decrypt_tool", str(ctx.exception))

    def test_nonexistent_tool_rejected(self):
        config = _config(decrypt_tool=os.path.join(REPO_ROOT, "no-such-tool"),
                         decrypt_stdin=False)
        with patch("common.clickhouse_client.get_config", side_effect=config):
            with self.assertRaises(XhmError):
                decrypt_secret(CIPHER)

    def test_tool_failure_rejected(self):
        config = _config(decrypt_tool=sys.executable, decrypt_stdin=False)
        with patch("common.clickhouse_client.get_config", side_effect=config), \
                patch("common.clickhouse_client.run_command",
                      return_value=(False, "", "bad cipher")):
            with self.assertRaises(XhmError) as ctx:
                decrypt_secret(CIPHER)
        self.assertIn("解密失败", str(ctx.exception))

    def test_empty_output_rejected(self):
        """解密出空串时绝不能回退成「无口令连接」。"""
        config = _config(decrypt_tool=sys.executable, decrypt_stdin=False)
        with patch("common.clickhouse_client.get_config", side_effect=config), \
                patch("common.clickhouse_client.run_command",
                      return_value=(True, "  \n", "")):
            with self.assertRaises(XhmError) as ctx:
                decrypt_secret(CIPHER)
        self.assertIn("空口令", str(ctx.exception))

    def test_plaintext_not_logged(self):
        config = _config(decrypt_tool=sys.executable, decrypt_stdin=False)
        buffer = io.StringIO()
        with patch("common.clickhouse_client.get_config", side_effect=config), \
                patch("common.clickhouse_client.run_command",
                      return_value=(True, PLAIN, "")), redirect_stdout(buffer):
            decrypt_secret(CIPHER)
        output = buffer.getvalue()
        self.assertNotIn(PLAIN, output)
        self.assertIn("长度={}".format(len(PLAIN)), output)

    def test_verbose_false_silences_source_line(self):
        """交互式查询默认关闭诊断输出，不再刷「口令来源」这行。"""
        config = _config(decrypt_tool=sys.executable, decrypt_stdin=False)
        buffer = io.StringIO()
        with patch("common.clickhouse_client.get_config", side_effect=config), \
                patch("common.clickhouse_client.run_command",
                      return_value=(True, PLAIN, "")), redirect_stdout(buffer):
            self.assertEqual(decrypt_secret(CIPHER, verbose=False), PLAIN)
        self.assertNotIn("口令来源", buffer.getvalue())


class ResolvePasswordPriorityTest(unittest.TestCase):
    """resolve_task_password 的取值优先级。"""

    def setUp(self):
        _DECRYPT_CACHE.clear()

    def test_encrypted_wins_over_default_password(self):
        config = _config(decrypt_tool=sys.executable, decrypt_stdin=False,
                         encrypted_password=CIPHER, default_password="plain-fallback")
        with patch("common.clickhouse_client.get_config", side_effect=config), \
                patch("common.clickhouse_client.run_command",
                      return_value=(True, PLAIN, "")):
            self.assertEqual(resolve_task_password({}), PLAIN)

    def test_empty_encrypted_falls_back_to_default_password(self):
        config = _config(encrypted_password="", default_password="plain-fallback")
        with patch("common.clickhouse_client.get_config", side_effect=config):
            self.assertEqual(resolve_task_password({}), "plain-fallback")

    def test_task_password_env_wins(self):
        with patch.dict(os.environ, {"XHM_TEST_CH_PWD": "from-env"}, clear=False):
            self.assertEqual(
                resolve_task_password({"password": "${XHM_TEST_CH_PWD}"}),
                "from-env")

    def test_plain_task_password_ignored_without_opt_in(self):
        """任务级明文口令默认被忽略，继续走配置（与既有 P3-13 行为一致）。"""
        config = _config(encrypted_password="", default_password="cfg-pass")
        env = {k: v for k, v in os.environ.items() if k != "XHM_ALLOW_TASK_PASSWORD"}
        with patch("common.clickhouse_client.get_config", side_effect=config), \
                patch.dict(os.environ, env, clear=True):
            self.assertEqual(resolve_task_password({"password": "plaintext"}), "cfg-pass")

    def test_no_password_configured_returns_empty(self):
        """三者都空时返回空串（交给 clickhouse-client 自身配置兜底）。"""
        config = _config(encrypted_password="", default_password="")
        with patch("common.clickhouse_client.get_config", side_effect=config):
            self.assertEqual(resolve_task_password({}), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
