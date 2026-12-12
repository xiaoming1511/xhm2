#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""低覆盖模块关键路径补测（common 侧）。

只补既有用例未触及的**错误/回退/平台差异**分支，不为凑行数测试无意义行：

- ``terminal_ui``：stdout 编码不支持字符时的兜底打印、wcwidth 可选依赖的
  命中/回退两条路径、短宽度下含 ANSI 的截断分支；
- ``paths``：仓库根标记一路找不到、向上走到文件系统根时的兜底；
- ``checksum``：非法 ``chunk_size`` 必须报错而不是静默算出空文件 MD5；
  旧接口 ``compute_remote_md5`` 只在 ``MD5_OK`` 时返回摘要；
- ``common.config``：``__dir__`` 暴露惰性属性（PEP 562）；
- ``config_path``：仓库根探测到顶、搜索目录去重、Windows 与 stat 失败时
  的候选可信判定；
- ``exceptions``：pickle 跨进程传递后仍保留 message/context；
- ``mysql_charset``：探测子进程 SIGTERM 超时后升级 SIGKILL 并完成收割；
- 包入口引导：``common``/``xhm`` 的 ``__init__`` 在包目录不在 sys.path 时补位。
"""

import os
import pickle
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import xhm
from common import checksum, config_path, mysql_charset, paths, terminal_ui
from common import config as common_config
from common.exceptions import XhmError


class SafePrintFallbackTest(unittest.TestCase):
    """terminal_ui._safe_print：stdout 编码无法表示字符时的兜底路径。"""

    def _unwrap(self, exc):
        return UnicodeEncodeError(exc, "x", 0, 1, "bad")

    def test_ascii_fallback_reencodes_with_replacement(self):
        """GBK/ASCII 终端打印 emoji 等字符时不得抛 UnicodeEncodeError。"""
        bad = self._unwrap("ascii")
        stdout = SimpleNamespace(encoding="ascii")
        with (
            mock.patch("builtins.print", side_effect=[bad, None]) as fake_print,
            mock.patch.object(terminal_ui.sys, "stdout", stdout),
        ):
            terminal_ui._safe_print("héllo")
        self.assertEqual(fake_print.call_count, 2)
        # 第二次打印的内容必须能被 ascii 编码（不可表示字符被替换）
        self.assertEqual(fake_print.call_args_list[1].args[0], "h?llo")

    def test_missing_encoding_defaults_to_utf8(self):
        """stdout 没有 encoding 属性时按 utf-8 兜底，不丢失中文。"""
        bad = self._unwrap("gbk")
        stdout = SimpleNamespace(encoding=None)
        with (
            mock.patch("builtins.print", side_effect=[bad, None]) as fake_print,
            mock.patch.object(terminal_ui.sys, "stdout", stdout),
        ):
            terminal_ui._safe_print("中文")
        self.assertEqual(fake_print.call_args_list[1].args[0], "中文")

    def test_non_str_message_is_stringified(self):
        """非字符串消息先转 str 再打印（与正常路径口径一致）。"""
        with mock.patch("builtins.print") as fake_print:
            terminal_ui._safe_print(42)
        fake_print.assert_called_once_with("42")


class DisplayWidthWcwidthTest(unittest.TestCase):
    """terminal_ui.display_width：wcwidth 可选依赖的两条路径。"""

    def test_wcwidth_hit_returns_library_width(self):
        """装了 wcwidth 时必须采用库结果（正确处理 emoji/组合字符）。"""
        with mock.patch.object(terminal_ui, "_wcswidth", return_value=7):
            self.assertEqual(terminal_ui.display_width("abc"), 7)

    def test_wcwidth_sentinel_falls_back_to_manual(self):
        """wcwidth 返回 -1（不可打印控制字符）时回退手工东亚宽度实现。"""
        with mock.patch.object(terminal_ui, "_wcswidth", return_value=-1):
            self.assertEqual(terminal_ui.display_width("中文"), 4)


class TruncateAnsiNarrowTest(unittest.TestCase):
    """terminal_ui.truncate_to_width：省略号本身宽于上限时的 ANSI 分支。"""

    def test_ansi_sequences_survive_ellipsis_overflow(self):
        """max_w 小于省略号宽度时逐 token 截断，ANSI 序列整体透传不占宽度。"""
        result = terminal_ui.truncate_to_width("\033[32mabc\033[0m", 2)
        self.assertEqual(result, "\033[32mab")
        self.assertNotIn("...", result)


class RepoRootWalkToFilesystemRootTest(unittest.TestCase):
    """paths.get_repo_root：标记文件不存在且向上走到文件系统根时的兜底。"""

    def test_falls_back_to_repo_root_constant(self):
        """任何层级都找不到 framework.yaml 时回退 _REPO_ROOT，保持旧行为。"""
        paths.get_repo_root.cache_clear()
        self.addCleanup(paths.get_repo_root.cache_clear)
        with (
            mock.patch.object(paths, "_PACKAGE_ROOT", os.path.join(os.sep, "xhm_probe")),
            mock.patch.object(paths.os.path, "isfile", return_value=False),
        ):
            self.assertEqual(paths.get_repo_root(), paths._REPO_ROOT)


class ChecksumBoundaryTest(unittest.TestCase):
    """common.checksum 的非法参数拒绝与旧接口语义。"""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="xhm_md5_")
        with os.fdopen(fd, "wb") as handle:
            handle.write(b"hello")
        self.addCleanup(os.remove, self.path)

    def test_non_positive_chunk_size_rejected(self):
        """chunk_size <= 0 必须返回 None 而不是空文件的 MD5。

        read(0) 会让分块循环不执行，旧实现会静默返回 d41d8cd9...，
        下游比对会把任意文件判成「内容一致」。
        """
        for chunk_size in (0, -1):
            self.assertIsNone(checksum.compute_md5(self.path, chunk_size=chunk_size))

    def test_positive_chunk_size_works(self):
        """边界内侧：正常分块仍算出真实 MD5。"""
        self.assertEqual(
            checksum.compute_md5(self.path, chunk_size=2),
            "5d41402abc4b2a76b9719d911017c592",  # pragma: allowlist secret - hello 的公开 MD5
        )

    def test_legacy_wrapper_only_returns_md5_on_ok(self):
        """compute_remote_md5 只在 MD5_OK 时返回摘要，其余状态一律 None。"""
        with mock.patch.object(
            checksum, "compute_remote_md5_status", return_value=(checksum.MD5_OK, "abc123")
        ):
            self.assertEqual(checksum.compute_remote_md5("h", "/p", "u"), "abc123")
        with mock.patch.object(
            checksum, "compute_remote_md5_status", return_value=(checksum.MD5_ERROR, None)
        ):
            self.assertIsNone(checksum.compute_remote_md5("h", "/p", "u"))
        with mock.patch.object(
            checksum, "compute_remote_md5_status", return_value=(checksum.MD5_MISSING, None)
        ):
            self.assertIsNone(checksum.compute_remote_md5("h", "/p", "u"))


class CommonConfigDirTest(unittest.TestCase):
    """common.config.__dir__：惰性属性必须出现在 dir() 结果里。"""

    def test_dir_exposes_lazy_attributes(self):
        """IDE 补全 / import * 需要看到惰性常量名。"""
        names = dir(common_config)
        for name in ("PARALLEL_WORKERS", "QUERY_TIMEOUT", "DEFAULT_REMOTE_USER"):
            self.assertIn(name, names)
        self.assertIn("PARALLEL_WORKERS", common_config.__dir__())


class ConfigPathEdgeTest(unittest.TestCase):
    """common.config_path 的探测边界与平台差异分支。"""

    def test_find_repo_root_stops_at_filesystem_root(self):
        """向上探测到文件系统根（parent == current）时终止并返回 None。"""
        with mock.patch.object(config_path.os.path, "isdir", return_value=False):
            self.assertIsNone(config_path.find_repo_root(os.path.join(os.sep, "tmp", "x.py")))

    def test_config_search_dirs_dedupes_repeated_directory(self):
        """当前目录与模块目录相同时只保留一份（按 normcase 去重）。"""
        module_file = os.path.join(os.getcwd(), "m.py")
        with mock.patch.object(config_path, "find_repo_root", return_value=None):
            dirs = config_path.config_search_dirs(module_file)
        self.assertEqual(dirs, [os.path.abspath(os.getcwd())])

    def test_candidate_trusted_on_windows(self):
        """Windows 无 uid 语义，候选配置一律信任（与锁目录校验同口径）。"""
        work = tempfile.mkdtemp(prefix="xhm_cfg_win_")
        self.addCleanup(os.rmdir, work)
        candidate = os.path.join(work, "a.json")
        with open(candidate, "w", encoding="utf-8") as handle:
            handle.write("{}")
        self.addCleanup(os.remove, candidate)
        with mock.patch.object(config_path.os, "name", "nt"):
            self.assertTrue(config_path._candidate_is_trusted(work, candidate))

    def test_candidate_stat_failure_is_untrusted(self):
        """stat 失败（目录/文件已消失）必须按不可信处理，不能放行。"""
        with mock.patch.object(config_path.os, "stat", side_effect=OSError("gone")):
            self.assertFalse(config_path._candidate_is_trusted("/tmp", "/tmp/a.json"))


class ExceptionPickleTest(unittest.TestCase):
    """XhmError 的 pickle 协议：跨进程传递后保留定位信息。"""

    def test_pickle_preserves_message_and_context(self):
        """默认 reduce 会丢 context；重写后必须原样恢复。"""
        original = XhmError("boom", host="h", code=3)
        restored = pickle.loads(pickle.dumps(original))
        self.assertIsInstance(restored, XhmError)
        self.assertEqual(restored.message, "boom")
        self.assertEqual(restored.context, {"host": "h", "code": 3})
        self.assertEqual(str(restored), "boom [host=h, code=3]")

    def test_setstate_with_none_state_keeps_args_message(self):
        """state 为 None 时回退到 args[0]，不抛出。"""
        restored = XhmError.__new__(XhmError)
        restored.args = ("from-args",)
        restored.__setstate__(None)
        self.assertEqual(restored.context, {})
        self.assertEqual(restored.message, "from-args")

    def test_subclass_pickle_restores_type(self):
        """子类（FileOperationError 等）经 pickle 后类型不变。"""
        from common.exceptions import FileOperationError

        restored = pickle.loads(pickle.dumps(FileOperationError("bad", path="/x")))
        self.assertIsInstance(restored, FileOperationError)
        self.assertEqual(restored.context, {"path": "/x"})


class _WaitTimeoutProc(object):
    """wait() 始终超时的假进程，用于触发 _terminate_process_tree 的升级分支。"""

    pid = 4242

    def __init__(self):
        self.wait_calls = 0

    def wait(self, timeout=None):
        self.wait_calls += 1
        raise subprocess.TimeoutExpired("probe", timeout)


class MysqlCharsetTerminateEscalationTest(unittest.TestCase):
    """mysql_charset._terminate_process_tree：SIGTERM 不收时升级 SIGKILL。"""

    def test_escalates_to_sigkill_when_term_times_out(self):
        """ssh 孙进程不响应 SIGTERM 时必须 SIGKILL 并再次收割。"""
        import signal

        proc = _WaitTimeoutProc()
        with (
            mock.patch.object(mysql_charset.os, "getpgid", return_value=4242),
            mock.patch.object(mysql_charset.os, "killpg") as killpg,
        ):
            mysql_charset._terminate_process_tree(proc)
        self.assertEqual(killpg.call_count, 2)
        self.assertEqual(killpg.call_args_list[0].args[1], signal.SIGTERM)
        self.assertEqual(killpg.call_args_list[1].args[1], signal.SIGKILL)
        self.assertEqual(proc.wait_calls, 2)


class PackageBootstrapTest(unittest.TestCase):
    """common/xhm 包入口：包目录不在 sys.path 时的补位逻辑。"""

    @staticmethod
    def _exec_init(module, fake_file):
        with open(module.__file__, encoding="utf-8") as handle:
            source = handle.read()
        namespace = {"__name__": "bootstrap_probe", "__file__": fake_file}
        # 编译时用真实文件名（覆盖率按文件名归属行），执行时 __file__ 用假路径，
        # 模拟「包目录不在 sys.path」的导入场景。
        exec(compile(source, module.__file__, "exec"), namespace)
        return namespace

    def test_common_init_inserts_package_dir(self):
        """包模式导入（pip/import xhm.common）时把仓库根补进 sys.path 头部。"""
        tmp = tempfile.mkdtemp(prefix="xhm_bootstrap_")
        fake = os.path.join(tmp, "common", "__init__.py")
        try:
            self._exec_init(sys.modules["common"], fake)
            self.assertIn(tmp, sys.path)
            self.assertEqual(sys.path[0], tmp)
        finally:
            while tmp in sys.path:
                sys.path.remove(tmp)

    def test_xhm_init_appends_repo_root(self):
        """经符号链接导入 xhm 时用 realpath 追加仓库根，避免重复/遮蔽。"""
        tmp = tempfile.mkdtemp(prefix="xhm_bootstrap_")
        fake = os.path.join(tmp, "xhm", "__init__.py")
        real_root = os.path.dirname(os.path.dirname(os.path.realpath(fake)))
        try:
            self._exec_init(xhm, fake)
            self.assertIn(real_root, sys.path)
        finally:
            while real_root in sys.path:
                sys.path.remove(real_root)


if __name__ == "__main__":
    unittest.main()
