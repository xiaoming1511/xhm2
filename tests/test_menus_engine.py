#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""menus/menu_tools 通用菜单引擎：构建、参数收集、任务执行与交互循环。

交互输入全部由 `safe_input` / `ask_str` 的 mock 驱动，不依赖真实 TTY。
"""

import contextlib
import io
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from menus import menu_registry, menu_tools
from menus.menu_tools import MenuItem, Prompt, Task


def _capture(callable_obj, *args, **kwargs):
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        result = callable_obj(*args, **kwargs)
    return result, buffer.getvalue()


class ParseDefinitionTest(unittest.TestCase):
    def test_parse_prompt_defaults(self):
        prompt = menu_tools.parse_prompt({})
        self.assertEqual(prompt.ptype, "str")
        self.assertEqual(prompt.label, "请输入参数")
        self.assertEqual(prompt.choices, [])

    def test_parse_prompt_fields(self):
        prompt = menu_tools.parse_prompt(
            {"type": "choice", "label": "选", "required": True, "choices": ["a", "b"]}
        )
        self.assertEqual(prompt.ptype, "choice")
        self.assertTrue(prompt.required)
        self.assertEqual(prompt.choices, ["a", "b"])

    def test_parse_task_fields(self):
        task = menu_tools.parse_task(
            {
                "type": "cmd",
                "cmd": ["ls"],
                "fixed_args": ["-l"],
                "prompts": [{"type": "str", "label": "x"}],
                "confirm": "ok?",
                "check": False,
                "cwd": "/tmp",
            }
        )
        self.assertEqual(task.ttype, "cmd")
        self.assertEqual(task.cmd, ["ls"])
        self.assertEqual(task.fixed_args, ["-l"])
        self.assertEqual(len(task.prompts), 1)
        self.assertEqual(task.confirm, "ok?")
        self.assertFalse(task.check)
        self.assertEqual(task.cwd, "/tmp")

    def test_build_menu_keeps_handler_args_provider_and_submenu(self):
        def handler():
            return None

        def provider():
            return ()

        items = menu_tools.build_menu(
            [
                {
                    "key": "1",
                    "title": "父",
                    "handler": handler,
                    "args_provider": provider,
                    "submenu": [
                        {"key": "2", "title": "子", "task": {"type": "cmd", "cmd": ["ls"]}}
                    ],
                }
            ]
        )
        self.assertIs(items[0].handler, handler)
        self.assertIs(items[0].args_provider, provider)
        self.assertEqual(items[0].submenu[0].key, "2")
        self.assertEqual(items[0].submenu[0].task.ttype, "cmd")


class CommandBuildTest(unittest.TestCase):
    def test_cmd_to_str_quotes(self):
        self.assertEqual(menu_tools.cmd_to_str(["a b", "c"]), "'a b' c")

    def test_run_command_forwards_and_returns_code(self):
        with mock.patch.object(menu_tools.utils, "run_foreground_command", return_value=7) as run:
            code, out = _capture(menu_tools.run_command, ["ls"], check=False, cwd="/tmp")
        self.assertEqual(code, 7)
        run.assert_called_once_with(["ls"], cwd="/tmp", check=False)
        self.assertIn("$ ls", out)

    def test_python_builder_resolves_script(self):
        task = Task(ttype="python", script=__file__, fixed_args=["1"])
        cmd = menu_tools._build_cmd_python(task, ["2"])
        self.assertEqual(cmd[0], sys.executable)
        self.assertEqual(cmd[1], os.path.abspath(__file__))
        self.assertEqual(cmd[2:], ["1", "2"])

    def test_python_builder_requires_script(self):
        with self.assertRaises(ValueError):
            menu_tools._build_cmd_python(Task(ttype="python"), [])

    def test_command_builder_appends_args(self):
        task = Task(ttype="cmd", cmd=["ls"], fixed_args=["-l"])
        self.assertEqual(menu_tools._build_cmd_command(task, ["/tmp"]), ["ls", "-l", "/tmp"])

    def test_command_builder_requires_cmd(self):
        with self.assertRaises(ValueError):
            menu_tools._build_cmd_command(Task(ttype="cmd"), [])

    def test_build_cmd_dispatch_and_unknown(self):
        self.assertEqual(
            menu_tools.build_cmd(Task(ttype="cmd", cmd=["echo"]), ["x"]), ["echo", "x"]
        )
        with self.assertRaises(ValueError):
            menu_tools.build_cmd(Task(ttype="unknown"), [])


class ParamCollectTest(unittest.TestCase):
    def test_int_value_and_cancel(self):
        out = []
        with mock.patch.object(menu_tools, "ask_int", return_value=3):
            self.assertTrue(menu_tools._collect_int(Prompt(ptype="int"), out))
        self.assertEqual(out, ["3"])

        out = []
        with mock.patch.object(menu_tools, "ask_int", return_value=None):
            self.assertFalse(menu_tools._collect_int(Prompt(ptype="int", required=True), out))
        self.assertEqual(out, [])

    def test_int_invalid_default_falls_back_to_none(self):
        out = []
        with mock.patch.object(menu_tools, "ask_int", return_value=1) as ask:
            menu_tools._collect_int(Prompt(ptype="int", default="abc"), out)
        self.assertIsNone(ask.call_args.args[1])

    def test_choice_rejects_out_of_list(self):
        out = []
        with (
            mock.patch.object(menu_tools, "ask_str", return_value="bad"),
            mock.patch.object(menu_tools, "safe_print") as printer,
        ):
            self.assertFalse(menu_tools._collect_choice(Prompt(ptype="choice", choices=["a"]), out))
        self.assertIn("输入必须是", printer.call_args.args[0])

    def test_choice_accepts_listed_value(self):
        out = []
        with mock.patch.object(menu_tools, "ask_str", return_value="a"):
            self.assertTrue(menu_tools._collect_choice(Prompt(ptype="choice", choices=["a"]), out))
        self.assertEqual(out, ["a"])

    def test_str_skips_optional_empty(self):
        out = []
        with mock.patch.object(menu_tools, "ask_str", return_value=""):
            menu_tools._collect_str(Prompt(ptype="str"), out)
        self.assertEqual(out, [])

    def test_str_keeps_required_empty(self):
        out = []
        with mock.patch.object(menu_tools, "ask_str", return_value=""):
            menu_tools._collect_str(Prompt(ptype="str", required=True), out)
        self.assertEqual(out, [""])

    def test_line_splits_shell_words(self):
        out = []
        with mock.patch.object(menu_tools, "ask_str", return_value="a b 'c d'"):
            self.assertTrue(menu_tools._collect_line(Prompt(ptype="line"), out))
        self.assertEqual(out, ["a", "b", "c d"])

    def test_line_empty_adds_nothing(self):
        out = []
        with mock.patch.object(menu_tools, "ask_str", return_value="   "):
            menu_tools._collect_line(Prompt(ptype="line"), out)
        self.assertEqual(out, [])

    def test_collect_task_args_chains_collectors(self):
        prompts = [Prompt(ptype="str", label="a"), Prompt(ptype="int", label="b")]
        with (
            mock.patch.object(menu_tools, "ask_str", return_value="x"),
            mock.patch.object(menu_tools, "ask_int", return_value=2),
        ):
            self.assertEqual(menu_tools.collect_task_args(prompts), ["x", "2"])

    def test_collect_task_args_unknown_type_raises(self):
        with self.assertRaises(ValueError):
            menu_tools.collect_task_args([Prompt(ptype="nope")])


class ExecuteTaskTest(unittest.TestCase):
    def test_cancel_when_args_none(self):
        with (
            mock.patch.object(menu_tools, "collect_task_args", return_value=None),
            mock.patch.object(menu_tools, "run_command") as run,
        ):
            menu_tools.execute_task(Task())
        run.assert_not_called()

    def test_confirm_cancel(self):
        with (
            mock.patch.object(menu_tools, "collect_task_args", return_value=[]),
            mock.patch.object(menu_tools, "confirm_yes", return_value=False),
            mock.patch.object(menu_tools, "run_command") as run,
        ):
            _, out = _capture(menu_tools.execute_task, Task(confirm="sure?"))
        run.assert_not_called()
        self.assertIn("已取消", out)

    def test_confirm_and_run(self):
        task = Task(ttype="cmd", cmd=["echo"], confirm="sure?")
        with (
            mock.patch.object(menu_tools, "collect_task_args", return_value=["hi"]),
            mock.patch.object(menu_tools, "confirm_yes", return_value=True),
            mock.patch.object(menu_tools, "run_command") as run,
        ):
            menu_tools.execute_task(task)
        run.assert_called_once_with(["echo", "hi"], check=True, cwd=None)

    def test_no_confirm_runs_directly(self):
        with (
            mock.patch.object(menu_tools, "collect_task_args", return_value=[]),
            mock.patch.object(menu_tools, "run_command") as run,
        ):
            menu_tools.execute_task(Task(ttype="cmd", cmd=["echo"]))
        run.assert_called_once()


class RunHandlerItemTest(unittest.TestCase):
    def test_no_handler_is_noop(self):
        menu_tools.run_handler_item(MenuItem("1", "t"))

    def test_provider_none_skips_handler(self):
        handler = mock.Mock()
        menu_tools.run_handler_item(MenuItem("1", "t", handler=handler, args_provider=lambda: None))
        handler.assert_not_called()

    def test_provider_args_forwarded(self):
        handler = mock.Mock()
        menu_tools.run_handler_item(
            MenuItem("1", "t", handler=handler, args_provider=lambda: ("a", 1))
        )
        handler.assert_called_once_with("a", 1)

    def test_handler_without_provider(self):
        handler = mock.Mock()
        menu_tools.run_handler_item(MenuItem("1", "t", handler=handler))
        handler.assert_called_once_with()


class RenderTest(unittest.TestCase):
    def test_compute_widths_normal_and_narrow(self):
        items = [MenuItem("1", "title", hint="hint")]
        self.assertEqual(menu_tools.compute_widths(items, "back", 40), (34, 4))
        self.assertEqual(menu_tools.compute_widths(items, "a-very-long-hint", 10), (12, 0))

    def test_print_header_and_row(self):
        _, out = _capture(menu_tools.print_header, "标题", 20)
        self.assertIn("标题", out)
        self.assertIn("=", out)
        _, out = _capture(menu_tools.print_row, " left ", "right", 10, 8)
        self.assertIn("left", out)
        self.assertIn("right", out)

    def test_print_menu_lists_items_and_back(self):
        items = [MenuItem("1", "第一项", hint="输入 1")]
        with mock.patch.object(
            menu_tools, "get_terminal_size", return_value=SimpleNamespace(columns=100)
        ):
            _, out = _capture(menu_tools.print_menu, "主菜单", items, True)
        self.assertIn("主菜单", out)
        self.assertIn("第一项", out)
        self.assertIn("退出", out)

    def test_list_menu_json_includes_task_and_handler(self):
        items = menu_tools.build_menu(
            [
                {"key": "1", "title": "T", "handler": lambda: None, "args_provider": lambda: ()},
                {
                    "key": "2",
                    "title": "S",
                    "submenu": [{"key": "3", "title": "C", "task": {"type": "cmd", "cmd": ["ls"]}}],
                },
            ]
        )
        data = menu_tools.list_menu_json(items)
        self.assertTrue(data[0]["handler"])
        self.assertTrue(data[0]["args_provider"])
        self.assertIn("submenu", data[1])
        self.assertEqual(data[1]["submenu"][0]["task"]["cmd"], ["ls"])


class SelectionTest(unittest.TestCase):
    def test_pick_item_case_insensitive(self):
        items = [MenuItem("a", "A"), MenuItem("B", "B")]
        self.assertIs(menu_tools._pick_item("a", items), items[0])
        self.assertIs(menu_tools._pick_item("b", items), items[1])
        self.assertIsNone(menu_tools._pick_item("z", items))

    def test_exec_picked_enters_submenu(self):
        parent = MenuItem("1", "父", submenu=[MenuItem("2", "子")])
        stack = [("root", [parent])]
        self.assertFalse(menu_tools._exec_picked(parent, stack))
        self.assertEqual(len(stack), 2)
        self.assertIn("子菜单", stack[-1][0])

    def test_exec_picked_without_task_reports(self):
        item = MenuItem("1", "空")
        stack = [("root", [item])]
        with mock.patch.object(menu_tools, "safe_input") as read:
            _, out = _capture(menu_tools._exec_picked, item, stack)
        self.assertIn("未配置 task 或 handler", out)
        read.assert_called_once()

    def test_exec_picked_runs_task(self):
        item = MenuItem("1", "任务", task=Task(ttype="cmd", cmd=["ls"]))
        with (
            mock.patch.object(menu_tools, "clear_screen"),
            mock.patch.object(menu_tools, "execute_task") as execute,
            mock.patch.object(menu_tools, "safe_input"),
        ):
            menu_tools._exec_picked(item, [("root", [item])])
        execute.assert_called_once_with(item.task)

    def test_exec_picked_runs_handler_and_catches_error(self):
        handler = mock.Mock(side_effect=RuntimeError("boom"))
        item = MenuItem("1", "回调", handler=handler)
        with (
            mock.patch.object(menu_tools, "clear_screen"),
            mock.patch.object(menu_tools, "safe_input"),
        ):
            _, out = _capture(menu_tools._exec_picked, item, [("root", [item])])
        handler.assert_called_once()
        self.assertIn("执行异常", out)

    def test_handle_choice_quit_root(self):
        stack = [("root", [])]
        _, out = _capture(menu_tools._handle_choice, "Q", stack)
        self.assertTrue(menu_tools._handle_choice("Q", stack))
        self.assertIn("已退出", out)

    def test_handle_choice_back_nested(self):
        stack = [("root", []), ("sub", [])]
        self.assertFalse(menu_tools._handle_choice("Q", stack))
        self.assertEqual(len(stack), 1)

    def test_handle_choice_invalid(self):
        with mock.patch.object(menu_tools, "safe_input") as read:
            _, out = _capture(menu_tools._handle_choice, "9", [("root", [])])
        self.assertIn("无效选项", out)
        read.assert_called_once()

    def test_handle_choice_delegates(self):
        item = MenuItem("1", "T")
        with (
            mock.patch.object(menu_tools, "_pick_item", return_value=item),
            mock.patch.object(menu_tools, "_exec_picked", return_value=True) as execute,
        ):
            self.assertTrue(menu_tools._handle_choice("1", [("root", [item])]))
        execute.assert_called_once()


class MainLoopTest(unittest.TestCase):
    def test_empty_input_continues_then_quit(self):
        with (
            mock.patch.object(menu_tools, "clear_screen"),
            mock.patch.object(menu_tools, "print_menu"),
            mock.patch.object(menu_tools, "safe_input", side_effect=["", "q"]) as read,
        ):
            menu_tools.main_loop([MenuItem("1", "T")], title="主菜单")
        self.assertEqual(read.call_count, 2)

    def test_submenu_navigation_and_back(self):
        menu = [MenuItem("1", "子菜单", submenu=[MenuItem("2", "子项")])]
        with (
            mock.patch.object(menu_tools, "clear_screen"),
            mock.patch.object(menu_tools, "print_menu") as printer,
            mock.patch.object(menu_tools, "safe_input", side_effect=["1", "Q", "Q"]),
        ):
            menu_tools.main_loop(menu, title="主菜单")
        self.assertEqual(printer.call_count, 3)


class RegistryTest(unittest.TestCase):
    def setUp(self):
        # 登记会写模块级注册表；用例结束恢复快照，避免污染其它测试。
        runners = mock.patch.dict(menu_registry._TASK_RUNNERS)
        collectors = mock.patch.dict(menu_registry._PARAM_COLLECTORS)
        runners.start()
        collectors.start()
        self.addCleanup(runners.stop)
        self.addCleanup(collectors.stop)

    def test_builtin_entries_available(self):
        self.assertIn("python", menu_registry.available_task_runners())
        self.assertIn("cmd", menu_registry.available_task_runners())
        for name in ("str", "int", "choice", "line"):
            self.assertIn(name, menu_registry.available_param_types())

    def test_register_and_replace(self):
        def builder(task, args):
            return ["x"]

        def collector(prompt, out):
            return True

        menu_registry.register_task_runner("test-runner", builder, replace=True)
        menu_registry.register_param_type("test-param", collector, replace=True)
        self.assertIs(menu_registry.get_task_runner("test-runner"), builder)
        self.assertIs(menu_registry.get_param_collector("test-param"), collector)

    def test_duplicate_registration_rejected(self):
        menu_registry.register_task_runner("dup-runner", lambda t, a: [], replace=True)
        with self.assertRaises(ValueError):
            menu_registry.register_task_runner("dup-runner", lambda t, a: [])
        menu_registry.register_param_type("dup-param", lambda p, o: True, replace=True)
        with self.assertRaises(ValueError):
            menu_registry.register_param_type("dup-param", lambda p, o: True)

    def test_invalid_names_and_callables_rejected(self):
        for bad in ("", "  ", "a b"):
            with self.assertRaises(ValueError):
                menu_registry.register_task_runner(bad, lambda t, a: [], replace=True)
        with self.assertRaises(TypeError):
            menu_registry.register_task_runner("not-callable", None, replace=True)
        with self.assertRaises(TypeError):
            menu_registry.register_param_type("not-callable", None, replace=True)

    def test_unknown_name_lists_available(self):
        with self.assertRaises(ValueError) as ctx:
            menu_registry.get_task_runner("missing")
        self.assertIn("可用", str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            menu_registry.get_param_collector("missing")
        self.assertIn("可用", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
