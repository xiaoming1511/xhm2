#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""覆盖率尾部补齐：剩余未覆盖行的针对性用例。

本文件只补测既有用例没有触达的行，按区域分组：

- 各 CLI 模块的 ``if __name__ == "__main__": main()`` 守卫：用
  ``runpy.run_module(..., run_name="__main__")`` 真实执行模块体，同时把
  ``common.utils.safe_main`` 替换成只记录调用的装饰器，确保脚本入口确实
  调用了 ``main`` 而不会进入监控循环 / SSH / 交互菜单；
- ``menu_tools`` 的 ``__main__`` 演示块：分别走 ``--list``、``--list --json``
  与默认交互分支（交互输入用 ``Q`` 直接退出）；
- ``gonghao`` 的 ``--history``/``-h`` 参数处理与 ``run_historical`` 调用
  （inventory 用空清单，函数在 STEP 1 即安全返回）；
- 其余单行分支：路径白名单跳过非法条目、可调用默认值、抽象渠道方法、
  主机解析兜底、进程探测行解析、备份列表空行、JAR 提取空字典、
  ```dispatch`` 自动探测活跃集群、模板占位符展示、dry-run 告警等。

- ``modules/report/dpzs_data/dpzs_collect.py:356`` 的空分隔符防御分支：常规配置源
  （configparser）与命令行覆盖都只产生字符串，``_get`` 会把 ``None``/空串回退为
  逗号，因此正常输入不可达；``tests/test_dpzs_collect_paths.py`` 用 ``str()`` 为
  空的自定义对象直接调用 ``_merged_job_settings`` 覆盖该防御分支。

所有用例不联网、不 sleep、不写仓库内文件；临时文件只落在
``tempfile`` 管理的目录。
"""

from __future__ import annotations

import builtins
import functools
import io
import os
import runpy
import sys
import tempfile
import types
import unittest
import warnings
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common import (
    ansible_ops,
    code_quality,
    host_target,
    inventory_monitoring,
    path_validator,
    push,
    settings,
)
from menus import menu_registry, menu_tools
from menus.ch_query import ch_commands, ch_query


def _run_main_guard(module_name: str) -> list[str]:
    """以脚本模式执行模块，返回被守卫调用的 ``main`` 名字列表。

    ``safe_main`` 被替换成「只记录调用」的装饰器：入口守卫是
    ``if __name__ == "__main__": main()`` 的模块据此可验证调用链，又不会
    真的进入监控/SSH/交互逻辑。
    """
    called: list[str] = []

    def fake_safe_main(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            called.append(func.__name__)

        return wrapper

    argv = [module_name.rsplit(".", 1)[-1]]
    with (
        mock.patch("common.utils.safe_main", fake_safe_main),
        mock.patch.object(sys, "argv", argv),
        redirect_stdout(io.StringIO()),
        redirect_stderr(io.StringIO()),
        warnings.catch_warnings(),
    ):
        # runpy 对已导入的模块会发 RuntimeWarning，测试进程里这是正常的。
        warnings.simplefilter("ignore", RuntimeWarning)
        runpy.run_module(module_name, run_name="__main__")
    return called


class ModuleMainGuardTest(unittest.TestCase):
    """各 CLI 模块的脚本入口必须调用 main()。"""

    MODULES = (
        "menus.hshsz.hshsz",
        "menus.hshyj.hshyj",
        "menus.ch_query.ch_query",
        "modules.alert.sendsms.alert",
        "modules.tools.manage_service",
        "modules.tools.del_redis",
        "modules.sql.yuan.queryAndUpdate_sql",
        "modules.sql.execute_sql.execute_sql",
        "modules.report.dpzs_data.dpzs",
        "modules.monitor.process_monitor.monitor",
        "modules.monitor.file_check_monitor.check_files",
        "modules.monitor.check_nginx.check_nginx",
        "modules.monitor.check_nacos.check_nacos",
        "modules.deploy.deploy_sync.deploy_sync",
        "modules.deploy.beifen.beifen",
        "modules.deploy.run_ansible.run_ansible",
        "modules.monitor.dispatch_monitor.dispatch_monitor",
        "modules.monitor.gonghao.gonghao",
    )

    def test_module_guards_invoke_main(self):
        """每个模块以 __main__ 运行时都调用一次 main。"""
        for module_name in self.MODULES:
            with self.subTest(module=module_name):
                self.assertEqual(_run_main_guard(module_name), ["main"])


class MenuToolsMainBlockTest(unittest.TestCase):
    """menu_tools 的 __main__ 演示块：列表输出与交互循环两条分支。"""

    def _run(self, argv: list[str], extra_patches=()):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", argv), redirect_stdout(out):
            for patcher in extra_patches:
                patcher.start()
            try:
                runpy.run_module("menus.menu_tools", run_name="__main__")
            finally:
                for patcher in reversed(extra_patches):
                    patcher.stop()
        return out.getvalue()

    def test_list_prints_menu_structure(self):
        """--list 走格式化输出分支。"""
        self.assertIn("菜单结构", self._run(["menu_tools", "--list"]))

    def test_list_json_emits_json(self):
        """--list --json 输出机器可读结构。"""
        text = self._run(["menu_tools", "--list", "--json"])
        self.assertIn('"items"', text)

    def test_default_enters_loop_and_quits(self):
        """无参数时进入 main_loop，输入 Q 立即退出。"""
        patches = [
            mock.patch("common.terminal_ui.safe_input", return_value="Q"),
            mock.patch("common.terminal_ui.clear_screen"),
        ]
        self.assertIn("已退出", self._run(["menu_tools"], patches))


class GonghaoMainBlockTest(unittest.TestCase):
    """gonghao 的 __main__ 参数处理分支。"""

    def test_help_prints_usage(self):
        """-h/--help 打印两条用法示例。"""
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["gonghao", "-h"]), redirect_stdout(out):
            runpy.run_module("modules.monitor.gonghao.gonghao", run_name="__main__")
        self.assertIn("--history", out.getvalue())

    def test_history_without_dates_exits_two(self):
        """--history 缺少起止日期时以 2 退出。"""
        with (
            mock.patch.object(sys, "argv", ["gonghao", "--history"]),
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as ctx:
                runpy.run_module("modules.monitor.gonghao.gonghao", run_name="__main__")
        self.assertEqual(ctx.exception.code, 2)

    def test_history_with_dates_invokes_run_historical(self):
        """--history 带日期时进入 run_historical；空清单使其在 STEP 1 返回。"""
        out = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["gonghao", "--history", "20260101", "20260102"]),
            mock.patch("common.inventory_utils.get_raw_inventory", return_value={}),
            mock.patch("common.inventory_utils.expand_target_hosts", return_value=[]),
            redirect_stdout(out),
        ):
            runpy.run_module("modules.monitor.gonghao.gonghao", run_name="__main__")
        self.assertIn("历史高频分析", out.getvalue())


class ChQueryBranchTest(unittest.TestCase):
    """ch_query 的告警输出、取消分支与占位符展示。"""

    def test_dry_run_prints_warnings(self):
        """非 JSON dry-run 逐条输出参数告警。"""
        request = ch_commands.QueryRequest(
            vid="nycx_range",
            command="nycx",
            title="t",
            params={"interface": "/x", "start_time": "a", "end_time": "b"},
            warnings=["参数告警-A"],
        )
        out = io.StringIO()
        with redirect_stdout(out):
            ch_query._print_dry_run(request, "SELECT 1", json_mode=False)
        self.assertIn("参数告警-A", out.getvalue())

    def test_error_range_cancel_returns_without_execute(self):
        """时间范围收集取消时不执行命令。"""
        with (
            mock.patch.object(ch_query, "_ask_range", return_value=None),
            mock.patch.object(ch_query, "execute_argv") as execute,
        ):
            ch_query._menu_error_range()
        execute.assert_not_called()

    def test_templates_show_placeholders(self):
        """模板状态带占位符时展示占位符清单。"""
        status = SimpleNamespace(ready=True, path="/tmp/x.sql", reason="", placeholders=["limit"])
        out = io.StringIO()
        with (
            mock.patch.object(ch_query.ch_templates, "template_status", return_value=status),
            redirect_stdout(out),
        ):
            ch_query._menu_templates()
        self.assertIn("占位符", out.getvalue())
        self.assertIn("{{limit}}", out.getvalue())


class MenuRegistryWrapperTest(unittest.TestCase):
    """menu_registry 的内置执行器/参数收集器包装函数。"""

    def test_runner_python_delegates_to_toolkit(self):
        """python 执行器把 task 与动态参数原样交给 menu_tools。"""
        task = object()
        with mock.patch.object(
            menu_tools, "_build_cmd_python", return_value=["python", "x.py"]
        ) as builder:
            self.assertEqual(menu_registry._runner_python(task, ["a"]), ["python", "x.py"])
        builder.assert_called_once_with(task, ["a"])

    def test_collect_line_delegates_to_toolkit(self):
        """line 参数收集器把 prompt 与输出缓冲交给 menu_tools。"""
        prompt = object()
        out: list[str] = []
        with mock.patch.object(menu_tools, "_collect_line", return_value=True) as collector:
            self.assertTrue(menu_registry._collect_line(prompt, out))
        collector.assert_called_once_with(prompt, out)


class HshyjWrapperTest(unittest.TestCase):
    """hshyj 的输入/确认包装函数。"""

    def test_ask_str_forwards_to_terminal_ui(self):
        """_ask_str 透传 label/default/example/required。"""
        from menus.hshyj import hshyj

        with mock.patch.object(hshyj.tui, "ask_str", return_value="v") as ask:
            self.assertEqual(hshyj._ask_str("标签", "默认", example="e", required=True), "v")
        ask.assert_called_once_with("标签", "默认", example="e", required=True)

    def test_confirm_forwards_to_terminal_ui(self):
        """_confirm 透传提示语。"""
        from menus.hshyj import hshyj

        with mock.patch.object(hshyj.tui, "confirm_yes", return_value=True) as confirm:
            self.assertTrue(hshyj._confirm("确认？"))
        confirm.assert_called_once_with("确认？")


class SimpleBranchTest(unittest.TestCase):
    """其余模块的单行分支。"""

    def test_validate_path_whitelist_skips_blank_entries(self):
        """白名单中的非字符串/空白条目被跳过，合法目录仍生效。"""
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "sub", "file.txt")
            self.assertTrue(path_validator.validate_path_whitelist(target, [None, "", "   ", tmp]))

    def test_read_config_returns_configured_value(self):
        """可调用默认值只在配置缺失时派生，配置存在时原样返回。"""
        with mock.patch.object(settings, "_fc_get", return_value="configured"):
            self.assertEqual(settings._read_config("s", "k", lambda: "derived"), "configured")

    def test_push_channel_abstract_methods_raise(self):
        """抽象渠道的 name/push 未实现时抛 NotImplementedError。"""

        class _Bare(push.PushChannel):
            @property
            def name(self):
                return super().name

            def push(self, local_path, file_mode=None):
                return super().push(local_path, file_mode)

        channel = _Bare()
        with self.assertRaises(NotImplementedError):
            _ = channel.name
        with self.assertRaises(NotImplementedError):
            channel.push("x")

    def test_resolve_host_target_accepts_ip_listed_as_host(self):
        """清单用 IP 命名主机时，反查不到别名也允许直接返回该 IP。"""
        inventory = {"hosts": ["10.0.0.9"]}
        with (
            mock.patch.object(host_target, "get_raw_inventory", return_value=inventory),
            mock.patch.object(host_target, "_single_ip", return_value="10.0.0.9"),
        ):
            self.assertEqual(host_target.resolve_host_target("mystery"), ("10.0.0.9", "10.0.0.9"))

    def test_normalize_host_token_falls_back_to_original(self):
        """单 IP 输入反查不到别名时返回原始文本（宽松模式不报错）。"""
        with (
            mock.patch.object(host_target, "get_raw_inventory", return_value={}),
            mock.patch.object(host_target, "parse_ips", return_value=["10.0.0.9"]),
        ):
            self.assertEqual(host_target.normalize_host_token("junk"), "junk")

    def test_add_probe_names_skips_empty_name(self):
        """空进程名不进入探测清单。"""
        probes: dict[str, list[str]] = {}
        inventory_monitoring._add_probe_names(probes, "exact", ["", "java"])
        self.assertEqual(probes, {"exact": ["java"]})

    def test_parse_proc_line_ignores_short_line(self):
        """缺少制表符的探测行被忽略。"""
        result = {"processes": {}}
        inventory_monitoring._parse_proc_line("no-tab", result)
        self.assertEqual(result["processes"], {})

    def test_parse_probe_output_skips_blank_line(self):
        """空行不参与进程/端口解析。"""
        parsed = inventory_monitoring._parse_probe_output("\n", set())
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["processes"], {})

    def test_validate_config_strict_rejects_empty_clusters(self):
        """strict 模式下空 jar_clusters 视为未配置。"""
        self.assertFalse(inventory_monitoring.validate_config({"jar_clusters": {}}, strict=True))

    def test_build_playbook_cmd_missing_inventory_fails_closed(self):
        """清单缺失且未显式放行时拒绝执行并给出原因。"""
        with (
            mock.patch.object(ansible_ops, "get_ansible_bin", return_value="ansible-playbook"),
            mock.patch.object(ansible_ops, "is_executable", return_value=True),
            mock.patch.object(ansible_ops, "get_inventory_file", return_value=""),
            mock.patch.object(ansible_ops, "_allow_missing_inventory", return_value=False),
            mock.patch.object(ansible_ops, "safe_print"),
        ):
            cmd, message = ansible_ops._build_playbook_cmd(
                "pb.yml", {}, check=False, diff=False, limit=None, quiet=False
            )
        self.assertIsNone(cmd)
        self.assertIn("未找到 Ansible 清单", message)

    def test_extract_available_jars_skips_empty_dict(self):
        """hostvars 中目标主机变量为空时不产生 JAR。"""
        from modules.deploy.run_ansible import run_ansible

        inventory = {"_meta": {"hostvars": {"h1": {}}}}
        self.assertEqual(run_ansible._extract_available_jars("h1", inventory), set())

    def test_list_backups_skips_blank_line(self):
        """ls 输出中的空行被跳过，其余备份照常解析。"""
        from modules.deploy.beifen import beifen_rollback

        output = "a.jar_20240101120000\n   \nb.jar_20240102120000"
        with mock.patch.object(beifen_rollback, "run_remote_command", return_value=(True, output)):
            backups = beifen_rollback._list_backups("10.0.0.1", "/data", "root")
        self.assertEqual([item["jar"] for item in backups], ["a.jar", "b.jar"])

    def test_dispatch_monitor_auto_detect_logs_suffixes(self):
        """未指定 --cluster 时自动探测活跃集群并记录后缀。"""
        from modules.monitor.dispatch_monitor import dispatch_monitor

        out = io.StringIO()
        with (
            mock.patch.object(dispatch_monitor, "get_active_suffixes", return_value=["a"]),
            mock.patch.object(dispatch_monitor, "build_tasks_by_suffixes", return_value=[]),
            mock.patch.object(sys, "argv", ["dispatch"]),
            redirect_stdout(out),
        ):
            with self.assertRaises(SystemExit) as ctx:
                dispatch_monitor.main()
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("检测到活跃集群后缀", out.getvalue())


class CodeQualityBranchTest(unittest.TestCase):
    """code_quality 的空白 docstring 与 tests 目录跳过分支。"""

    def test_placeholder_check_skips_whitespace_only_docstring(self):
        """多行制表符 docstring 经 cleandoc 后只剩空白，不判为占位内容。"""
        source = 'def f():\n    """\n\t\n"""\n    return 1\n'
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "mod.py"), "w", encoding="utf-8") as handle:
                handle.write(source)
            checker = code_quality.CodeQualityChecker(tmp)
            self.assertEqual(checker.check_placeholder_docstrings(tmp), [])

    def test_module_import_check_skips_tests_directory(self):
        """tests/ 下的文件不参与模块级包内导入检查。"""
        source = "from modules.foo import bar\n"
        with tempfile.TemporaryDirectory() as tmp:
            tests_dir = os.path.join(tmp, "tests")
            os.makedirs(tests_dir)
            with open(os.path.join(tests_dir, "test_sample.py"), "w", encoding="utf-8") as handle:
                handle.write(source)
            checker = code_quality.CodeQualityChecker(tmp)
            self.assertEqual(checker.check_module_imports(tmp), [])


class AlertFallbackImportTest(unittest.TestCase):
    """alert._ds 在包导入失败时回退到同目录裸模块名。"""

    def test_ds_falls_back_when_package_import_fails(self):
        """模拟脚本模式：包内导入抛 ImportError 时改用顶层 dedup_state。"""
        from modules.alert.sendsms import alert

        fake_module = types.ModuleType("dedup_state")
        real_import = builtins.__import__

        def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "modules.alert.sendsms" and "dedup_state" in (fromlist or ()):
                raise ImportError("simulated package import failure")
            return real_import(name, globals, locals, fromlist, level)

        with (
            mock.patch.object(builtins, "__import__", fake_import),
            mock.patch.dict(sys.modules, {"dedup_state": fake_module}),
        ):
            self.assertIs(alert._ds(), fake_module)


class SmallModuleEntrypointTest(unittest.TestCase):
    """不使用 safe_main 的入口：send_sms 参数校验与 impact 用法退出。"""

    def test_send_sms_without_args_exits_nonzero(self):
        """参数不足时交给 safe_main 统一报错退出。"""
        with mock.patch.object(sys, "argv", ["sendsms"]), redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                runpy.run_module("modules.alert.sendsms.send_sms", run_name="__main__")
        self.assertNotEqual(ctx.exception.code, 0)

    def test_impact_without_symbol_prints_usage_and_exits_two(self):
        """xhm impact 无符号参数时打印用法并以 2 退出。"""
        with mock.patch.object(sys, "argv", ["impact"]), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                runpy.run_module("xhm.impact", run_name="__main__")
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
