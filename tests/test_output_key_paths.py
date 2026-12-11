#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""``common/output.py`` 关键路径测试（输出行为 / 格式注册 / 版本辅助）。

覆盖 ``OutputFormatter`` 的文本与 JSON 两种模式、``register_formatter`` /
``create_formatter`` 的校验与工厂契约，以及 ``_version_module`` 的包内优先 /
脚本回退两条路径。

所有会改模块级格式注册表的用例都在 ``setUp`` 保存、``tearDown`` 恢复；输出
一律用 ``io.StringIO`` + ``redirect_stdout/redirect_stderr`` 捕获，不依赖终端。
"""

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from common import output
from xhm import version as package_version


class OutputFormatterBehaviourTest(unittest.TestCase):
    """``OutputFormatter``：print / info / get_json / output_result。"""

    def test_print_writes_in_both_modes(self):
        for json_mode in (False, True):
            with self.subTest(json_mode=json_mode):
                formatter = output.OutputFormatter(json_mode=json_mode)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    formatter.print("raw line")
                self.assertEqual(buf.getvalue(), "raw line\n")

    def test_info_is_silent_in_json_mode(self):
        formatter = output.OutputFormatter(json_mode=True)
        buf = io.StringIO()
        with redirect_stdout(buf):
            formatter.info("不应输出")
        self.assertEqual(buf.getvalue(), "")

    def test_info_prints_in_text_mode(self):
        formatter = output.OutputFormatter()
        buf = io.StringIO()
        with redirect_stdout(buf):
            formatter.info("提示")
        self.assertEqual(buf.getvalue(), "[*] 提示\n")

    def test_get_json_equals_render_of_data(self):
        formatter = output.OutputFormatter(command="demo")
        formatter.set_data({"k": "v"})
        self.assertEqual(formatter.get_json(), formatter.render(formatter._data))
        payload = json.loads(formatter.get_json())
        self.assertEqual(payload["command"], "demo")
        self.assertEqual(payload["data"], {"k": "v"})
        self.assertTrue(payload["success"])

    def test_output_result_exit_codes_in_text_mode(self):
        formatter = output.OutputFormatter()
        self.assertEqual(formatter.output_result(), 0)

        with redirect_stderr(io.StringIO()):
            formatter.error("坏掉了", code=7)
            self.assertEqual(formatter.output_result(), 7)

            default_code = output.OutputFormatter()
            default_code.error("坏掉了")
            self.assertEqual(default_code.output_result(), 1)

    def test_output_result_renders_json_and_propagates_code(self):
        formatter = output.OutputFormatter(json_mode=True)
        formatter.error("登录失败", code=4)
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = formatter.output_result()
        self.assertEqual(code, 4)
        payload = json.loads(buf.getvalue())
        self.assertFalse(payload["success"])
        self.assertEqual(payload["code"], 4)
        self.assertEqual(payload["errors"], ["登录失败"])

    def test_error_writes_stderr_in_text_mode(self):
        formatter = output.OutputFormatter()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            formatter.error("失败")
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "[-] 失败\n")


class FormatterRegistryTest(unittest.TestCase):
    """``register_formatter`` / ``available_formats`` / ``create_formatter``。"""

    def setUp(self):
        self._saved_factories = dict(output._FORMATTER_FACTORIES)

    def tearDown(self):
        output._FORMATTER_FACTORIES.clear()
        output._FORMATTER_FACTORIES.update(self._saved_factories)

    def test_empty_name_rejected(self):
        for name in ("", "   ", None):
            with self.subTest(name=name):
                with self.assertRaises(ValueError) as ctx:
                    output.register_formatter(name, output.OutputFormatter)
                self.assertEqual(str(ctx.exception), "输出格式名不能为空")

    def test_non_callable_factory_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            output.register_formatter("zz-bad", "not-callable")
        self.assertEqual(str(ctx.exception), "输出格式工厂必须可调用: 'not-callable'")

    def test_duplicate_registration_requires_replace(self):
        output.register_formatter("zz-dup", output.OutputFormatter)
        with self.assertRaises(ValueError) as ctx:
            output.register_formatter("ZZ-DUP ", output.OutputFormatter)
        self.assertEqual(str(ctx.exception), "输出格式已注册: zz-dup（需要覆盖请传 replace=True）")

        output.register_formatter("zz-dup", output.JsonOutputFormatter, replace=True)
        self.assertIsInstance(output.create_formatter(fmt="zz-dup"), output.JsonOutputFormatter)

    def test_available_formats_is_sorted(self):
        formats = output.available_formats()
        self.assertEqual(formats, sorted(formats))
        self.assertIn("json", formats)
        self.assertIn("text", formats)
        output.register_formatter("zz-a", output.OutputFormatter)
        self.assertIn("zz-a", output.available_formats())
        self.assertEqual(output.available_formats(), sorted(output.available_formats()))

    def test_create_formatter_unknown_format_lists_available(self):
        with self.assertRaises(ValueError) as ctx:
            output.create_formatter(fmt="no-such-fmt")
        message = str(ctx.exception)
        self.assertIn("未知输出格式: no-such-fmt", message)
        self.assertIn("json", message)
        self.assertIn("text", message)

    def test_create_formatter_defaults(self):
        text_formatter = output.create_formatter()
        self.assertIsInstance(text_formatter, output.OutputFormatter)
        self.assertFalse(text_formatter.json_mode)

        json_formatter = output.create_formatter(json_mode=True)
        self.assertIsInstance(json_formatter, output.JsonOutputFormatter)
        self.assertTrue(json_formatter.json_mode)

        forced = output.create_formatter(json_mode=True, fmt="text")
        self.assertIsInstance(forced, output.OutputFormatter)
        self.assertTrue(forced.json_mode)

    def test_custom_factory_receives_expected_arguments(self):
        calls = []

        class _CustomFormatter(output.OutputFormatter):
            name = "zz-custom"

        def _factory(**kwargs):
            calls.append(kwargs)
            return _CustomFormatter(**kwargs)

        output.register_formatter("zz-custom", _factory)
        formatter = output.create_formatter(command="mycmd", fmt="ZZ-CUSTOM", json_indent=4)
        self.assertIsInstance(formatter, _CustomFormatter)
        self.assertEqual(
            calls,
            [{"json_mode": True, "command": "mycmd", "json_indent": 4}],
        )

    def test_text_factory_receives_json_mode_false(self):
        calls = []

        def _factory(**kwargs):
            calls.append(kwargs)
            return output.OutputFormatter(**kwargs)

        output.register_formatter("text", _factory, replace=True)
        output.create_formatter(command="plain", fmt="text")
        self.assertEqual(calls, [{"json_mode": False, "command": "plain", "json_indent": 2}])


class VersionHelpersTest(unittest.TestCase):
    """``_version_module`` / ``print_version`` / ``get_version_json``。"""

    def test_version_module_prefers_package(self):
        self.assertIs(output._version_module(), package_version)

    def test_version_module_falls_back_to_top_level(self):
        fake = SimpleNamespace(__version__="9.9.9", __author__="作者", __description__="描述")

        def _import(name):
            if name == "xhm.version":
                raise ImportError("package not available")
            self.assertEqual(name, "version")
            return fake

        with mock.patch("common.output.importlib.import_module", side_effect=_import):
            self.assertIs(output._version_module(), fake)

    def test_print_version(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            output.print_version()
        self.assertEqual(buf.getvalue(), "xhm v{}\n".format(package_version.__version__))

    def test_get_version_json_maps_all_fields(self):
        # 说明：真实 xhm.version 只暴露 __version__；这里用带全字段的模块桩
        # 验证 get_version_json 的字段映射契约（生产代码未改）。
        fake = SimpleNamespace(__version__="1.2.3", __author__="作者", __description__="描述")
        with mock.patch.object(output, "_version_module", return_value=fake):
            self.assertEqual(
                output.get_version_json(),
                {"version": "1.2.3", "author": "作者", "description": "描述"},
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
