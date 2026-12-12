#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""menus 入口（hshyj / hshsz）：配置加载、菜单构建、Redis 交互与 CLI 分支。

外部命令、终端输入与格式化器全部 mock；不实际执行子进程或进入交互循环。
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import date
from unittest import mock

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from common.exceptions import FileOperationError
from menus.hshsz import hshsz
from menus.hshyj import hshyj


def _capture(callable_obj, *args, **kwargs):
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        result = callable_obj(*args, **kwargs)
    return result, buffer.getvalue()


class RedisLabelsTest(unittest.TestCase):
    def test_configured_labels_used(self):
        with mock.patch("common.framework_config.get", return_value={"9": "自定义节点"}):
            self.assertEqual(hshyj._redis_node_labels(), {"9": "自定义节点"})

    def test_defaults_when_not_configured(self):
        with mock.patch("common.framework_config.get", return_value=None):
            labels = hshyj._redis_node_labels()
        self.assertEqual(labels["3"], "所有节点")


class LoadConfigTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_hshyj_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.config = os.path.join(self.work, "menu_config.json")

    def _patch_config(self):
        patcher = mock.patch.object(hshyj, "CONFIG_FILE", self.config)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_missing_file_warns(self):
        self._patch_config()
        result, out = _capture(hshyj._load_config)
        self.assertEqual(result, [])
        self.assertIn("不存在", out)

    def test_invalid_json_warns(self):
        self._patch_config()
        with open(self.config, "w", encoding="utf-8") as handle:
            handle.write("{bad")
        result, out = _capture(hshyj._load_config)
        self.assertEqual(result, [])
        self.assertIn("读取配置文件失败", out)

    def test_non_list_root_rejected(self):
        self._patch_config()
        with open(self.config, "w", encoding="utf-8") as handle:
            json.dump({"key": "1"}, handle)
        result, out = _capture(hshyj._load_config)
        self.assertEqual(result, [])
        self.assertIn("期望数组", out)

    def test_invalid_items_skipped(self):
        self._patch_config()
        payload = [
            {"key": "1", "code": "C1", "title": "T1"},
            {"key": "2", "title": "missing code"},
            "not-a-dict",
        ]
        with open(self.config, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        result, out = _capture(hshyj._load_config)
        self.assertEqual(result, [{"key": "1", "code": "C1", "title": "T1"}])
        self.assertIn("已跳过", out)


class RunPythonFileTest(unittest.TestCase):
    def test_missing_script_raises(self):
        with self.assertRaises(FileOperationError):
            hshyj._run_python_file("/nope/missing.py")

    def test_nonzero_exit_reported(self):
        with (
            mock.patch.object(hshyj.os.path, "isfile", return_value=True),
            mock.patch.object(hshyj.utils, "run_foreground_command", return_value=3),
        ):
            _, out = _capture(hshyj._run_python_file, "/tmp/x.py", "a")
        self.assertIn("returncode=3", out)

    def test_success_is_quiet(self):
        with (
            mock.patch.object(hshyj.os.path, "isfile", return_value=True),
            mock.patch.object(hshyj.utils, "run_foreground_command", return_value=0),
        ):
            _, out = _capture(hshyj._run_python_file, "/tmp/x.py")
        self.assertNotIn("returncode", out)

    def test_runner_prefixes_args(self):
        with mock.patch.object(hshyj, "_run_python_file") as run:
            runner = hshyj._make_py_runner("/tmp/x.py", "q", "CODE")
            runner("extra", 1)
        run.assert_called_once_with("/tmp/x.py", "q", "CODE", "extra", "1")


class RedisNodeTest(unittest.TestCase):
    def test_no_labels_cancels(self):
        with mock.patch.object(hshyj, "REDIS_NODE_LABELS", {}):
            result, out = _capture(hshyj._ask_redis_node)
        self.assertIsNone(result)
        self.assertIn("未配置任何 Redis 节点", out)

    def test_invalid_choice_cancels(self):
        with (
            mock.patch.object(hshyj, "REDIS_NODE_LABELS", {"1": "n1"}),
            mock.patch.object(hshyj.tui, "ask_str", return_value="9"),
        ):
            result, out = _capture(hshyj._ask_redis_node)
        self.assertIsNone(result)
        self.assertIn("无效选择", out)

    def test_confirm_yes_returns_node(self):
        with (
            mock.patch.object(hshyj, "REDIS_NODE_LABELS", {"1": "n1", "2": "n2"}),
            mock.patch.object(hshyj.tui, "ask_str", return_value="2"),
            mock.patch.object(hshyj, "_confirm", return_value=True),
        ):
            self.assertEqual(hshyj._ask_redis_node(), ("2",))

    def test_confirm_no_cancels(self):
        with (
            mock.patch.object(hshyj, "REDIS_NODE_LABELS", {"1": "n1"}),
            mock.patch.object(hshyj.tui, "ask_str", return_value="1"),
            mock.patch.object(hshyj, "_confirm", return_value=False),
        ):
            self.assertIsNone(hshyj._ask_redis_node())

    def test_eof_cancels(self):
        with (
            mock.patch.object(hshyj, "REDIS_NODE_LABELS", {"1": "n1"}),
            mock.patch.object(hshyj.tui, "ask_str", side_effect=EOFError()),
        ):
            self.assertIsNone(hshyj._ask_redis_node())


class BuildMenusTest(unittest.TestCase):
    ITEMS = [
        {"key": "1", "code": "C1", "title": "开关一", "example": "2"},
        {"key": "2", "code": "C2", "title": "开关二"},
    ]

    def test_structure_and_handlers(self):
        with mock.patch.object(hshyj, "_load_config", return_value=self.ITEMS):
            menus = hshyj.build_menus()
        self.assertEqual([item.key for item in menus], ["1", "2", "3"])
        query, update, redis = menus
        self.assertEqual(len(query.submenu), 2)
        self.assertTrue(all(item.handler for item in query.submenu))
        self.assertTrue(all(item.args_provider for item in update.submenu))
        self.assertTrue(all(item.args_provider for item in redis.submenu))

    def test_make_menu_item(self):
        item = hshyj._make_menu_item({"key": "7", "code": "C7", "title": "T"}, "/s.py", "u")
        self.assertEqual(item.key, "7")
        self.assertIn("[C7] T", item.title)
        self.assertIsNotNone(item.handler)

    def test_update_provider_confirms_value(self):
        with (
            mock.patch.object(hshyj, "_load_config", return_value=self.ITEMS),
            mock.patch.object(hshyj, "_ask_str", return_value="new"),
            mock.patch.object(hshyj, "_confirm", return_value=True),
        ):
            provider = hshyj.build_menus()[1].submenu[0].args_provider
            self.assertEqual(provider(), ("new",))

    def test_update_provider_empty_or_cancelled(self):
        with (
            mock.patch.object(hshyj, "_load_config", return_value=self.ITEMS),
            mock.patch.object(hshyj, "_ask_str", return_value=""),
        ):
            provider = hshyj.build_menus()[1].submenu[0].args_provider
            self.assertIsNone(provider())
        with (
            mock.patch.object(hshyj, "_load_config", return_value=self.ITEMS),
            mock.patch.object(hshyj, "_ask_str", return_value="new"),
            mock.patch.object(hshyj, "_confirm", return_value=False),
        ):
            provider = hshyj.build_menus()[1].submenu[0].args_provider
            self.assertIsNone(provider())


class HshyjMainTest(unittest.TestCase):
    def test_list_uses_formatter(self):
        fmt = mock.MagicMock()
        fmt.output_result.return_value = 0
        with (
            mock.patch.object(hshyj.sys, "argv", ["hshyj.py", "--list"]),
            mock.patch("common.output.create_formatter", return_value=fmt),
            mock.patch.object(hshyj, "build_menus", return_value=[]),
            mock.patch.object(hshyj, "_load_config", return_value=[]),
            mock.patch("menus.menu_tools.list_menu_json", return_value=[]),
        ):
            hshyj.main()
        fmt.success.assert_called_once()

    def test_interactive_runs_loop(self):
        with (
            mock.patch.object(hshyj.sys, "argv", ["hshyj.py"]),
            mock.patch.object(hshyj, "build_menus", return_value=["ITEM"]),
            mock.patch("menus.menu_tools.main_loop") as loop,
        ):
            hshyj.main()
        loop.assert_called_once()
        self.assertEqual(loop.call_args.args[0], ["ITEM"])


class HshszMenuTest(unittest.TestCase):
    def test_menu_definition_shape(self):
        menus = hshsz._build_menu_def()
        self.assertEqual(menus[0]["key"], "A")
        submenu = menus[0]["submenu"]
        self.assertEqual(len(submenu), 2)
        self.assertIn(
            "V" + date.today().strftime("%Y%m%d"), submenu[0]["task"]["prompts"][0]["default"]
        )
        self.assertEqual(submenu[0]["task"]["confirm"], "确认执行备份？输入 YES 才执行")
        self.assertEqual(submenu[1]["task"]["type"], "python")


class HshszMainTest(unittest.TestCase):
    def test_list_uses_formatter(self):
        fmt = mock.MagicMock()
        fmt.output_result.return_value = 0
        with (
            mock.patch.object(sys, "argv", ["hshsz.py", "--list"]),
            mock.patch("common.output.create_formatter", return_value=fmt),
            mock.patch("menus.menu_tools.build_menu", return_value=[]),
            mock.patch("menus.menu_tools.list_menu_json", return_value=[]),
        ):
            hshsz.main()
        fmt.success.assert_called_once()

    def test_json_without_list_is_usage_error(self):
        stderr = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["hshsz.py", "--json"]),
            contextlib.redirect_stderr(stderr),
        ):
            with self.assertRaises(SystemExit) as ctx:
                hshsz.main()
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("--json 仅支持", stderr.getvalue())

    def test_interactive_runs_loop(self):
        with (
            mock.patch.object(sys, "argv", ["hshsz.py"]),
            mock.patch("menus.menu_tools.build_menu", return_value=["ITEM"]),
            mock.patch("menus.menu_tools.main_loop") as loop,
        ):
            hshsz.main()
        loop.assert_called_once()
        self.assertEqual(loop.call_args.args[0], ["ITEM"])


if __name__ == "__main__":
    unittest.main()
