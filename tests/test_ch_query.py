#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""menus/ch_query 命令解析、模板渲染与结果展示的单元测试。

不连接 ClickHouse：执行层只测「只读校验 / 输出解析 / 表格渲染」等纯函数。
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common.exceptions import XhmError  # noqa: E402
from menus.ch_query import ch_runner, ch_templates  # noqa: E402
from menus.ch_query.ch_commands import (  # noqa: E402
    RECENT_MINUTES,
    VARIANTS,
    parse_command,
    usage_text,
)

FIXED_NOW = datetime(2026, 11, 23, 15, 0, 0)


class ParseCommandTest(unittest.TestCase):
    """命令解析与参数校验。"""

    def test_nycx_5min_window(self):
        request = parse_command(["nycx", "5min"], now=FIXED_NOW)
        self.assertEqual(request.vid, "nycx_5min")
        self.assertEqual(request.template, "nycx_5min.sql")
        # 默认 sql_time_format 与日志表时间列同形（2026-11-23 15:00:00）
        self.assertEqual(request.params["end_time"], "2026-11-23 15:00:00")
        self.assertEqual(request.params["start_time"], "2026-11-23 14:55:00")
        self.assertEqual(request.params["minutes"], str(RECENT_MINUTES))

    def test_nycx_range_compact_input(self):
        """主用写法：无分隔符的 YYYYMMDDHHMM（SQL 里仍按 sql_time_format 输出）。"""
        request = parse_command(
            ["nycx", "/carry/reApply", "202611231000", "202611231100"],
            now=FIXED_NOW)
        self.assertEqual(request.params["interface"], "/carry/reApply")
        self.assertEqual(request.params["start_time"], "2026-11-23 10:00:00")
        self.assertEqual(request.params["end_time"], "2026-11-23 11:00:00")

    def test_nycx_range_compact_date_only(self):
        """8 位按当天 00:00 起算。"""
        request = parse_command(
            ["nycx", "/a", "20261123", "202611231100"], now=FIXED_NOW)
        self.assertEqual(request.params["start_time"], "2026-11-23 00:00:00")
        self.assertEqual(request.params["end_time"], "2026-11-23 11:00:00")

    def test_nycx_range_compact_with_seconds(self):
        """14 位按秒级解析；输出格式默认到秒，秒值保留。"""
        request = parse_command(
            ["nycx", "/a", "20261123100030", "20261123110045"], now=FIXED_NOW)
        self.assertEqual(request.params["start_time"], "2026-11-23 10:00:30")
        self.assertEqual(request.params["end_time"], "2026-11-23 11:00:45")

    def test_invalid_compact_time_rejected(self):
        """202613231400：13 月，位数对但日期非法。"""
        with self.assertRaises(XhmError):
            parse_command(
                ["nycx", "/a", "202613231400", "202611231100"], now=FIXED_NOW)

    def test_legacy_dashed_input_still_supported(self):
        request = parse_command(
            ["nycx", "/a", "2026-11-23 10:00", "2026-11-23 11:00"], now=FIXED_NOW)
        self.assertEqual(request.params["start_time"], "2026-11-23 10:00:00")

    def test_compact_sql_format_configurable(self):
        """把 ch_query.sql_time_format 改成紧凑写法即可回退（模板配套改）。"""
        with patch("menus.ch_query.ch_commands.get_config",
                   side_effect=lambda section, key, default=None:
                   "%Y%m%d%H%M" if key == "sql_time_format" else default):
            request = parse_command(
                ["nycx", "/a", "202611231000", "202611231100"], now=FIXED_NOW)
        self.assertEqual(request.params["start_time"], "202611231000")

    def test_nycx_5min_case_insensitive(self):
        self.assertEqual(
            parse_command(["NYCX", "5MIN"], now=FIXED_NOW).vid, "nycx_5min")

    def test_nycx_range_split_tokens(self):
        """时间带空格被拆成多个 token 时（旧写法），应能自动合并解析。"""
        request = parse_command(
            ["nycx", "/carry/reApply", "2026-11-23", "10:00:00",
             "2026-11-23", "11:00:00"],
            now=FIXED_NOW)
        self.assertEqual(request.vid, "nycx_range")
        self.assertEqual(request.params["interface"], "/carry/reApply")
        self.assertEqual(request.params["start_time"], "2026-11-23 10:00:00")
        self.assertEqual(request.params["end_time"], "2026-11-23 11:00:00")

    def test_nycx_range_single_argument(self):
        """整段时间用引号包成一个参数时同样可解析。"""
        request = parse_command(
            ["nycx", "/carry/reApply", "2026-11-23 10:00", "2026-11-23T11:30"],
            now=FIXED_NOW)
        self.assertEqual(request.params["start_time"], "2026-11-23 10:00:00")
        self.assertEqual(request.params["end_time"], "2026-11-23 11:30:00")

    def test_nyshowerror_range(self):
        request = parse_command(
            ["nyshowerror", "/carry/reApply", "2026-11-23 10:00",
             "2026-11-23 11:00"],
            now=FIXED_NOW)
        self.assertEqual(request.vid, "nyshowerror_range")
        self.assertEqual(request.template, "nyshowerror_interface_range.sql")
        self.assertEqual(request.params["interface"], "/carry/reApply")

    def test_empty_command(self):
        with self.assertRaises(XhmError):
            parse_command([])

    def test_unknown_command(self):
        with self.assertRaises(XhmError):
            parse_command(["nycxerror", "5min"])

    def test_missing_arguments(self):
        with self.assertRaises(XhmError):
            parse_command(["nycx"], now=FIXED_NOW)

    def test_unrecognized_time(self):
        with self.assertRaises(XhmError):
            parse_command(
                ["nycx", "/a", "2026-13-01", "2026-11-23 11:00"],
                now=FIXED_NOW)

    def test_end_not_after_start(self):
        with self.assertRaises(XhmError):
            parse_command(
                ["nycx", "/a", "2026-11-23 11:00", "2026-11-23 11:00"],
                now=FIXED_NOW)

    def test_range_over_limit(self):
        """默认上限 24 小时，超过应直接拒绝。"""
        with patch("menus.ch_query.ch_commands.get_config",
                   side_effect=lambda section, key, default=None: 24):
            with self.assertRaises(XhmError):
                parse_command(
                    ["nycx", "/a", "2026-11-01 00:00", "2026-11-23 11:00"],
                    now=FIXED_NOW)

    def test_illegal_interface_rejected(self):
        """接口名是唯一进入 SQL 的用户输入，必须挡住引号注入。"""
        with self.assertRaises(XhmError):
            parse_command(
                ["nycx", "/a';DROP TABLE t;--", "2026-11-23 10:00",
                 "2026-11-23 11:00"],
                now=FIXED_NOW)

    def test_extra_trailing_arguments(self):
        with self.assertRaises(XhmError):
            parse_command(
                ["nycx", "/a", "2026-11-23 10:00", "2026-11-23 11:00", "extra"],
                now=FIXED_NOW)

    def test_future_range_warning(self):
        request = parse_command(
            ["nycx", "/a", "2026-11-23 16:00", "2026-11-23 17:00"],
            now=FIXED_NOW)
        self.assertTrue(request.warnings)

    def test_usage_text_lists_all_variants(self):
        text = usage_text()
        for variant in VARIANTS:
            self.assertIn(variant.usage, text)


