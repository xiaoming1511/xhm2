# -*- coding: utf-8 -*-
"""``xhm impact``（底层符号调用点清单）回归用例。"""

import io
import json
import os
import sys
import tempfile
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


class ScanFileTest(unittest.TestCase):
    """``_scan_file`` 单文件扫描：三类命中、前缀过滤、去重规则、解析失败。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, source, name="sample.py"):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(source)
        return path

    def test_import_call_and_attr_hits(self):
        """裸名：import、直接调用、属性访问分别归类，file:line 文案不变。"""
        path = self._write("from elsewhere import target\ntarget(1)\nobj.target\n")
        result = impact._scan_file(path, "sample.py", "", "target")
        assert result["imports"] == ["sample.py:1"]
        assert result["calls"] == ["sample.py:2  target(1)"]
        assert result["attrs"] == ["sample.py:3"]

    def test_prefix_filters_import_forms(self):
        """限定前缀时只认对应模块的 from-import 与 ``import prefix``。"""
        path = self._write(
            "from pkg.mod import target\n"
            "from other.mod import target\n"
            "import pkg.mod\n"
            "import other.mod\n"
        )
        result = impact._scan_file(path, "sample.py", "pkg.mod", "target")
        # 第 1、3 行命中；第 2 行模块前缀不符、第 4 行 import 的不是 prefix。
        assert result["imports"] == ["sample.py:1", "sample.py:3"]
        assert result["calls"] == []
        assert result["attrs"] == []

    def test_repeated_references_keep_occurrence_level_hits(self):
        """每个 AST 出现各记一条；同一行的重复引用不去重（保持既有规则）"""
        path = self._write("target(); target()\ntarget\n")
        result = impact._scan_file(path, "sample.py", "", "target")
        # 单行两次调用各产生一条，行号相同、片段相同；裸 Name 不算引用。
        assert result["calls"] == [
            "sample.py:1  target(); target()",
            "sample.py:1  target(); target()",
        ]
        assert result["imports"] == []
        assert result["attrs"] == []

    def test_attribute_qualified_call_counted_once_as_attr(self):
        """``mod.target()`` 只记一条 attr，不会同时被当成直接调用。"""
        path = self._write("mod.target(1)\n")
        result = impact._scan_file(path, "sample.py", "", "target")
        assert result["attrs"] == ["sample.py:1"]
        assert result["calls"] == []

    def test_parse_failure_returns_empty_result(self):
        """语法错误（或读取失败）文件返回三类空列表，不抛异常。"""
        path = self._write("def broken(:\n")
        result = impact._scan_file(path, "broken.py", "", "target")
        assert result == {"imports": [], "calls": [], "attrs": []}

        missing = os.path.join(self.tmp, "missing.py")
        assert impact._scan_file(missing, "missing.py", "", "target") == {
            "imports": [],
            "calls": [],
            "attrs": [],
        }

    def test_long_call_snippet_is_truncated(self):
        """调用行超过 100 字符时截断为 97 字符加省略号。"""
        path = self._write("target(" + "a" * 120 + ")\n")
        result = impact._scan_file(path, "long.py", "", "target")
        call = result["calls"][0]
        snippet = call.split("  ", 1)[1]
        assert snippet.endswith("...")
        assert len(snippet) == 100

    def test_import_does_not_double_count(self):
        """一个导入语句只记一条 import，重复导入按行各记一条。"""
        path = self._write("from pkg import target\nfrom pkg import target\n")
        result = impact._scan_file(path, "sample.py", "", "target")
        assert result["imports"] == ["sample.py:1", "sample.py:2"]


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
