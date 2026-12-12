#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""覆盖率收尾：common / xhm 侧错误与回退分支补测。

这些用例只覆盖既有测试未触达的**异常、缓存竞态、平台差异与导入回退**
路径，不重复正常业务逻辑：

- ``inventory_utils``：framework_config 导入失败时的兜底取值、缓存
  double-check 命中、group_vars 畸形条目（空 name / 重复同端口）、
  主机别名解析到 IP；
- ``utils``：日志文件轮转判定、日志句柄失效后清缓存、stdout 编码
  不支持时的兜底打印、原子写 PermissionError 重试耗尽、子进程输出
  转码、KeyboardInterrupt 时超时升级 kill；
- ``inventory_parser``：首个分组头之前的主机行、循环 children、
  格式 match 回调抛异常、畸形范围模式跳过、ini 分组头跳过；
- ``entrypoint``：仓库根不在 sys.path 时追加；
- ``impact``：包目录缺失、模块级赋值定义、源码加载失败跳过。
"""

import ast
import importlib
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common import entrypoint, inventory_parser, inventory_utils, runtime_refresh, utils
from xhm import impact


def _reload_inventory_utils():
    """Reload ``inventory_utils`` without tripping its duplicate-hook guard.

    The module registers a runtime-refresh hook at import time; a plain reload
    would raise ValueError because the hook name is already taken. Clearing the
    hook table for the duration of reload keeps the original registry intact
    (the dict is restored when the context exits).
    """
    with mock.patch.dict(runtime_refresh._HOOKS, {}, clear=True):
        return importlib.reload(inventory_utils)


class InventoryUtilsImportFallbackTest(unittest.TestCase):
    """framework_config 尚不可用时，inventory_utils 必须给出安全默认值。"""

    def test_import_error_defines_fallback_getters(self):
        """配置层导入失败（循环导入/部署缺文件）不应让清单模块整体不可用。"""
        try:
            with mock.patch.dict(sys.modules, {"common.framework_config": None}):
                reloaded = _reload_inventory_utils()
                self.assertEqual(reloaded._fc_get("a", "b", "fallback"), "fallback")
                self.assertEqual(reloaded._fc_ssh(), "wasadmin")
                self.assertIn("gbk", reloaded._fc_enc())
        finally:
            _reload_inventory_utils()


class InventoryCacheDoubleCheckTest(unittest.TestCase):
    """并发首次构建时，进入锁后必须复用其他线程已发布的缓存。"""

    def test_raw_inventory_cache_hit_after_lock(self):
        """外层检查为空、拿到锁后已被填充时直接返回，不重复解析清单。"""
        sentinel = {"hosts": ["cached"]}

        class _FillLock:
            def __enter__(self):
                inventory_utils._raw_inventory_cache = sentinel
                return self

            def __exit__(self, *_exc):
                return False

        self.addCleanup(setattr, inventory_utils, "_raw_inventory_cache", None)
        inventory_utils._raw_inventory_cache = None
        with mock.patch.object(inventory_utils, "_inventory_lock", _FillLock()):
            self.assertIs(inventory_utils.get_raw_inventory(), sentinel)

    def test_monitoring_config_cache_hit_after_lock(self):
        """monitoring config 同样在锁内 double-check，避免覆盖旧缓存。"""
        sentinel = {"jar_clusters": {}}

        class _FillLock:
            def __enter__(self):
                inventory_utils._config_cache = sentinel
                return self

            def __exit__(self, *_exc):
                return False

        self.addCleanup(setattr, inventory_utils, "_config_cache", None)
        inventory_utils._config_cache = None
        with mock.patch.object(inventory_utils, "_inventory_lock", _FillLock()):
            self.assertIs(inventory_utils.get_monitoring_config(), sentinel)

    def test_sync_utils_module_noop_when_utils_not_loaded(self):
        """common.utils 尚未导入时同步函数必须安静返回（启动早期路径）。"""
        with mock.patch.dict(sys.modules, {"common.utils": None}):
            inventory_utils._sync_utils_module()


class LoadRoleAppsBoundaryTest(unittest.TestCase):
    """group_vars 中畸形/重复应用声明的合并规则。"""

    def test_empty_name_and_duplicate_port_are_ignored(self):
        """name 为空跳过；同名同端口只保留一份，同名不同端口合并为列表。"""
        payload = {
            "apps_base": [
                {"name": "", "port": 1},
                {"name": "gateway", "port": 7010},
                {"name": "gateway", "port": 7010},
                {"name": "gateway", "port": 7011},
            ]
        }
        with mock.patch.object(inventory_utils, "_yaml_load", return_value=payload):
            result = inventory_utils._load_role_apps(["role_demo"])
        self.assertEqual(result, {"role_demo": {"gateway": [7010, 7011]}})


class ResolveIpPartAliasTest(unittest.TestCase):
    """单个主机别名解析出 IP 时必须返回真实地址而不是原别名。"""

    def test_alias_resolved_via_host_vars(self):
        """host_vars 提供 ansible_host 时返回 IP，供 SSH/监控直接使用。"""
        resolved = inventory_utils._resolve_ip_part(
            "jara1",
            {},
            {},
            {},
            {"jara1": {"ansible_host": "10.9.9.9"}},
            "10.108.232.",
        )
        self.assertEqual(resolved, ["10.9.9.9"])


class LogFileRotationTest(unittest.TestCase):
    """utils 日志文件句柄复用与失效恢复。"""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="xhm_log_")
        os.close(fd)
        self.addCleanup(os.remove, self.path)
        self.addCleanup(setattr, utils, "_log_file_ident", None)

    def test_same_inode_not_rotated(self):
        """inode 未变化时不得误判轮转（否则每行都重开日志文件）。"""
        stat = os.stat(self.path)
        utils._log_file_ident = (stat.st_dev, stat.st_ino)
        self.assertFalse(utils._log_file_rotated(self.path))

    def test_ident_mismatch_is_rotated(self):
        """inode 变化（logrotate 换文件）时必须要求重新打开。"""
        utils._log_file_ident = (-1, -1)
        self.assertTrue(utils._log_file_rotated(self.path))

    def test_append_open_failure_clears_cached_handle(self):
        """open 失败（只读/磁盘满）后清缓存，下次调用重试而不是永久静默。

        错误分支在真实（不可重入）锁下执行：修复前这里会自死锁，旧测试
        因此把锁换成了 ``RLock`` 来掩盖问题；现在生产代码持锁路径不再重复
        加锁，无需替换锁对象。
        """
        self.addCleanup(utils._close_log_file)
        with mock.patch.object(utils.os, "open", side_effect=OSError("full")):
            utils._append_log_line("hello", self.path)
        self.assertIsNone(utils._log_file_handle)
        # 缓存已清空，下一次调用重新 open 并把内容写进真实文件。
        utils._append_log_line("hello", self.path)
        with open(self.path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "hello\n")


class SafePrintFallbackTest(unittest.TestCase):
    """stdout 编码不支持消息字符时的兜底重编码。"""

    def test_unicode_encode_error_reencodes_with_replacement(self):
        """GBK/ASCII 终端打印不可表示字符不得抛 UnicodeEncodeError。"""
        error = UnicodeEncodeError("ascii", "x", 0, 1, "bad")
        stdout = SimpleNamespace(encoding="ascii")
        with (
            mock.patch.dict(os.environ, {"XHM_LOG_FILE": ""}),
            mock.patch("builtins.print", side_effect=[error, None]) as fake_print,
            mock.patch.object(utils.sys, "stdout", stdout),
        ):
            utils.safe_print("中文")
        self.assertEqual(fake_print.call_args_list[1].args[0], "??")


class AtomicWritePermissionRetryTest(unittest.TestCase):
    """os.replace 持续 PermissionError 时必须重试后抛错，且清理临时文件。"""

    def test_permission_error_retries_then_raises(self):
        """Windows 读者占用目标文件时不能静默丢数据或残留 .tmp_atomic_* 文件。"""
        directory = tempfile.mkdtemp(prefix="xhm_atomic_")
        path = os.path.join(directory, "out.txt")
        with (
            mock.patch.object(utils.os, "replace", side_effect=PermissionError("busy")),
            mock.patch.object(utils.time, "sleep"),
        ):
            with self.assertRaises(PermissionError):
                utils.atomic_write_lines(path, ["x\n"])
        self.assertEqual(
            [name for name in os.listdir(directory) if name.startswith(".tmp_atomic_")], []
        )
        self.assertFalse(os.path.exists(path))


class EmitTranscodedBufferTest(unittest.TestCase):
    """子进程输出按终端编码转码后写 buffer。"""

    def test_writes_encoded_bytes_and_flushes(self):
        """含中文字节必须以终端编码写出，避免 UTF-8 落到 GBK 终端乱码。"""
        buffer = mock.Mock()
        stdout = SimpleNamespace(encoding="utf-8", buffer=buffer)
        with mock.patch.object(utils.sys, "stdout", stdout):
            utils._emit_transcoded("中文".encode("utf-8"), "utf-8")
        buffer.write.assert_called_once_with("中文".encode("utf-8"))
        buffer.flush.assert_called_once_with()


class _InterruptProc:
    """读取 stdout 时抛 KeyboardInterrupt 的假子进程。"""

    def __init__(self):
        self.stdout = mock.Mock()
        self.stdout.readline.side_effect = KeyboardInterrupt()
        self.terminated = False
        self.killed = False
        self._wait_calls = 0

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        self._wait_calls += 1
        if self._wait_calls == 1:
            raise subprocess.TimeoutExpired("cmd", timeout)
        return 0

    def kill(self):
        self.killed = True

    def poll(self):
        return None


class StreamingInterruptTest(unittest.TestCase):
    """Ctrl-C 中断时子进程忽略 SIGTERM 必须升级 SIGKILL 并关闭管道。"""

    def test_keyboard_interrupt_escalates_to_kill(self):
        """否则中断后子进程变僵尸/继续运行，pipe fd 也会泄漏。"""
        proc = _InterruptProc()
        with (
            mock.patch.object(utils.subprocess, "Popen", return_value=proc),
            mock.patch.object(utils, "register_proc"),
            mock.patch.object(utils, "unregister_proc"),
        ):
            self.assertEqual(utils.run_command_streaming(["demo"]), 130)
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.killed)
        proc.stdout.close.assert_called_once_with()


class InventoryParserEdgeTest(unittest.TestCase):
    """ini 兼容解析与格式注册表的边界分支。"""

    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix="xhm_inv_parser_")

    def _write(self, name, content):
        path = os.path.join(self.directory, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    def test_host_before_any_group_is_skipped(self):
        """分组头之前出现的孤立主机行无法归属，必须跳过而不是崩溃。"""
        path = self._write("hosts.ini", "orphan\n[group]\nhost1\n")
        groups, _children, _addr = inventory_parser.read_inventory_sections(path)
        self.assertEqual([item["name"] for item in groups["group"]], ["host1"])

    def test_child_group_cycle_terminates(self):
        """children 形成环（a→b→a）时必须返回空列表而不是无限递归。"""
        result = inventory_parser.resolve_inventory_groups({}, {"a": ["b"], "b": ["a"]}, {})
        self.assertEqual(result, {"a": [], "b": []})

    def test_format_match_exception_falls_through_to_default(self):
        """自定义格式的 match 回调抛 TypeError 时继续尝试并回退默认格式。"""
        broken = {
            "match": mock.Mock(side_effect=TypeError("bad path")),
            "read_sections": lambda _path: ({}, {}, {}),
            "read_enabled": lambda _path: {},
        }
        with mock.patch.dict(inventory_parser._FORMATS, {"broken": broken}, clear=True):
            self.assertEqual(
                inventory_parser.detect_inventory_format("hosts.yml"),
                inventory_parser._DEFAULT_FORMAT,
            )

    def test_bad_range_pattern_skipped_in_enabled_scan(self):
        """单个超限范围写法只跳过自身，不能中断整份 enabled 扫描。"""
        path = self._write(
            "hosts.yml",
            "all:\n  children:\n    jar_a:\n      hosts:\n        bad[1:999999]:\n",
        )
        self.assertEqual(inventory_parser._enabled_flags_yaml(path), {})

    def test_ini_group_header_line_skipped(self):
        """ini 兼容扫描遇到分组头/空行/注释必须跳过，不能把它当主机名。"""
        path = self._write("hosts.ini", "host1\n\n# comment\n[group]\nhost2\n")
        self.assertEqual(inventory_parser._enabled_flags_ini(path), {"host1": True, "host2": True})

    def test_role_group_dir_listing_failure_returns_empty(self):
        """group_vars 目录不可读时返回空角色列表，监控启动不因权限失败。"""
        with mock.patch.object(inventory_utils.os, "listdir", side_effect=OSError("denied")):
            self.assertEqual(inventory_utils.discover_role_group_names(), [])


class EntrypointPathAppendTest(unittest.TestCase):
    """仓库根不在 sys.path 时，模块加载器必须追加而不是插入首位。"""

    def test_missing_root_appended_before_import(self):
        """insert(0) 会用仓库顶层名字遮蔽 stdlib；这里断言 append 语义。"""
        fake_root = os.path.join(tempfile.gettempdir(), "xhm_entrypoint_root")
        module = SimpleNamespace(main=lambda: None)
        with (
            mock.patch.object(entrypoint, "_XHM_ROOT", fake_root),
            mock.patch.object(entrypoint, "_loaded", {}),
            mock.patch.object(entrypoint.importlib, "import_module", return_value=module),
            mock.patch.object(sys, "path", [p for p in sys.path if p != fake_root]),
        ):
            self.assertIs(entrypoint._load_module("demo.module"), module)
            self.assertIn(fake_root, sys.path)


class ImpactEdgeTest(unittest.TestCase):
    """impact 静态扫描的容错分支。"""

    def test_missing_package_directories_are_skipped(self):
        """扫描根缺少 common/modules 等目录时返回空列表，不抛异常。"""
        directory = tempfile.mkdtemp(prefix="xhm_impact_")
        self.assertEqual(impact._iter_py_files(directory, False), [])

    def test_module_level_assignment_is_a_definition(self):
        """模块级常量赋值也应被识别为定义（否则重构影响面漏报）。"""
        tree = ast.parse("FOO = 1\n")
        hits = impact._match_definition("demo.py", tree, "FOO")
        self.assertEqual(hits, [(1, "FOO")])

    def test_unloadable_source_is_skipped(self):
        """源码读取/解析失败（权限、语法错误）时跳过该文件继续扫描。"""
        with (
            mock.patch.object(impact, "_repo_root", return_value="/repo"),
            mock.patch.object(impact, "_iter_py_files", return_value=["/repo/bad.py"]),
            mock.patch.object(impact, "_load_source", return_value=None),
        ):
            report = impact.find_references("demo")
        self.assertEqual(report["definitions"], [])
        self.assertEqual(report["imports"], [])


if __name__ == "__main__":
    unittest.main()
