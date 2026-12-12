#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置文件路径解析测试（common.config_path）。

统一规则：
  1. 带目录部分 → 按给定路径，缺失即报错
  2. 裸文件名   → 当前目录 → 模块目录 → 仓库根，命中第一个
  3. 未给出     → required=True 报错；required=False 返回 None

并覆盖 execute_sql / check-files 两个真实入口的行为。
"""

import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from common.config_path import (
    config_search_dirs,
    find_repo_root,
    resolve_config_path,
)
from common.exceptions import FileOperationError, ValidationError

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeTree(object):
    """临时目录树：cwd / 模块目录 / 仓库根 三者分开，便于验证回退顺序。"""

    def __init__(self):
        self._cwd = os.getcwd()
        # macOS 的 /var（以及 /tmp）是指向 /private/var 的符号链接：mkdtemp 返回的
        # /var/... 与 os.getcwd() 规范化后的 /private/var/... 不同，realpath 统一两者。
        self.base = os.path.realpath(tempfile.mkdtemp(prefix="xhm_cfg_"))
        self.root = os.path.join(self.base, "repo")
        self.module_dir = os.path.join(self.root, "modules", "demo")
        self.cwd = os.path.join(self.base, "work")
        for path in (os.path.join(self.root, "common"), self.module_dir, self.cwd):
            os.makedirs(path)
        self.module_file = os.path.join(self.module_dir, "demo.py")
        with open(self.module_file, "w", encoding="utf-8") as handle:
            handle.write("# fake module\n")
        os.chdir(self.cwd)

    def write(self, directory, name, content="{}"):
        path = os.path.join(directory, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    def close(self):
        os.chdir(self._cwd)
        shutil.rmtree(self.base, ignore_errors=True)


class ResolveConfigPathTest(unittest.TestCase):
    """resolve_config_path 的三条规则。"""

    def setUp(self):
        self.tree = FakeTree()

    def tearDown(self):
        self.tree.close()

    def _resolve(self, raw, **kwargs):
        kwargs.setdefault("module_file", self.tree.module_file)
        return resolve_config_path(raw, **kwargs)

    # ---------- 规则 2：裸文件名 ----------
    def test_bare_name_prefers_cwd(self):
        expect = self.tree.write(self.tree.cwd, "gongdan.json")
        self.tree.write(self.tree.module_dir, "gongdan.json")  # 同名干扰
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            got = self._resolve("gongdan.json")
        self.assertEqual(os.path.normcase(got), os.path.normcase(expect))
        self.assertEqual(buffer.getvalue(), "")  # 命中当前目录不打印提示

    def test_bare_name_falls_back_to_module_dir(self):
        expect = self.tree.write(self.tree.module_dir, "task.json")
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            got = self._resolve("task.json")
        self.assertEqual(os.path.normcase(got), os.path.normcase(expect))
        self.assertEqual(buffer.getvalue(), "")  # 回退静默，不打印提示

    def test_bare_name_falls_back_to_repo_root(self):
        expect = self.tree.write(self.tree.root, "shared.json")
        with redirect_stdout(io.StringIO()):
            got = self._resolve("shared.json")
        self.assertEqual(os.path.normcase(got), os.path.normcase(expect))

    def test_bare_name_missing_lists_all_dirs(self):
        with self.assertRaises(FileOperationError) as ctx:
            self._resolve("nope.json")
        message = str(ctx.exception)
        for directory in (self.tree.cwd, self.tree.module_dir, self.tree.root):
            self.assertIn(os.path.basename(directory), message)

    def test_repo_root_fallback_is_silent(self):
        self.tree.write(self.tree.root, "shared2.json")
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            self._resolve("shared2.json")
        self.assertEqual(buffer.getvalue(), "")

    # ---------- 规则 1：带目录部分 ----------
    def test_with_dir_part_missing_raises(self):
        with self.assertRaises(FileOperationError) as ctx:
            self._resolve(os.path.join("missing", "x.json"))
        self.assertIn("找不到指定的文件", str(ctx.exception))

    def test_with_dir_part_keeps_literal(self):
        """带目录部分时不做模块目录回退，避免"写错路径却默默跑另一份"。"""
        self.tree.write(self.tree.module_dir, "x.json")
        with self.assertRaises(FileOperationError):
            self._resolve(os.path.join(".", "x.json"))

    def test_with_dir_part_existing(self):
        expect = self.tree.write(self.tree.cwd, "a.json")
        self.assertEqual(
            os.path.normcase(self._resolve(os.path.join(".", "a.json"))), os.path.normcase(expect)
        )

    def test_absolute_path(self):
        expect = self.tree.write(self.tree.cwd, "abs.json")
        self.assertEqual(os.path.normcase(self._resolve(expect)), os.path.normcase(expect))

    # ---------- 规则 3：未指定 ----------
    def test_required_raises_with_usage(self):
        with self.assertRaises(ValidationError) as ctx:
            self._resolve(None, usage="xhm demo <配置文件>")
        self.assertIn("xhm demo <配置文件>", str(ctx.exception))

    def test_required_blank_string_raises(self):
        with self.assertRaises(ValidationError):
            self._resolve("   ")

    def test_optional_returns_none(self):
        self.assertIsNone(self._resolve(None, required=False))
        self.assertIsNone(self._resolve("", required=False))

    # ---------- 搜索目录 ----------
    def test_search_dirs_order(self):
        dirs = config_search_dirs(self.tree.module_file)
        self.assertEqual(dirs[0], os.path.abspath(self.tree.cwd))
        self.assertEqual(dirs[1], os.path.abspath(self.tree.module_dir))
        self.assertEqual(dirs[2], os.path.abspath(self.tree.root))

    def test_find_repo_root_requires_both_dirs(self):
        self.assertEqual(
            os.path.normcase(find_repo_root(self.tree.module_file)),
            os.path.normcase(self.tree.root),
        )
        self.assertIsNone(find_repo_root(None))


class ExecuteSqlEntryTest(unittest.TestCase):
    """execute_sql 的包装层：必填 + 回退到模块目录。"""

    def setUp(self):
        self._cwd = os.getcwd()
        # 同 FakeTree：realpath 消除 macOS /var → /private/var 符号链接带来的差异，
        # 使 mkdtemp 路径与 os.getcwd() 可比较。
        self.cwd = os.path.realpath(tempfile.mkdtemp(prefix="xhm_cfg_sql_"))
        os.chdir(self.cwd)
        import modules.sql.execute_sql.execute_sql as execute_sql

        self.execute_sql = execute_sql

    def tearDown(self):
        os.chdir(self._cwd)
        shutil.rmtree(self.cwd, ignore_errors=True)

    def test_bare_name_hits_module_config(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            got = self.execute_sql.resolve_config_path("gongdan.json")
        self.assertEqual(
            os.path.normcase(got),
            os.path.normcase(
                os.path.join(
                    os.path.dirname(os.path.abspath(self.execute_sql.__file__)), "gongdan.json"
                )
            ),
        )
        self.assertEqual(buffer.getvalue(), "")  # 回退静默

    def test_cwd_wins_over_module_dir(self):
        path = os.path.join(self.cwd, "gongdan.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("[]")
        self.assertEqual(
            os.path.normcase(self.execute_sql.resolve_config_path("gongdan.json")),
            os.path.normcase(path),
        )

    def test_no_arg_raises(self):
        with self.assertRaises(ValidationError) as ctx:
            self.execute_sql.resolve_config_path(None)
        self.assertIn("未指定任务配置文件", str(ctx.exception))


class EntrySmokeTest(unittest.TestCase):
    """真实命令链路（不连数据库）。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="xhm_cfg_e2e_")
        cls.config = os.path.join(cls.tmp, "bad.json")
        with open(cls.config, "w", encoding="utf-8") as handle:
            handle.write('[{"sql": "DELETE FROM t", "output_path": "out.txt"}]')

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _run(self, args):
        env = dict(os.environ)
        env["PYTHONPATH"] = REPO_ROOT
        env["XHM_PYTHONIO_ENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, "-m", "xhm", *args],
            cwd=self.tmp,
            env=env,
            capture_output=True,
            timeout=120,
        )

    def test_sql_without_config_errors(self):
        result = self._run(["sql"])
        text = (result.stdout + result.stderr).decode("utf-8", "replace")
        self.assertIn("未指定任务配置文件", text)
        self.assertEqual(result.returncode, 2)

    def test_sql_bare_name_reads_cwd_config(self):
        result = self._run(["sql", "bad.json"])
        text = (result.stdout + result.stderr).decode("utf-8", "replace")
        self.assertIn("安全拒绝", text)  # 证明真的读到了这份配置
        self.assertEqual(result.returncode, 2)

    def test_sql_full_path(self):
        result = self._run(["sql", self.config])
        text = (result.stdout + result.stderr).decode("utf-8", "replace")
        self.assertIn("安全拒绝", text)
        self.assertEqual(result.returncode, 2)

    def test_check_files_missing_config_errors(self):
        result = self._run(["check-files", "no_such_rules.json"])
        text = (result.stdout + result.stderr).decode("utf-8", "replace")
        self.assertIn("找不到规则配置文件", text)
        self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
