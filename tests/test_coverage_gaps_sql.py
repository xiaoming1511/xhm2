#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""低覆盖模块关键路径补测（modules/sql/execute_sql 侧）。

- ``config._abs_dirs``：YAML 把白名单误写成标量时的归一化，以及空白条目跳过；
- ``task_types`` 的延迟导入包装：prepare/execute 委托到真实实现，避免为了
  「类型已登记」而静默丢掉返回值。
"""

import os
import sys
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from modules.sql.execute_sql import config as sql_config
from modules.sql.execute_sql import task_types


class AbsDirsTest(unittest.TestCase):
    """execute_sql.config._abs_dirs：输出目录白名单的归一化。"""

    def test_scalar_string_becomes_single_entry(self):
        """配置写成 ``allowed_output_dirs: dpzs_data`` 时按单元素列表展开。

        直接迭代字符串会逐字符展开成 <root>/d、<root>/p…，让全部合法输出
        路径被白名单静默拒绝。
        """
        with mock.patch("common.paths.get_repo_root", return_value="/repo"):
            self.assertEqual(sql_config._abs_dirs("dpzs_data"), ["/repo/dpzs_data"])

    def test_blank_items_are_skipped(self):
        """空白条目跳过，绝对路径原样保留，相对路径按仓库根展开。"""
        with mock.patch("common.paths.get_repo_root", return_value="/repo"):
            self.assertEqual(
                sql_config._abs_dirs(["", "   ", "/abs", "rel"]), ["/abs", "/repo/rel"]
            )

    def test_none_and_empty_yield_empty_list(self):
        """缺省/空配置得到空白名单，不抛异常。"""
        with mock.patch("common.paths.get_repo_root", return_value="/repo"):
            self.assertEqual(sql_config._abs_dirs(None), [])
            self.assertEqual(sql_config._abs_dirs([]), [])


class TaskTypesDelegationTest(unittest.TestCase):
    """task_types 内置类型的延迟导入包装必须原样转发参数与返回值。"""

    def test_prepare_dump_delegates(self):
        """dump 的 prepare 委托到 task_preparer._prepare_dump。"""
        preparer = mock.Mock()
        preparer._prepare_dump.return_value = {"prepared": "dump"}
        with mock.patch.object(task_types, "_preparer", return_value=preparer):
            result = task_types._prepare_dump(0, {"a": 1}, {"d": "x"}, "标签")
        self.assertEqual(result, {"prepared": "dump"})
        preparer._prepare_dump.assert_called_once_with(0, {"a": 1}, {"d": "x"}, "标签", False)

    def test_prepare_clickhouse_delegates_with_auto_hint(self):
        """clickhouse 的 prepare 连同 auto_hint 一并转发。"""
        preparer = mock.Mock()
        preparer._prepare_clickhouse.return_value = {"prepared": "ch"}
        with mock.patch.object(task_types, "_preparer", return_value=preparer):
            result = task_types._prepare_clickhouse(2, {}, {}, "l", True)
        self.assertEqual(result, {"prepared": "ch"})
        preparer._prepare_clickhouse.assert_called_once_with(2, {}, {}, "l", True)

    def test_execute_dump_delegates(self):
        """dump 的 execute 委托到 execute_sql._execute_dump。"""
        executor = mock.Mock()
        executor._execute_dump.return_value = (True, 3, "")
        with mock.patch.object(task_types, "_executor", return_value=executor):
            result = task_types._execute_dump({"t": 1}, {"p": 2}, "l")
        self.assertEqual(result, (True, 3, ""))
        executor._execute_dump.assert_called_once_with({"t": 1}, {"p": 2}, "l")

    def test_execute_clickhouse_delegates(self):
        """clickhouse 的 execute 委托到 execute_sql._execute_clickhouse。"""
        executor = mock.Mock()
        executor._execute_clickhouse.return_value = (False, 0, "boom")
        with mock.patch.object(task_types, "_executor", return_value=executor):
            result = task_types._execute_clickhouse({"t": 1}, {"p": 2}, "l")
        self.assertEqual(result, (False, 0, "boom"))
        executor._execute_clickhouse.assert_called_once_with({"t": 1}, {"p": 2}, "l")


if __name__ == "__main__":
    unittest.main()