class TemplateTest(unittest.TestCase):
    """SQL 模板：集中预留、就绪判断与占位符渲染。"""

    def test_all_templates_pending_before_sql_arrives(self):
        """当前仓库内模板均为待接入状态，执行前应被识别出来。"""
        for variant in VARIANTS:
            status = ch_templates.template_status(variant.template)
            self.assertFalse(status.ready, "{} 不应被视为已接入".format(variant.template))
            self.assertTrue(status.reason)

    def test_render_pending_template_reports_path(self):
        with self.assertRaises(ch_templates.TemplateError) as ctx:
            ch_templates.render_template(
                VARIANTS[0].template, {"start_time": "", "end_time": ""})
        self.assertIn(VARIANTS[0].template, str(ctx.exception))

    def test_render_text_substitutes(self):
        sql = ch_templates.render_text(
            "SELECT '{{interface}}', toDateTime('{{start_time}}')",
            {"interface": "/carry/reApply", "start_time": "2026-11-23 10:00:00"})
        self.assertEqual(
            sql, "SELECT '/carry/reApply', toDateTime('2026-11-23 10:00:00')")

    def test_render_text_missing_param(self):
        with self.assertRaises(ch_templates.TemplateError):
            ch_templates.render_text("SELECT '{{interface}}'", {})

    def test_render_text_keeps_clickhouse_braces(self):
        """ClickHouse 的 {name:Type} 语法不能被当成占位符。"""
        sql = ch_templates.render_text(
            "SELECT {a:UInt8} FROM t WHERE x = '{{interface}}'",
            {"interface": "/a"})
        self.assertIn("{a:UInt8}", sql)
        self.assertIn("'/a'", sql)

    def test_comment_placeholder_is_optional(self):
        """只出现在注释里的占位符不应强制要求参数。"""
        sql = ch_templates.render_text(
            "-- 上限 {{limit}}\nSELECT '{{interface}}'", {"interface": "/a"})
        self.assertIn("{{limit}}", sql)
        self.assertIn("'/a'", sql)

    def test_template_path_rejects_directory(self):
        with self.assertRaises(ch_templates.TemplateError):
            ch_templates.template_path("../evil.sql")


