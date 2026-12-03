#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""扩展点注册表契约测试：menus.menu_registry 与 task_types。

评审 P4：这两个注册表此前没有直接用例。契约重点不是内置项本身，而是
登记语义——未知名字如何报错/回退、重名是否拒绝、replace 是否真的覆盖，
以及非法名字/回调在**登记期**就失败，而不是等到运行菜单/任务时才炸。
"""

import io
import os
import sys
import unittest
from contextlib import redirect_stdout

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from menus.menu_registry import (
    available_param_types,
    available_task_runners,
    get_param_collector,
    get_task_runner,
    register_param_type,
    register_task_runner,
)
from modules.sql.execute_sql.task_types import (
    DEFAULT_TASK_TYPE,
    available_task_types,
    get_task_type,
    register_task_type,
    task_type_names,
)


def _runner_a(task, dyn_args):
    """测试用 Task 执行方式 A。"""
    return ["a"]


def _runner_b(task, dyn_args):
    """测试用 Task 执行方式 B。"""
    return ["b"]


def _collector_a(prompt, out):
    """测试用参数收集器 A。"""
    out.append("a")
    return True


def _collector_b(prompt, out):
    """测试用参数收集器 B。"""
    out.append("b")
    return True


def _prepare_a(index, task, time_params, label, auto_hint=False):
    """测试用 prepare 回调。"""
    return {}


def _prepare_b(index, task, time_params, label, auto_hint=False):
    """测试用 prepare 回调。"""
    return {"b": True}


def _execute_a(task, prepared, label):
    """测试用 execute 回调。"""
    return True, 1, ""


def _execute_b(task, prepared, label):
    """测试用 execute 回调。"""
    return True, 2, ""


class MenuRegistryContractTest(unittest.TestCase):
    """menus.menu_registry：未知抛错、重名拒绝、replace 覆盖。"""

    def test_builtins(self):
        self.assertEqual(available_task_runners(), ["cmd", "python"])
        self.assertEqual(available_param_types(), ["choice", "int", "line", "str"])
        self.assertIsNotNone(get_task_runner("python"))
        self.assertIsNotNone(get_param_collector("str"))

    def test_unknown_name_raises_with_available_names(self):
        with self.assertRaises(ValueError) as ctx:
            get_task_runner("pyhton")
        message = str(ctx.exception)
        self.assertIn("pyhton", message)
        self.assertIn("python", message)

        with self.assertRaises(ValueError) as ctx:
            get_param_collector("path")
        self.assertIn("path", str(ctx.exception))

    def test_task_runner_duplicate_rejected_and_replace_overrides(self):
        register_task_runner("zz-menu-runner", _runner_a, replace=True)
        with self.assertRaises(ValueError):
            register_task_runner("zz-menu-runner", _runner_b)
        self.assertIs(get_task_runner("zz-menu-runner"), _runner_a)

        register_task_runner("zz-menu-runner", _runner_b, replace=True)
        self.assertIs(get_task_runner("zz-menu-runner"), _runner_b)

    def test_param_collector_duplicate_rejected_and_replace_overrides(self):
        register_param_type("zz-menu-param", _collector_a, replace=True)
        with self.assertRaises(ValueError):
            register_param_type("zz-menu-param", _collector_b)
        self.assertIs(get_param_collector("zz-menu-param"), _collector_a)

        register_param_type("zz-menu-param", _collector_b, replace=True)
        self.assertIs(get_param_collector("zz-menu-param"), _collector_b)

    def test_bad_arguments_rejected_at_registration(self):
        with self.assertRaises(TypeError):
            register_task_runner("zz-menu-bad", "not callable")
        with self.assertRaises(TypeError):
            register_param_type("zz-menu-bad", "not callable")
        for name in ("", "   ", "has space"):
            with self.assertRaises(ValueError):
                register_task_runner(name, _runner_a)
            with self.assertRaises(ValueError):
                register_param_type(name, _collector_a)

    def test_name_is_stripped(self):
        register_task_runner("  zz-menu-trim  ", _runner_a, replace=True)
        self.assertIs(get_task_runner("zz-menu-trim"), _runner_a)
        self.assertIn("zz-menu-trim", available_task_runners())


class TaskTypeRegistryContractTest(unittest.TestCase):
    """task_types：未知回退默认并告警一次、重名拒绝、replace 覆盖。"""

    def test_builtins(self):
        self.assertEqual(task_type_names(), ["clickhouse", "dump", "select"])
        self.assertEqual(DEFAULT_TASK_TYPE, "select")
        self.assertEqual(get_task_type("dump").name, "dump")
        self.assertTrue(get_task_type("dump").requires_sql is False)
        self.assertTrue(get_task_type("select").requires_sql)
        self.assertTrue(any(item.startswith("select: ") for item in available_task_types()))

    def test_unknown_falls_back_to_default_and_warns_once(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            first = get_task_type("zz-no-such-type")
            second = get_task_type("zz-no-such-type")
        self.assertEqual(first.name, DEFAULT_TASK_TYPE)
        self.assertIs(first, second)
        self.assertEqual(buffer.getvalue().count("zz-no-such-type"), 1)

    def test_empty_or_non_string_type_silently_uses_default(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            self.assertEqual(get_task_type(None).name, DEFAULT_TASK_TYPE)
            self.assertEqual(get_task_type("").name, DEFAULT_TASK_TYPE)
            self.assertEqual(get_task_type("   ").name, DEFAULT_TASK_TYPE)
        self.assertEqual(buffer.getvalue(), "")

    def test_duplicate_rejected_and_replace_overrides(self):
        register_task_type("zz-task-type", _prepare_a, _execute_a, replace=True)
        with self.assertRaises(ValueError):
            register_task_type("zz-task-type", _prepare_b, _execute_b)
        old = get_task_type("zz-task-type")
        self.assertIs(old.prepare, _prepare_a)

        register_task_type(
            "zz-task-type",
            _prepare_b,
            _execute_b,
            requires_sql=False,
            description="替换后",
            replace=True,
        )
        new = get_task_type("zz-task-type")
        self.assertIs(new.prepare, _prepare_b)
        self.assertIs(new.execute, _execute_b)
        self.assertFalse(new.requires_sql)
        self.assertEqual(new.description, "替换后")

    def test_bad_arguments_rejected_at_registration(self):
        with self.assertRaises(TypeError):
            register_task_type("zz-task-bad", "not callable", _execute_a)
        with self.assertRaises(TypeError):
            register_task_type("zz-task-bad2", _prepare_a, "not callable")
        for name in ("", "   ", "has space"):
            with self.assertRaises(ValueError):
                register_task_type(name, _prepare_a, _execute_a)


if __name__ == "__main__":
    unittest.main(verbosity=2)
