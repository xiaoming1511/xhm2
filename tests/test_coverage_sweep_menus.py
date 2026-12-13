#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""覆盖率收尾：menus 侧配置回退与执行清理分支补测。

- ``ch_runner``：配置项非法/缺失回退默认、模板渲染成功路径、查询结果
  临时文件删除失败不掩盖查询结果、超宽表格收缩列宽。
"""

import os
import sys
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from menus.ch_query import ch_runner
from menus.ch_query.ch_commands import QueryRequest


def _request():
    """构造一个最小可用的查询请求（不触发模板文件读取）。"""
    return QueryRequest(vid="nycx_5min", command="nycx", title="demo", params={})


class ChRunnerConfigFallbackTest(unittest.TestCase):
    """配置读取的默认值与非法值回退。"""

    def test_display_row_limit_defaults(self):
        """未配置 max_display_rows 时回退 200。"""
        with mock.patch.object(ch_runner, "get_config", side_effect=lambda s, k, d: d):
            self.assertEqual(ch_runner.max_display_rows(), 200)

    def test_query_timeout_defaults(self):
        """未配置 timeout 时回退 60 秒。"""
        with mock.patch.object(ch_runner, "get_config", side_effect=lambda s, k, d: d):
            self.assertEqual(ch_runner.query_timeout(), 60)


class ChRunnerRenderAndCleanupTest(unittest.TestCase):
    """render_sql 与 run_query 的错误清理边界。"""

    def test_render_sql_returns_validated_single_statement(self):
        """模板渲染成功后必须经过只读校验再返回。"""
        with mock.patch.object(ch_runner, "render_template", return_value="SELECT 1"):
            self.assertEqual(ch_runner.render_sql(_request(), limit=5), "SELECT 1")

    def test_remove_failure_does_not_mask_result(self):
        """临时文件删除失败（权限/占用）不能把已拿到的查询结果变成异常。"""
        with (
            mock.patch.object(ch_runner, "render_sql", return_value="SELECT 1"),
            mock.patch.object(ch_runner, "target_database", return_value=""),
            mock.patch.object(ch_runner, "query_timeout", return_value=60),
            mock.patch.object(ch_runner, "_output_path", return_value="/tmp/xhm_ch_missing.tsv"),
            mock.patch.object(ch_runner, "run_ch_streaming", return_value=(True, "", "")),
            mock.patch.object(ch_runner, "_parse_output", return_value=([], [], 0, False)),
            mock.patch.object(ch_runner, "target_host", return_value="ch"),
            mock.patch.object(ch_runner.os.path, "exists", return_value=True),
            mock.patch.object(ch_runner.os, "remove", side_effect=OSError("busy")),
        ):
            result = ch_runner.run_query(_request())
        self.assertEqual(result.total_rows, 0)


class ChRunnerFormatTableTest(unittest.TestCase):
    """超宽表格按总宽度收缩列宽。"""

    def test_total_width_shrinks_widest_columns(self):
        """显式给 total_width 时逐列收缩，直到放得下或到最小宽度 4。"""
        lines = ch_runner.format_table(
            ["a", "b"], [["xxxxx", "yyyyy"]], cell_limit=0, total_width=9
        )
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("a"))

    def test_total_width_shrink_pins_exact_columns(self):
        """收缩到最小宽度 4 后单元格被截断、分隔线按最终列宽生成。"""
        lines = ch_runner.format_table(
            ["a", "b"], [["xxxxx", "yyyyy"]], cell_limit=0, total_width=9
        )
        self.assertEqual(lines, ["a     b", "----------", "x...  y..."])


if __name__ == "__main__":
    unittest.main()
