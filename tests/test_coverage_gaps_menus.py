#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""低覆盖模块关键路径补测（menus 侧）。

覆盖 ``ch_query.ch_commands`` 的校验/解析错误分支与 ``menu_tools`` 的
参数收集中断：
- 非「最近 N 分钟」请求的摘要文案；
- 整数配置项非法值回退默认（菜单不能因配置 typo 崩溃）；
- 时间范围「结束晚于当前」告警、时间解析失败、接口名缺失/过长；
- 时间 token 少于/多于两处、两时间之间夹带无法识别内容；
- nyshowerror 无参数；参数收集器返回 False 时整单取消。

这些都是 SQL 注入防护与用户误输入的实际入口，均不连接数据库。
"""

import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common.exceptions import ValidationError
from menus import menu_tools
from menus.ch_query import ch_commands

NOW = datetime(2026, 11, 23, 15, 0, 0)


class ChCommandsDescribeTest(unittest.TestCase):
    """QueryRequest.describe：范围查询必须带接口名，5min 查询带窗口说明。"""

    def test_range_request_describe_includes_interface(self):
        """nycx 接口+范围查询的摘要不能漏掉接口名。"""
        request = ch_commands.parse_command(
            ["nycx", "/carry/reApply", "202611231000", "202611231100"], now=NOW
        )
        text = request.describe()
        self.assertIn("/carry/reApply", text)
        self.assertIn("2026-11-23 10:00:00", text)

    def test_recent_request_describe_mentions_minutes(self):
        """5min 查询按「最近 N 分钟」描述，且不带接口占位。"""
        request = ch_commands.parse_command(["nycx", "5min"], now=NOW)
        self.assertIn("最近 5 分钟", request.describe())


class ChCommandsIntSettingTest(unittest.TestCase):
    """ch_commands._int_setting：配置值非法或越界时回退默认。"""

    def test_non_integer_value_falls_back(self):
        """YAML 里写成字符串/复合类型时 int() 抛错，菜单仍可用。"""
        with mock.patch.object(ch_commands, "get_config", return_value="not-a-number"):
            self.assertEqual(ch_commands._int_setting("max_range_hours", 24), 24)

    def test_none_value_falls_back(self):
        """缺省/None 配置不得中断（TypeError 与 ValueError 同口径）。"""
        with mock.patch.object(ch_commands, "get_config", return_value=None):
            self.assertEqual(ch_commands._int_setting("max_range_hours", 24), 24)

    def test_below_minimum_falls_back(self):
        """小于下限的值按默认处理，避免负上限放行任意范围。"""
        with mock.patch.object(ch_commands, "get_config", return_value=-3):
            self.assertEqual(ch_commands._int_setting("max_range_hours", 24, minimum=1), 24)

    def test_valid_value_is_used(self):
        """边界内侧：合法正整数原样返回。"""
        with mock.patch.object(ch_commands, "get_config", return_value=8):
            self.assertEqual(ch_commands._int_setting("max_range_hours", 24), 8)


class ChCommandsValidationTest(unittest.TestCase):
    """ch_commands 的时间/接口校验错误分支。"""

    def test_end_after_now_only_warns(self):
        """结束时间在未来只告警不报错（开始时间未超过当前时间）。"""
        start = NOW - timedelta(hours=1)
        end = NOW + timedelta(hours=1)
        warnings = ch_commands._validate_range(start, end, now=NOW)
        self.assertEqual(len(warnings), 1)
        self.assertIn("结束时间晚于当前时间", warnings[0])

    def test_start_after_now_warns_differently(self):
        """开始时间本身在未来时告警文案指向开始时间。"""
        warnings = ch_commands._validate_range(
            NOW + timedelta(minutes=1), NOW + timedelta(minutes=2), now=NOW
        )
        self.assertIn("开始时间晚于当前时间", warnings[0])

    def test_end_not_after_start_raises(self):
        """结束时间不晚于开始时间必须拒绝（空区间/倒序）。"""
        with self.assertRaises(ValidationError):
            ch_commands._validate_range(NOW, NOW, now=NOW)

    def test_unparseable_time_raises(self):
        """无法识别的时间文本给出可读错误，而不是交给 strptime 崩。"""
        with self.assertRaises(ValidationError) as ctx:
            ch_commands._parse_time("2026-13-99", "开始时间")
        self.assertIn("无法识别", str(ctx.exception))

    def test_missing_interface_raises(self):
        """只有两个时间、没有接口名时必须报「缺少接口名称」而不是空接口透传。"""
        with self.assertRaises(ValidationError) as ctx:
            ch_commands._validate_interface("", "nycx <接口名称> <开始时间> <结束时间>")
        self.assertIn("缺少接口名称", str(ctx.exception))

    def test_overlong_interface_raises(self):
        """超长接口名拒绝，避免超长串进入 SQL。"""
        too_long = "x" * (ch_commands.MAX_INTERFACE_LEN + 1)
        with self.assertRaises(ValidationError) as ctx:
            ch_commands._validate_interface(too_long, "nycx ...")
        self.assertIn("过长", str(ctx.exception))

    def test_illegal_interface_characters_raise(self):
        """SQL 注入字符（引号/分号/空格）一律拒绝。"""
        for bad in ("a'b", "a;b", "a b"):
            with self.assertRaises(ValidationError):
                ch_commands._validate_interface(bad, "nycx ...")

    def test_too_few_time_tokens_raises(self):
        """只有一个时间时提示参数不足。"""
        with self.assertRaises(ValidationError) as ctx:
            ch_commands.parse_command(["nycx", "/iface", "202611231000"], now=NOW)
        self.assertIn("参数不足", str(ctx.exception))

    def test_too_many_time_tokens_raises(self):
        """识别到三处时间时拒绝，避免把第二个时间吞进接口名。"""
        with self.assertRaises(ValidationError) as ctx:
            ch_commands.parse_command(
                ["nycx", "/iface", "202611231000", "202611231100", "202611231200"], now=NOW
            )
        self.assertIn("识别到 3 处时间", str(ctx.exception))

    def test_garbage_between_times_raises(self):
        """两个时间之间夹带无法识别内容时拒绝（防止悄悄拼进 SQL）。"""
        with self.assertRaises(ValidationError) as ctx:
            ch_commands.parse_command(
                ["nycx", "/iface", "202611231000", "junk", "202611231100"], now=NOW
            )
        self.assertIn("无法识别的内容", str(ctx.exception))

    def test_nyshowerror_without_args_raises(self):
        """nyshowerror 不带参数时给出用法提示。"""
        with self.assertRaises(ValidationError) as ctx:
            ch_commands.parse_command(["nyshowerror"], now=NOW)
        self.assertIn("nyshowerror 缺少参数", str(ctx.exception))

    def test_nycx_without_args_raises(self):
        """nycx 不带参数时给出两种用法提示。"""
        with self.assertRaises(ValidationError) as ctx:
            ch_commands.parse_command(["nycx"], now=NOW)
        self.assertIn("nycx 缺少参数", str(ctx.exception))


class MenuToolsCollectCancelTest(unittest.TestCase):
    """menu_tools.collect_task_args：任一收集器返回 False 时整单取消。"""

    def test_invalid_choice_cancels_collection(self):
        """choice 参数输入不在候选内时应返回 None，而不是带着非法值继续执行。"""
        prompt = menu_tools.Prompt(ptype="choice", label="选择", choices=["a", "b"])
        with mock.patch.object(menu_tools, "ask_str", return_value="z"):
            self.assertIsNone(menu_tools.collect_task_args([prompt]))

    def test_valid_choice_returns_args(self):
        """边界内侧：合法选择正常收集。"""
        prompt = menu_tools.Prompt(ptype="choice", label="选择", choices=["a", "b"])
        with mock.patch.object(menu_tools, "ask_str", return_value="a"):
            self.assertEqual(menu_tools.collect_task_args([prompt]), ["a"])

    def test_required_int_cancel_returns_none(self):
        """必填整数留空时取消整个任务（_collect_int 返回 False）。"""
        prompt = menu_tools.Prompt(ptype="int", label="数量", required=True)
        with mock.patch.object(menu_tools, "ask_int", return_value=None):
            self.assertIsNone(menu_tools.collect_task_args([prompt]))


if __name__ == "__main__":
    unittest.main()
