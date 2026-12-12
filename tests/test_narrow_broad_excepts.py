#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""宽泛异常收窄后的回归测试。

本轮把 ``except Exception`` 收窄为具体异常元组。这里针对收窄后的处理器补
回归用例：断言错误路径下仍然返回调用方依赖的值/输出，并验证真正的意外异常
（如编程错误 RuntimeError）不再被静默吞掉。
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import audit, config_validator, inventory_monitoring, inventory_utils, utils
from common.exceptions import ConfigParseError
from menus.hshyj import hshyj
from modules.alert.sendsms import alert, dedup_state
from modules.monitor.check_nacos import check_nacos
from modules.monitor.gonghao import gonghao
from modules.sql.sql_dml import dml_runner
from modules.tools import manage_service
from xhm import env_check


class _IntBoom:
    """int() 抛出非预期异常，用于确认收窄后异常不再被吞。"""

    def __int__(self):
        raise RuntimeError("boom")


class UtilsNarrowTest(unittest.TestCase):
    def test_run_command_missing_binary_returns_failure(self):
        ok, out, err = utils.run_command(["/nonexistent/xhm-binary-for-test"])
        self.assertFalse(ok)
        self.assertEqual(out, "")
        self.assertTrue(err)

    def test_run_command_rc_missing_binary_returns_minus_one(self):
        rc, out, err = utils.run_command_rc(["/nonexistent/xhm-binary-for-test"])
        self.assertEqual(rc, -1)
        self.assertEqual(out, "")
        self.assertTrue(err)

    def test_dynamic_parallel_count_falls_back_on_oserror(self):
        with mock.patch.object(utils.os, "getloadavg", side_effect=OSError("no loadavg")):
            self.assertEqual(utils.get_dynamic_parallel_count(), 2)

    def test_output_encoding_falls_back_to_gbk(self):
        with mock.patch(
            "common.settings.get_output_encoding", side_effect=ConfigParseError("bad config")
        ):
            self.assertEqual(utils._output_encoding(), "gbk")

    def test_atomic_write_cleans_tmp_and_reraises_keyboard_interrupt(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "out.txt")
            with mock.patch.object(utils.os, "replace", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    utils.atomic_write_lines(target, ["x\n"])
            leftovers = [n for n in os.listdir(tmpdir) if n.startswith(".tmp_atomic_")]
            self.assertEqual(leftovers, [])


class InventoryNarrowTest(unittest.TestCase):
    def test_normalize_ports_returns_empty_for_invalid_scalar(self):
        self.assertEqual(inventory_monitoring.normalize_ports(object()), [])

    def test_normalize_ports_does_not_swallow_programming_error(self):
        with self.assertRaises(RuntimeError):
            inventory_monitoring.normalize_ports(_IntBoom())

    def test_parse_compact_datetime_returns_none_for_non_string(self):
        self.assertIsNone(inventory_monitoring.parse_compact_datetime(object()))

    def test_yaml_load_returns_empty_on_malformed_yaml(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "bad.yml")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("a: [unclosed\n")
            self.assertEqual(inventory_utils._yaml_load(path), {})

    def test_is_valid_ip_returns_false_for_non_string_object(self):
        class BadStr:
            def __str__(self):
                raise TypeError("no str")

        self.assertFalse(inventory_utils.is_valid_ip(BadStr()))


class ConfigNarrowTest(unittest.TestCase):
    def test_validate_config_file_returns_validation_error_on_bad_yaml(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "framework.yaml")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("a: [unclosed\n")
            ok, errors = config_validator.validate_config_file(path)
        self.assertFalse(ok)
        self.assertEqual(len(errors), 1)
        self.assertIn("配置文件解析失败", errors[0].message)

    def test_optional_sections_fall_back_on_import_error(self):
        with mock.patch(
            "common.framework_config.default_section_names", side_effect=ImportError("boom")
        ):
            names = config_validator.optional_section_names()
        self.assertIn("inventory", names)
        self.assertNotIn("defaults", names)

    def test_current_user_always_returns_string(self):
        self.assertIsInstance(audit._current_user(), str)


class AlertNarrowTest(unittest.TestCase):
    def test_load_state_returns_empty_on_corrupt_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "state.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{not json")
            self.assertEqual(dedup_state.load_state(path), {})

    def test_parse_json_or_delim_falls_back_to_fields(self):
        parsed = alert._parse_json_or_delim("a|b", {"fields": ["x", "y"]}, {})
        self.assertEqual(parsed, {"x": "a", "y": "b"})

    def test_load_config_raises_config_parse_error_on_invalid_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "config.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{not json")
            with self.assertRaises(ConfigParseError):
                alert.load_config(path)


class MenusNarrowTest(unittest.TestCase):
    def test_load_config_returns_empty_on_invalid_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "menu_config.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{not json")
            with (
                mock.patch.object(hshyj, "CONFIG_FILE", path),
                mock.patch.object(hshyj, "safe_print") as printer,
            ):
                self.assertEqual(hshyj._load_config(), [])
            self.assertIn("读取配置文件失败", printer.call_args.args[0])


class MonitorNarrowTest(unittest.TestCase):
    def test_query_one_app_marks_failed_on_bad_json(self):
        with mock.patch.object(check_nacos, "_http_get_json", return_value=(True, "{bad")):
            app, ips, failed = check_nacos._query_one_app("nacos:8848", "tok", "app1")
        self.assertEqual(app, "app1")
        self.assertEqual(ips, [])
        self.assertTrue(failed)

    def test_gonghao_build_patterns_reports_error_on_value_error(self):
        with (
            mock.patch.object(
                gonghao, "build_mpaasend_file_patterns", side_effect=ValueError("bad date")
            ),
            mock.patch.object(gonghao, "safe_print") as printer,
        ):
            self.assertIsNone(gonghao._step_build_patterns("20240101", "20240102"))
        self.assertIn("[ERROR]", printer.call_args.args[0])


class SqlNarrowTest(unittest.TestCase):
    def test_run_mysql_subprocess_returns_failure_on_start_error(self):
        class _FakeExecutor:
            def _start_proc(self, *args, **kwargs):
                raise OSError("spawn failed")

        ok, out, err, elapsed = dml_runner._run_mysql_subprocess(
            _FakeExecutor(), ["mysql"], b"SELECT 1", 10
        )
        self.assertFalse(ok)
        self.assertEqual(out, "")
        self.assertEqual(err, "spawn failed")
        self.assertEqual(elapsed, 0.0)


class ServiceNarrowTest(unittest.TestCase):
    def test_get_inventory_data_returns_empty_on_import_error(self):
        with (
            mock.patch("common.ansible_ops.get_ansible_bin", side_effect=ImportError("no ansible")),
            mock.patch.object(manage_service, "safe_print"),
        ):
            self.assertEqual(manage_service.get_inventory_data(), {})

    def test_env_check_inventory_reports_parse_failure(self):
        with (
            mock.patch.object(env_check.os.path, "isfile", return_value=True),
            mock.patch("common.inventory_utils.get_raw_inventory", side_effect=OSError("io error")),
        ):
            ok, label, message = env_check._check_inventory()
        self.assertFalse(ok)
        self.assertEqual(label, "清单")
        self.assertIn("解析失败", message)


if __name__ == "__main__":
    unittest.main()
