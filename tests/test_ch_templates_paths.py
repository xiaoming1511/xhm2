# -*- coding: utf-8 -*-
"""ch_templates 关键路径补充测试：就绪判断、占位符渲染与异常分支。

只操作临时目录（通过 patch SQL_DIR 重定向），不依赖仓库内真实模板。
"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common.exceptions import XhmError
from menus.ch_query import ch_templates


class TemplatePathTest(unittest.TestCase):
    """模板名只允许纯文件名，拒绝目录穿越。"""

    def test_absolute_path_lives_in_sql_dir(self):
        path = ch_templates.template_path("demo.sql")
        self.assertEqual(path, os.path.join(ch_templates.SQL_DIR, "demo.sql"))
        self.assertTrue(os.path.isabs(path))

    def test_rejects_empty_name(self):
        with self.assertRaises(ch_templates.TemplateError):
            ch_templates.template_path("")

    def test_rejects_directory_components(self):
        for name in ("../evil.sql", "sub/evil.sql", "/abs/evil.sql", "a/b"):
            with self.assertRaises(ch_templates.TemplateError):
                ch_templates.template_path(name)

    def test_template_error_is_xhm_error(self):
        self.assertTrue(issubclass(ch_templates.TemplateError, XhmError))


class StripCommentsTest(unittest.TestCase):
    """注释剔除用于判断「是否真的有可执行语句」。"""

    def test_block_comment_replaced_by_space(self):
        self.assertEqual(ch_templates.strip_comments("SELECT/*x*/1"), "SELECT 1")

    def test_multiline_block_comment(self):
        self.assertEqual(ch_templates.strip_comments("a/*\nb\n*/c"), "a c")

    def test_line_comment_replaced_by_space(self):
        self.assertEqual(
            ch_templates.strip_comments("SELECT 1 -- note\nFROM t"),
            "SELECT 1  \nFROM t",
        )

    def test_comment_only_becomes_blank(self):
        self.assertEqual(ch_templates.strip_comments("-- x\n/* y */").strip(), "")


class PlaceholderExtractTest(unittest.TestCase):
    """占位符提取：保序去重，且不误伤 ClickHouse 的 {name:Type}。"""

    def test_order_and_dedup(self):
        self.assertEqual(ch_templates._placeholders("{{b}} {{a}} {{b}}"), ["b", "a"])

    def test_ignores_spaces_and_clickhouse_braces(self):
        self.assertEqual(
            ch_templates._placeholders("{{ a }} {a:UInt8} {{x}}"),
            ["x"],
        )

    def test_empty_text_has_no_placeholders(self):
        self.assertEqual(ch_templates._placeholders(""), [])


class _TempSqlDirMixin:
    """把模块级 SQL_DIR 指向临时目录，并保证清理。"""

    def setUp(self):
        super().setUp()
        self.work = tempfile.mkdtemp(prefix="xhm_test_tpl_")
        self.addCleanup(shutil.rmtree, self.work, True)
        patcher = mock.patch.object(ch_templates, "SQL_DIR", self.work)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write(self, name, content, encoding="utf-8"):
        path = os.path.join(self.work, name)
        with open(path, "w", encoding=encoding, newline="") as handle:
            handle.write(content)
        return path


class TemplateStatusTest(_TempSqlDirMixin, unittest.TestCase):
    """template_status 的四种未就绪原因与就绪分支。"""

    def test_missing_file(self):
        status = ch_templates.template_status("missing.sql")
        self.assertFalse(status.ready)
        self.assertEqual(status.reason, "模板文件不存在")
        self.assertEqual(status.path, os.path.join(self.work, "missing.sql"))
        self.assertEqual(status.placeholders, [])

    def test_read_failure_oserror(self):
        self._write("broken.sql", "SELECT 1")
        with mock.patch.object(ch_templates, "read_text_auto", side_effect=OSError("权限不足")):
            status = ch_templates.template_status("broken.sql")
        self.assertFalse(status.ready)
        self.assertEqual(status.reason, "模板读取失败：权限不足")
        self.assertEqual(status.path, os.path.join(self.work, "broken.sql"))

    def test_read_failure_unicode_error(self):
        self._write("bad_enc.sql", "SELECT 1")
        with mock.patch.object(
            ch_templates, "read_text_auto", side_effect=UnicodeError("bad bytes")
        ):
            status = ch_templates.template_status("bad_enc.sql")
        self.assertFalse(status.ready)
        self.assertIn("模板读取失败", status.reason)

    def test_pending_marker_wins_and_keeps_placeholders(self):
        self._write(
            "pending.sql",
            "-- XHM-TEMPLATE-PENDING\nSELECT '{{interface}}', '{{start_time}}'",
        )
        status = ch_templates.template_status("pending.sql")
        self.assertFalse(status.ready)
        self.assertEqual(
            status.reason,
            "模板待接入（文件含 {} 标记）".format(ch_templates.PENDING_MARK),
        )
        self.assertEqual(status.placeholders, ["interface", "start_time"])

    def test_pending_marker_in_comment_still_blocks(self):
        self._write("marker_only.sql", "-- XHM-TEMPLATE-PENDING\n")
        status = ch_templates.template_status("marker_only.sql")
        self.assertFalse(status.ready)
        self.assertIn(ch_templates.PENDING_MARK, status.reason)

    def test_empty_file_is_not_ready(self):
        self._write("empty.sql", "")
        status = ch_templates.template_status("empty.sql")
        self.assertFalse(status.ready)
        self.assertEqual(status.reason, "模板中没有可执行的 SQL")
        self.assertEqual(status.placeholders, [])

    def test_comment_only_file_is_not_ready(self):
        self._write("comments.sql", "-- 只有行注释\n/* 只有块注释 */\n")
        status = ch_templates.template_status("comments.sql")
        self.assertFalse(status.ready)
        self.assertEqual(status.reason, "模板中没有可执行的 SQL")

    def test_ready_template(self):
        self._write("ready.sql", "SELECT '{{a}}', '{{b}}' FROM t WHERE x = {{c}}")
        status = ch_templates.template_status("ready.sql")
        self.assertTrue(status.ready)
        self.assertEqual(status.reason, "")
        self.assertEqual(status.placeholders, ["a", "b", "c"])
        self.assertEqual(status.path, os.path.join(self.work, "ready.sql"))

    def test_placeholder_only_in_comment_is_not_required(self):
        self._write("commented.sql", "-- 示例 {{limit}}\nSELECT 1")
        status = ch_templates.template_status("commented.sql")
        self.assertTrue(status.ready)
        self.assertEqual(status.placeholders, [])


class LoadTemplateTest(_TempSqlDirMixin, unittest.TestCase):
    """load_template 的成功读取与失败包装。"""

    def test_reads_utf8_with_wide_characters(self):
        content = "SELECT '宽字符：中文与全角（）' AS note\n"
        self._write("wide.sql", content)
        self.assertEqual(ch_templates.load_template("wide.sql"), content)

    def test_reads_gbk_file(self):
        content = "SELECT '中文注释' AS note\n"
        self._write("gbk.sql", content, encoding="gbk")
        self.assertEqual(ch_templates.load_template("gbk.sql"), content)

    def test_missing_file_raises_template_error_with_path(self):
        with self.assertRaises(ch_templates.TemplateError) as ctx:
            ch_templates.load_template("missing.sql")
        message = str(ctx.exception)
        self.assertIn("读取 SQL 模板失败", message)
        self.assertIn(os.path.join(self.work, "missing.sql"), message)

    def test_read_failure_is_wrapped(self):
        self._write("denied.sql", "SELECT 1")
        with mock.patch.object(ch_templates, "read_text_auto", side_effect=OSError("denied")):
            with self.assertRaises(ch_templates.TemplateError) as ctx:
                ch_templates.load_template("denied.sql")
        self.assertIn("denied", str(ctx.exception))


class RenderTextTest(unittest.TestCase):
    """render_text：精确替换、缺失参数、宽字符与转义。"""

    def test_substitutes_every_occurrence(self):
        sql = ch_templates.render_text(
            "SELECT '{{interface}}' WHERE a = '{{interface}}' AND t = '{{start_time}}'",
            {"interface": "/carry/reApply", "start_time": "2026-11-23 10:00:00"},
        )
        self.assertEqual(
            sql,
            "SELECT '/carry/reApply' WHERE a = '/carry/reApply' AND t = '2026-11-23 10:00:00'",
        )

    def test_missing_params_message_is_exact(self):
        with self.assertRaises(ch_templates.TemplateError) as ctx:
            ch_templates.render_text("SELECT '{{a}}', '{{b}}'", {})
        self.assertEqual(
            str(ctx.exception),
            "SQL 模板缺少参数：a, b（已有：无）",
        )

    def test_missing_params_lists_existing_sorted(self):
        with self.assertRaises(ch_templates.TemplateError) as ctx:
            ch_templates.render_text("{{a}} {{b}}", {"d": "1", "c": "2"})
        self.assertEqual(
            str(ctx.exception),
            "SQL 模板缺少参数：a, b（已有：c, d）",
        )

    def test_empty_template_renders_empty(self):
        self.assertEqual(ch_templates.render_text("", {}), "")

    def test_wide_characters_preserved(self):
        sql = ch_templates.render_text(
            "SELECT '接口：{{interface}}' AS 名称", {"interface": "/账单/支付"}
        )
        self.assertEqual(sql, "SELECT '接口：/账单/支付' AS 名称")

    def test_backslashes_and_braces_are_literal(self):
        value = r"a\1b{{x}}&$\g<0>"
        sql = ch_templates.render_text("SELECT '{{v}}'", {"v": value})
        self.assertEqual(sql, "SELECT '" + value + "'")

    def test_placeholder_with_spaces_is_not_a_placeholder(self):
        sql = ch_templates.render_text("SELECT '{{ a }}'", {"a": "1"})
        self.assertEqual(sql, "SELECT '{{ a }}'")

    def test_values_are_stringified(self):
        self.assertEqual(ch_templates.render_text("{{n}}", {"n": 5}), "5")

    def test_comment_placeholder_substituted_when_provided(self):
        sql = ch_templates.render_text(
            "-- 上限 {{limit}}\nSELECT '{{interface}}'",
            {"interface": "/a", "limit": "10"},
        )
        self.assertEqual(sql, "-- 上限 10\nSELECT '/a'")


class RenderTemplateTest(_TempSqlDirMixin, unittest.TestCase):
    """render_template：就绪校验 + 加载 + 渲染。"""

    def test_renders_ready_template(self):
        self._write("ok.sql", "SELECT '{{a}}', '{{b}}'")
        self.assertEqual(
            ch_templates.render_template("ok.sql", {"a": "1", "b": "2"}),
            "SELECT '1', '2'",
        )

    def test_not_ready_reports_path_and_reason(self):
        self._write("pending.sql", "-- XHM-TEMPLATE-PENDING\nSELECT 1")
        with self.assertRaises(ch_templates.TemplateError) as ctx:
            ch_templates.render_template("pending.sql", {})
        message = str(ctx.exception)
        self.assertIn("SQL 模板尚未就绪", message)
        self.assertIn(os.path.join(self.work, "pending.sql"), message)
        self.assertIn(ch_templates.PENDING_MARK, message)

    def test_missing_template_reports_not_ready(self):
        with self.assertRaises(ch_templates.TemplateError) as ctx:
            ch_templates.render_template("missing.sql", {})
        self.assertIn("模板文件不存在", str(ctx.exception))

    def test_ready_template_missing_param_raises(self):
        self._write("ok.sql", "SELECT '{{a}}'")
        with self.assertRaises(ch_templates.TemplateError):
            ch_templates.render_template("ok.sql", {})

    def test_illegal_name_raises(self):
        with self.assertRaises(ch_templates.TemplateError):
            ch_templates.render_template("../evil.sql", {})


if __name__ == "__main__":
    unittest.main()
