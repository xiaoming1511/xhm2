# -*- coding: utf-8 -*-
"""dpzs 采集源文件缓存回归测试（同一次运行同一源文件只读一次）。"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common.exceptions import ValidationError
from modules.report.dpzs_data import dpzs_collect as collect


class SharedSourceCacheTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_collect_cache_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.src = os.path.join(self.work, "shared.csv")
        with open(self.src, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("app1,42,20261203120000\napp2,7,20261203120100\n")

    def _jobs(self):
        base = {
            "file": self.src,
            "separator": ",",
            "prefix": "PRE*",
            "key_field": "1",
            "time_field": "3",
        }
        first = dict(base, fields="2:ma:int", filename="a.tok")
        second = dict(base, fields="2:mb:int", filename="b.tok")
        return {"a": first, "b": second}

    def test_two_jobs_share_one_read(self):
        with mock.patch.object(collect, "read_text_auto", wraps=collect.read_text_auto) as reader:
            generated, total_rows = collect._run_collect_jobs(
                ["a", "b"], self._jobs(), {}, {}, "h", "ip", "202612031230", self.work
            )

        self.assertEqual(reader.call_count, 1)
        self.assertEqual(total_rows, 4)
        self.assertEqual([os.path.basename(p) for p in generated], ["a.tok", "b.tok"])
        with open(generated[0], encoding="utf-8") as handle:
            self.assertEqual(
                handle.read().splitlines(),
                [
                    "PRE*app1|ma|42|20261203120000",
                    "PRE*app2|ma|7|20261203120100",
                ],
            )
        with open(generated[1], encoding="utf-8") as handle:
            self.assertEqual(
                handle.read().splitlines(),
                [
                    "PRE*app1|mb|42|20261203120000",
                    "PRE*app2|mb|7|20261203120100",
                ],
            )

    def test_missing_source_still_raises(self):
        job = self._jobs()["a"]
        job["file"] = os.path.join(self.work, "absent.csv")
        with self.assertRaises(ValidationError):
            collect._collect_one_job("a", job, {}, {}, "h", "ip", "202612031230", self.work, {}, {})


if __name__ == "__main__":
    unittest.main()
