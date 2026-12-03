#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sqls（多语句）与脚本模式路径引导的回归用例。

覆盖：
- select 类型支持 sqls，逐条校验、任一条非法整体拒绝；
- 多条语句顺序写入同一文件，全部成功才落盘，中途失败保留原文件；
- 脚本模式把本仓库根前置到 sys.path，避免加载到同名旧副本。
"""

import io
import os
import re
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class SqlsPrepareTest(unittest.TestCase):
    """task_preparer 对 sqls 的校验与渲染。"""

    def setUp(self):
        import modules.sql.execute_sql.task_preparer as preparer

        self.preparer = preparer
        self._orig_whitelist = preparer.validate_path_whitelist
        # 测试不写仓库目录：白名单直接放行
        preparer.validate_path_whitelist = lambda *a, **k: True
        self.params = {
            "today": "2026-11-12",
            "tomorrow": "2026-11-13",
            "month_first_day": "2026-11-01",
            "now": "2026-11-12_1650",
        }
        workdir = tempfile.mkdtemp(prefix="xhm_test_prepare_")
        self.addCleanup(shutil.rmtree, workdir, ignore_errors=True)
        self.out = os.path.join(workdir, "merged_{today}.txt")

    def tearDown(self):
        self.preparer.validate_path_whitelist = self._orig_whitelist

    def test_select_accepts_sqls(self):
        task = {"sqls": ["SELECT 1", "SELECT 2"], "output_path": self.out}
        self.assertTrue(self.preparer._validate_task(0, task))
        prepared = self.preparer._prepare_task(0, task, self.params, False)
        self.assertIsNotNone(prepared)
        self.assertEqual(len(prepared["statements"]), 2)
        self.assertTrue(prepared["output_path"].endswith("merged_2026-11-12.txt"))

    def test_placeholder_rendered_per_statement(self):
        task = {"sqls": ["SELECT '{today}'", "SELECT '{today}'"], "output_path": self.out}
        prepared = self.preparer._prepare_task(0, task, self.params, False)
        self.assertEqual(prepared["statements"], ["SELECT '2026-11-12'", "SELECT '2026-11-12'"])

    def test_one_invalid_statement_rejects_all(self):
        task = {"sqls": ["SELECT 1", "DELETE FROM t"], "output_path": self.out}
        self.assertIsNone(self.preparer._prepare_task(0, task, self.params, False))

    def test_sqls_type_checked(self):
        self.assertFalse(self.preparer._validate_task(0, {"sqls": 123, "output_path": self.out}))
        self.assertFalse(
            self.preparer._validate_task(0, {"sqls": {"a": 1}, "output_path": self.out})
        )


class MultiStatementExecTest(unittest.TestCase):
    """run_mysql_streaming_multi：合并写入 + 失败保留原文件。"""

    def setUp(self):
        import common.mysql_client as client

        self.client = client
        self._orig_start = client._start_proc
        self._orig_final = client._finalize_mysql_proc
        self.state = {"payloads": [], "seen": [], "codes": {}, "errs": {}}

    def tearDown(self):
        self.client._start_proc = self._orig_start
        self.client._finalize_mysql_proc = self._orig_final

    class _Proc:
        def __init__(self, data):
            self.stdout = io.BytesIO(data)
            self.returncode = 0

        def wait(self, timeout=None):
            return self.returncode

        def poll(self):
            return self.returncode

    class _Thread:
        def join(self, timeout=None):
            return None

    def _install(self, payloads, codes=None, errs=None):
        self.state["payloads"] = payloads
        self.state["seen"] = []
        self.state["codes"] = codes or {}
        self.state["errs"] = errs or {}

        def fake_start(cmd, timeout, stdin_data=None, extra_env=None):
            idx = len(self.state["seen"])
            self.state["seen"].append(stdin_data)
            return self._Proc(self.state["payloads"][idx]), None, self._Thread(), {"data": b""}

        def fake_final(proc, timer, thread, buffer):
            idx = len(self.state["seen"]) - 1
            return self.state["codes"].get(idx, 0), self.state["errs"].get(idx, "")

        self.client._start_proc = fake_start
        self.client._finalize_mysql_proc = fake_final

    def _tmp_out(self) -> str:
        """临时输出文件：目录带统一前缀（xhm_test_），用例结束自动清理。"""
        workdir = tempfile.mkdtemp(prefix="xhm_test_exec_")
        self.addCleanup(shutil.rmtree, workdir, ignore_errors=True)
        return os.path.join(workdir, "o.txt")

    def test_merges_rows_into_one_file(self):
        out = self._tmp_out()
        self._install([b"a\tb\nc\td\n", b"e\tf\n"])
        ok, rows, err = self.client.run_mysql_streaming_multi(
            {"charset": "utf8mb4"}, ["SELECT 1", "SELECT 2"], out, "|", 10, "T"
        )
        self.assertTrue(ok, err)
        self.assertEqual(rows, 3)
        with open(out, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "a|b\nc|d\ne|f\n")
        self.assertEqual(len(self.state["seen"]), 2)

    def test_failure_keeps_original_file(self):
        out = self._tmp_out()
        with open(out, "w", encoding="utf-8") as handle:
            handle.write("ORIGINAL\n")
        self._install([b"x\ty\n", b""], codes={1: 1}, errs={1: "boom"})
        ok, rows, err = self.client.run_mysql_streaming_multi(
            {"charset": "utf8mb4"}, ["SELECT 1", "SELECT 2"], out, "|", 10, "T"
        )
        self.assertFalse(ok)
        self.assertEqual(rows, 1)
        self.assertIn("语句#2", err)
        with open(out, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "ORIGINAL\n")

    def test_single_statement(self):
        out = self._tmp_out()
        self._install([b"z\n"])
        ok, rows, _ = self.client.run_mysql_streaming_multi(
            {"charset": "utf8mb4"}, ["SELECT 1"], out, "|", 10, "T"
        )
        self.assertTrue(ok)
        self.assertEqual(rows, 1)


class RepoRootBootstrapTest(unittest.TestCase):
    """脚本模式必须用本仓库副本，而不是 PYTHONPATH 上的同名旧目录。"""

    def test_bootstrap_points_to_this_repo(self):
        import modules.sql.execute_sql.execute_sql as entry

        root = entry._bootstrap_repo_root()
        self.assertTrue(os.path.isdir(os.path.join(root, "common")))
        self.assertTrue(os.path.isdir(os.path.join(root, "modules")))

        # 断言「优先级」而不是「位置索引」：多个模块都会把自己所在的目录
        # 前置到 sys.path[0]，仓库根的绝对下标会随导入顺序漂移（曾因此在
        # 全量跑时随机失败）。这里要防的实质是「加载到别的 xhm 副本」，
        # 所以只要求本仓库根排在其它 xhm 目录之前。
        normalized = [p.replace("\\", "/").rstrip("/") for p in sys.path]
        root_norm = root.replace("\\", "/").rstrip("/")
        self.assertIn(root_norm, normalized, "仓库根应在 sys.path 中")

        root_index = normalized.index(root_norm)
        for index, path_entry in enumerate(normalized):
            if index == root_index or not path_entry:
                continue
            if path_entry == root_norm or path_entry.startswith(root_norm + "/"):
                continue
            if re.search(r"/xhm\d*(?:/|$)", path_entry):
                self.assertLess(
                    root_index,
                    index,
                    "仓库根应排在其它 xhm 副本之前，实际排在 {} 之后".format(entry),
                )

    def test_config_resolves_to_this_repo(self):
        import modules.sql.execute_sql.config as config

        expected = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        actual = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(config.__file__))))
        )
        self.assertEqual(os.path.normcase(actual), os.path.normcase(expected))
        self.assertTrue(hasattr(config, "MAX_TASKS"))


if __name__ == "__main__":
    unittest.main()
