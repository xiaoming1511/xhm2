# -*- coding: utf-8 -*-
"""``xhm impact``（底层符号调用点清单）回归用例。"""

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xhm import impact  # 测试需先布置 sys.path（tests/ 已放宽 E402）


class FindReferencesTest(unittest.TestCase):
    """AST 扫描：三种引用形态都要命中。"""

    def test_definitions_and_calls_found(self):
        report = impact.find_references("common.ssh_utils.run_remote_command")
        assert report["definitions"], "应能定位定义位置"
        assert any("ssh_utils.py" in item for item in report["definitions"])
        # 直接调用点：至少覆盖 common 内部与 modules 层各一处
        calls = report["calls"]
        assert len(calls) >= 5
        assert any(item.startswith("common/checksum.py:") for item in calls)
        assert any(item.startswith("modules/") for item in calls)

    def test_facade_import_is_reported(self):
        """common/utils.py 的门面再导出必须出现在导入点里。"""
        report = impact.find_references("run_remote_command")
        assert any("common/utils.py:" in item for item in report["imports"])

    def test_attribute_form_is_reported(self):
        """``ssh_utils.run_remote_command(...)`` 这类属性访问单独归类。"""
        report = impact.find_references("run_remote_command")
        assert any("common/inventory_monitoring.py:" in item for item in report["attrs"])

    def test_unknown_symbol_reports_nothing(self):
        report = impact.find_references("no_such_symbol_zzz")
        assert report["definitions"] == []
        assert report["calls"] == []

    def test_archive_excluded_by_default(self):
        default = impact.find_references("push_file")
        with_archive = impact.find_references("push_file", include_archive=True)
        assert len(with_archive["imports"]) >= len(default["imports"])


class RunCommandTest(unittest.TestCase):
    """命令行入口：退出码与输出格式。"""

    def test_usage_without_symbol(self):
        err = io.StringIO()
        old = sys.stderr
        sys.stderr = err
        try:
            assert impact.run([]) == 2
        finally:
            sys.stderr = old
        assert "用法" in err.getvalue()

    def test_success_exit_code_and_report(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = impact.run(["common.ssh_utils.run_remote_command"])
        assert code == 0
        text = buf.getvalue()
        assert "定义" in text and "直接调用" in text
        assert "EXTENSION_POINTS" in text

    def test_json_output_is_parseable(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = impact.run(["common.ssh_utils.run_remote_command", "--json"])
        assert code == 0
        payload = json.loads(buf.getvalue())
        assert payload["symbol"] == "common.ssh_utils.run_remote_command"
        assert payload["calls"]

    def test_missing_symbol_exit_code(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = impact.run(["no_such_symbol_zzz"])
        assert code == 1
        assert "未发现引用" in buf.getvalue()

