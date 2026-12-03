# -*- coding: utf-8 -*-
"""DPZS 采集任务选择/单任务执行回归测试（dpzs_collect 重构辅助函数）。

``process_data_by_collect`` 拆分后，任务选择与单任务执行成为独立函数；
这里覆盖 profile/enabled 优先级、配置缺失的报错契约，以及单任务从源文件
到输出文件的关键路径。
"""

import configparser
import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common.exceptions import ValidationError
from modules.report.dpzs_data import dpzs_collect as collect


class SelectJobsTest(unittest.TestCase):
    JOBS = {"a": {}, "b": {}}

    def test_profile_wins(self):
        self.assertEqual(collect._select_collect_jobs(self.JOBS, ["a"], "b"), ["b"])

    def test_unknown_profile_raises(self):
        with self.assertRaises(ValidationError):
            collect._select_collect_jobs(self.JOBS, [], "missing")

    def test_enabled_filters_and_warns_missing(self):
        out = io.StringIO()
        with redirect_stdout(out):
            selected = collect._select_collect_jobs(self.JOBS, ["a", "missing"], None)
        self.assertEqual(selected, ["a"])
        self.assertIn("missing", out.getvalue())

    def test_no_enabled_runs_all(self):
        self.assertEqual(collect._select_collect_jobs(self.JOBS, [], None), ["a", "b"])

    def test_nothing_selected_raises(self):
        with self.assertRaises(ValidationError):
            collect._select_collect_jobs(self.JOBS, ["missing"], None)


class LoadJobsTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_collect_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def _write_ini(self, content):
        path = os.path.join(self.work, "collect.ini")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    def test_located_profile(self):
        path = self._write_ini(
            "[COLLECT]\n"
            "enabled = a\n"
            "[DEFAULT]\n"
            "prefix = P\n"
            "[a]\n"
            "file = src.txt\n"
            "fields = 2:metric:int\n"
            "[a:rename]\n"
            "Old = New\n"
        )
        out = io.StringIO()
        with redirect_stdout(out):
            cfg, jobs, renames = collect._load_collect_jobs({}, "collect.ini", path)
        self.assertEqual(cfg.get("enabled"), "a")
        self.assertIn("a", jobs)
        self.assertEqual(jobs["a"].get("prefix"), "P")
        self.assertEqual(renames["a"], {"old": "New"})
        self.assertIn("采集配置", out.getvalue())

    def test_cli_fallback_without_config(self):
        out = io.StringIO()
        overrides = {"file": "src.txt", "fields": "2:metric"}
        with redirect_stdout(out):
            cfg, jobs, renames = collect._load_collect_jobs(overrides, "collect.ini", None)
        self.assertEqual((cfg, jobs, renames), ({}, {"cli": {}}, {}))
        self.assertIn("未找到采集配置文件", out.getvalue())

    def test_missing_config_without_overrides_raises(self):
        with self.assertRaises(ValidationError):
            collect._load_collect_jobs({}, "collect.ini", None)

    def test_collect_config_and_output_dir(self):
        path = self._write_ini("[OUTPUT]\noutput_dir = /tmp/out\n")
        config = collect._load_collect_config(path)
        self.assertEqual(collect._collect_output_dir(config), "/tmp/out")

        empty = configparser.ConfigParser()
        self.assertEqual(collect._collect_output_dir(empty), "")

        out = io.StringIO()
        with redirect_stdout(out):
            missing = collect._load_collect_config(os.path.join(self.work, "absent.ini"))
        self.assertEqual(collect._collect_output_dir(missing), "")
        self.assertIn("未找到 config.ini", out.getvalue())


class CollectOneJobTest(unittest.TestCase):
    """单任务关键路径：解析源文件 → 写 tok → 返回行数/路径。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_collect_job_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.src = os.path.join(self.work, "src.csv")
        with open(self.src, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("app1,42,20261203120000\napp2,7,20261203120100\n")

    def _job(self, **extra):
        job = {
            "file": self.src,
            "separator": ",",
            "prefix": "PRE*",
            "key_field": "1",
            "time_field": "3",
            "fields": "2:metric:int",
            "filename": "out_{task}.tok",
        }
        job.update(extra)
        return job

    def test_builds_rows_and_writes_file(self):
        seen = {}
        rows, path = collect._collect_one_job(
            "job", self._job(), {}, {}, "host1", "10.0.0.1", "202612031230", self.work, seen
        )
        self.assertEqual(rows, 2)
        self.assertEqual(seen, {"out_job.tok": "job"})
        self.assertTrue(path.endswith("out_job.tok"))
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        self.assertEqual(
            lines,
            [
                "PRE*app1|metric|42|20261203120000",
                "PRE*app2|metric|7|20261203120100",
            ],
        )

    def test_missing_source_raises(self):
        job = self._job(file=os.path.join(self.work, "absent.csv"))
        with self.assertRaises(ValidationError):
            collect._collect_one_job("job", job, {}, {}, "h", "ip", "202612031230", self.work, {})

    def test_duplicate_filename_raises(self):
        with self.assertRaises(ValidationError):
            collect._collect_one_job(
                "job",
                self._job(filename="same.tok"),
                {},
                {},
                "h",
                "ip",
                "202612031230",
                self.work,
                {"same.tok": "previous"},
            )

    def test_skips_when_no_fields(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rows, path = collect._collect_one_job(
                "job", self._job(fields=""), {}, {}, "h", "ip", "202612031230", self.work, {}
            )
        self.assertEqual((rows, path), (0, None))
        self.assertIn("未配置有效采集字段", out.getvalue())


if __name__ == "__main__":
    unittest.main()
