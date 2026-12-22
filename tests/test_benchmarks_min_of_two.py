#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""benchmark 每条用例两次独立 pass 取较小值（min-of-two）的单元测试。

``benchmarks/cases.py`` 的 ``Case.run`` 现在做两次独立测量（各自 warmup 后
重复 ``repeats`` 轮），每个 pass 各取中位数，报告/门禁值 ``median_ms`` 取
两次中位数中的较小者。本文件用注入的样本锁定该语义（不跑真实基准）：

- 第一次被整体抬高、第二次正常 → 取小后门禁通过（若退回单次测第一次会红）；
- 两次都慢 → 最小中位数仍超阈值，门禁保持红色；
- 两次顺序互换 → 始终取较小者（防止取最后一次/取大值）；
- 统计字段来自被选中的 pass，单 pass 样本数与 ``repeats`` 语义不变；
- results JSON 既有字段一个不少，新增 ``runs`` / ``pass_medians`` /
  ``selected_pass`` 且可被 ``_write_json`` / ``_compare`` / ``_write_baseline``
  正常消费。
"""

import json
import os
import statistics
import sys
import tempfile
import unittest
from typing import Any, Dict, List, Tuple
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from benchmarks.cases import Case
from benchmarks.run import _compare, _write_baseline, _write_json


def _stub_work() -> Tuple[Any, None]:
    """返回不可执行的占位 work：真实计时被 mock 的 ``_sample`` 取代。"""
    return (lambda: None), None


class TwoPassSelectionTest(unittest.TestCase):
    """``Case.run``：两次独立 pass 各取中位数，最终取较小者。"""

    def _run_case(self, pass_samples: List[List[float]]) -> Tuple[Dict[str, Any], mock.MagicMock]:
        case = Case(
            name="case.two_pass",
            description="fake two-pass case",
            make=_stub_work,
            warmup=1,
            repeats=len(pass_samples[0]),
            measure_memory=False,
        )
        with mock.patch("benchmarks.cases._sample", side_effect=pass_samples) as sample:
            result = case.run()
        return result, sample

    def test_first_pass_inflated_second_normal_passes_gate(self):
        """第一次被抬高（40ms）、第二次正常（10ms）→ 取小后 10ms 通过门禁。"""
        elevated = [40.0, 41.0, 39.0]  # median 40
        normal = [10.0, 10.2, 9.8]  # median 10

        result, sample = self._run_case([elevated, normal])

        self.assertEqual(sample.call_count, 2, "必须做两次独立 pass")
        self.assertEqual(result["runs"], 2)
        self.assertEqual(result["pass_medians"], [40.0, 10.0])
        self.assertEqual(result["selected_pass"], 1)
        self.assertEqual(result["median_ms"], 10.0)
        # 其余统计字段来自被选中的第二次 pass，单 pass 样本数仍为 repeats。
        self.assertEqual(result["samples_ms"], normal)
        self.assertEqual(result["repeats"], 3)
        self.assertEqual(result["min_ms"], 9.8)
        self.assertEqual(result["max_ms"], 10.2)
        self.assertEqual(result["mean_ms"], statistics.fmean(normal))
        self.assertEqual(result["stdev_ms"], statistics.pstdev(normal))

        rows = _compare(
            [result],
            {"cases": {"case.two_pass": {"median_ms": 5.0, "factor": 3.0}}},
            3.0,
            1.0,
        )
        # 5ms × 3 = 15ms；单次取第一次 40ms 会 REGRESSED，取小后 10ms 判 ok。
        self.assertEqual(rows[0]["status"], "ok")

    def test_both_passes_slow_still_regresses(self):
        """两次 pass 都慢时，较小中位数仍超阈值，门禁不得被稀释成通过。"""
        slow_a = [40.0, 42.0, 38.0]  # median 40
        slow_b = [45.0, 46.0, 44.0]  # median 45

        result, _ = self._run_case([slow_a, slow_b])

        self.assertEqual(result["pass_medians"], [40.0, 45.0])
        self.assertEqual(result["median_ms"], 40.0)
        self.assertEqual(result["selected_pass"], 0)

        rows = _compare(
            [result],
            {"cases": {"case.two_pass": {"median_ms": 5.0, "factor": 3.0}}},
            3.0,
            1.0,
        )
        self.assertEqual(rows[0]["status"], "REGRESSED")

    def test_selection_is_order_independent(self):
        """交换两次 pass 顺序仍取较小者；取最后一次或取大值都会让本测试变红。"""
        normal = [10.0, 10.2, 9.8]  # median 10
        elevated = [40.0, 41.0, 39.0]  # median 40

        result, _ = self._run_case([normal, elevated])

        self.assertEqual(result["pass_medians"], [10.0, 40.0])
        self.assertEqual(result["selected_pass"], 0)
        self.assertEqual(result["median_ms"], 10.0)
        self.assertEqual(result["samples_ms"], normal)

    def test_identical_passes_select_first(self):
        """两次中位数相同时选中第一个 pass，结果确定且等于该中位数。"""
        samples = [5.0, 6.0, 4.0]
        result, _ = self._run_case([samples, list(samples)])
        self.assertEqual(result["pass_medians"], [5.0, 5.0])
        self.assertEqual(result["selected_pass"], 0)
        self.assertEqual(result["median_ms"], 5.0)

    def test_runs_one_keeps_single_pass_semantics(self):
        """显式 runs=1 时退化为单次测量，字段形状保持一致。"""
        samples = [3.0, 4.0, 5.0]
        case = Case(
            name="case.single",
            description="single pass",
            make=_stub_work,
            warmup=1,
            repeats=len(samples),
            runs=1,
            measure_memory=False,
        )
        with mock.patch("benchmarks.cases._sample", return_value=samples) as sample:
            result = case.run()
        self.assertEqual(sample.call_count, 1)
        self.assertEqual(result["runs"], 1)
        self.assertEqual(result["pass_medians"], [4.0])
        self.assertEqual(result["selected_pass"], 0)
        self.assertEqual(result["median_ms"], 4.0)

    def test_runs_zero_rejected(self):
        """runs < 1 无法选出 pass，构造时直接报错而不是运行期崩溃。"""
        with self.assertRaises(ValueError):
            Case(
                name="case.bad",
                description="bad",
                make=_stub_work,
                runs=0,
            )


class ResultSchemaCompatibilityTest(unittest.TestCase):
    """results JSON 向后兼容：旧字段齐全，新增字段可被下游消费。"""

    #: min-of-two 之前就存在的字段（外部读取方依赖这些键一个不能少）。
    LEGACY_KEYS = {
        "name",
        "description",
        "factor",
        "repeats",
        "median_ms",
        "mean_ms",
        "min_ms",
        "max_ms",
        "stdev_ms",
        "samples_ms",
        "peak_kib",
        "peak_kib_note",
    }

    def _result(self) -> Dict[str, Any]:
        samples_a = [20.0, 21.0, 19.0]
        samples_b = [10.0, 10.5, 9.5]
        case = Case(
            name="case.schema",
            description="schema",
            make=_stub_work,
            warmup=1,
            repeats=3,
            measure_memory=False,
        )
        with mock.patch("benchmarks.cases._sample", side_effect=[samples_a, samples_b]):
            return case.run()

    def test_legacy_and_new_fields_present(self):
        """旧字段集合完整保留，并新增 runs/pass_medians/selected_pass。"""
        result = self._result()
        self.assertTrue(self.LEGACY_KEYS.issubset(result), self.LEGACY_KEYS - set(result))
        self.assertEqual(result["runs"], 2)
        self.assertEqual(result["pass_medians"], [20.0, 10.0])
        self.assertEqual(result["selected_pass"], 1)
        # 全量结果必须可 JSON 序列化（浮点/列表均可）。
        json.dumps(result)

    def test_write_json_round_trip_keeps_all_fields(self):
        """``_write_json`` 原样落盘新旧字段，artifact 读取方不受影响。"""
        result = self._result()
        env = {
            "python": "3.13.17",
            "platform": "Linux-test",
            "machine": "x86_64",
            "processor": "unknown",
        }
        comparison = [
            {
                "name": "case.schema",
                "status": "ok",
                "baseline_ms": 10.0,
                "ratio": 1.0,
                "delta_ms": 0.0,
                "factor": 3.0,
            }
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "results.json")
            _write_json(path, env, [], [result], comparison)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)

        self.assertEqual(payload["schema_version"], 1)
        case_payload = payload["cases"][0]
        self.assertTrue(self.LEGACY_KEYS.issubset(case_payload))
        self.assertEqual(case_payload["median_ms"], 10.0)
        self.assertEqual(case_payload["pass_medians"], [20.0, 10.0])
        self.assertEqual(case_payload["runs"], 2)
        self.assertEqual(payload["comparison"], comparison)

    def test_write_baseline_uses_selected_median(self):
        """``--write-baseline`` 写入判定值（min-of-two），不破坏基线 schema。"""
        result = self._result()
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "baseline.json")
            _write_baseline(path, {"python": "3.13.17"}, [result])
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)

        self.assertEqual(payload["schema_version"], 1)
        entry = payload["cases"]["case.schema"]
        self.assertEqual(entry["median_ms"], 10.0)
        self.assertEqual(entry["factor"], 3.0)


if __name__ == "__main__":
    unittest.main()