class ReadOnlyGuardTest(unittest.TestCase):
    """执行前只读校验。"""

    def test_select_allowed(self):
        ch_runner.ensure_read_only("SELECT 1")

    def test_with_allowed(self):
        ch_runner.ensure_read_only("WITH t AS (SELECT 1) SELECT * FROM t")

    def test_ddl_rejected(self):
        with self.assertRaises(ch_templates.TemplateError):
            ch_runner.ensure_read_only("DROP TABLE t")

    def test_multi_statement_rejected(self):
        with self.assertRaises(ch_templates.TemplateError):
            ch_runner.ensure_read_only("SELECT 1; DROP TABLE t")

    def test_semicolon_in_string_allowed(self):
        ch_runner.ensure_read_only("SELECT ';' AS a")

    def test_comment_only_rejected(self):
        with self.assertRaises(ch_templates.TemplateError):
            ch_runner.ensure_read_only("-- 只有注释")

    def test_split_statements(self):
        self.assertEqual(
            ch_runner.split_statements("SELECT 1; SELECT 2;"),
            ["SELECT 1", "SELECT 2"])


class OutputParseTest(unittest.TestCase):
    """TabSeparatedWithNames 输出解析与表格渲染。"""

    def _write(self, content):
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".tsv", delete=False, encoding="utf-8", newline="")
        handle.write(content)
        handle.close()
        self.addCleanup(os.remove, handle.name)
        return handle.name

    def test_parse_header_and_rows(self):
        path = self._write("iface\ttotal\n/a\t10\n/b\t20\n")
        headers, rows, total, truncated = ch_runner._parse_output(path, 10)
        self.assertEqual(headers, ["iface", "total"])
        self.assertEqual(rows, [["/a", "10"], ["/b", "20"]])
        self.assertEqual(total, 2)
        self.assertFalse(truncated)

    def test_parse_truncates_to_display_cap(self):
        path = self._write("a\n1\n2\n3\n")
        headers, rows, total, truncated = ch_runner._parse_output(path, 2)
        self.assertEqual(headers, ["a"])
        self.assertEqual(len(rows), 2)
        self.assertEqual(total, 3)
        self.assertTrue(truncated)

    def test_parse_empty_file(self):
        path = self._write("")
        self.assertEqual(ch_runner._parse_output(path, 10), ([], [], 0, False))

    def test_format_table(self):
        lines = ch_runner.format_table(
            ["接口", "调用量"], [["/a", "10"], ["/bill/pay", "200"]],
            cell_limit=20, total_width=80)
        self.assertIn("接口", lines[0])
        self.assertIn("调用量", lines[0])
        self.assertTrue(set(lines[1]) == {"-"})
        self.assertEqual(len(lines), 4)
        self.assertIn("/bill/pay", lines[3])

    def test_format_table_empty(self):
        self.assertEqual(ch_runner.format_table([], []), ["(无数据)"])


class DisplayTest(unittest.TestCase):
    """结果展示：默认不截断、不被终端宽度压缩。"""

    LONG_ERROR = "省 CRM 调用国网通接口异常：[7] 在线公司静默失败，返回码 500"

    def test_table_does_not_truncate_cells_by_default(self):
        lines = ch_runner.format_table(["error_info"], [[self.LONG_ERROR]], cell_limit=0)
        self.assertIn(self.LONG_ERROR, lines[2])
        self.assertNotIn("...", lines[2])

    def test_table_keeps_all_columns_readable(self):
        """宽表（8 列）不再压缩列宽，每个值都完整出现。"""
        headers = ["time", "api", "avg_duration_ms", "total_count",
                   "success_count", "success_avg", "fail_avg", "sysfail_avg"]
        row = ["2026-11-25 08:19:00", "personcustominstall", "6590.4",
               "15", "15", "100", "0", "0"]
        joined = "\n".join(ch_runner.format_table(headers, [row], cell_limit=0))
        for value in row:
            self.assertIn(value, joined)

    def test_table_can_still_be_truncated_explicitly(self):
        lines = ch_runner.format_table(["error_info"], [[self.LONG_ERROR]], cell_limit=10)
        self.assertIn("...", lines[2])
        self.assertNotIn(self.LONG_ERROR, lines[2])

    def test_vertical_lists_every_field(self):
        lines = ch_runner.format_vertical(
            ["api", "error_info"],
            [["personcustominstall", self.LONG_ERROR]])
        joined = "\n".join(lines)
        self.assertIn("第 1 条", joined)
        self.assertIn("api", joined)
        self.assertIn("error_info", joined)
        self.assertIn(self.LONG_ERROR, joined)

    def test_vertical_empty(self):
        self.assertEqual(ch_runner.format_vertical([], []), ["(无数据)"])


class MenuStructureTest(unittest.TestCase):
    """菜单入口结构（不进入交互循环）。"""

    def test_menu_items_have_handler(self):
        from menus.ch_query.ch_query import build_menus

        items = build_menus()
        self.assertGreaterEqual(len(items), 3)
        for item in items:
            self.assertTrue(item.handler is not None, item.title)
            self.assertTrue(item.key)

    def test_execute_argv_rejects_bad_command(self):
        from menus.ch_query.ch_query import execute_argv

        self.assertEqual(execute_argv(["unknown"]), 2)

    def test_execute_argv_dry_run_on_pending_template(self):
        """模板未接入时 dry-run 返回参数错误码，而不是抛异常。"""
        from menus.ch_query.ch_query import execute_argv

        self.assertEqual(execute_argv(["nycx", "5min"], dry_run=True), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
