#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""`build_ch_cmd` 连接参数解析与 host 告警的单元测试。

回归点：host 告警曾用点号路径读配置（`get_config("clickhouse.default_host")`），
`get()` 只认 (section, key) 两段，永远取不到值 —— 于是「均未配置」的提示恒成立，
配置里写了 default_host 也照样告警。这里把三种组合钉住。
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

from common.clickhouse_client import build_ch_cmd  # noqa: E402


def _config(default_host, default_database="nginx_logs"):
    """构造 patch 用 get_config：只关心 clickhouse 段的常用键。

    ``default_host=None`` 表示配置里**没有这个键**（与「配了空串」不同：
    前者会走到 build_ch_cmd 的兜底 host，后者会拼出 --host=）。
    """

    values = {
        "default_port": 9000,
        "default_user": "produser",
        "default_database": default_database,
        "decrypt_tool": "",
        "encrypted_password": "",
        "decrypt_stdin": False,
    }
    if default_host is not None:
        values["default_host"] = default_host

    def _fake(section, key=None, default=None):
        """fake get_config"""
        if key is None:
            return values.get(section, {})
        return values.get(key, default)

    return _fake


class HostWarningTest(unittest.TestCase):
    """host 告警只在「任务与配置都没有」时出现。"""

    def _build(self, task, config):
        buffer = io.StringIO()
        with patch("common.clickhouse_client.get_config", side_effect=config), \
                patch("common.clickhouse_client.get_ch_cmd",
                      return_value="clickhouse-client"), redirect_stdout(buffer):
            cmd = build_ch_cmd(task)
        return cmd, buffer.getvalue()

    def test_no_warning_when_config_has_host(self):
        cmd, output = self._build({}, _config("10.108.240.164"))
        self.assertNotIn("均未配置 host", output)
        self.assertIn("--host=10.108.240.164", cmd)

    def test_no_warning_when_task_has_host(self):
        cmd, output = self._build({"host": "10.1.1.1"}, _config("10.108.240.164"))
        self.assertNotIn("均未配置 host", output)
        self.assertIn("--host=10.1.1.1", cmd)

    def test_warning_when_both_missing(self):
        cmd, output = self._build({}, _config(None))
        self.assertIn("均未配置 host", output)
        self.assertIn("--host=localhost", cmd)

    def test_format_defaults_to_tab_separated(self):
        cmd, _ = self._build({}, _config("10.108.240.164"))
        self.assertIn("--format=TabSeparated", cmd)

    def test_format_can_be_overridden_per_task(self):
        """「常用 ClickHouse 查询」菜单靠它拿列名。"""
        cmd, _ = self._build({"format": "TabSeparatedWithNames"},
                             _config("10.108.240.164"))
        self.assertIn("--format=TabSeparatedWithNames", cmd)


class QuietModeTest(unittest.TestCase):
    """verbose=False 时不再打印客户端路径（交互式查询只要结果）。"""

    def test_build_cmd_silent_when_verbose_disabled(self):
        buffer = io.StringIO()
        with patch("common.clickhouse_client.get_config",
                   side_effect=_config("10.108.240.164")), \
                patch("common.clickhouse_client._ch_cmd_cache", None), \
                redirect_stdout(buffer):
            cmd = build_ch_cmd({}, verbose=False)
        self.assertIn("--host=10.108.240.164", cmd)
        self.assertNotIn("使用 ClickHouse 客户端", buffer.getvalue())

    def test_build_cmd_prints_client_when_verbose(self):
        buffer = io.StringIO()
        with patch("common.clickhouse_client.get_config",
                   side_effect=_config("10.108.240.164")), \
                patch("common.clickhouse_client._ch_cmd_cache", None), \
                redirect_stdout(buffer):
            build_ch_cmd({}, verbose=True)
        self.assertIn("使用 ClickHouse 客户端", buffer.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
