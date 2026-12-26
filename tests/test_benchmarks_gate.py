#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""性能门禁比较逻辑的单元测试（不执行真实基准）。

``benchmarks/run.py`` 的 ``_compare`` / ``_load_baseline`` / ``_write_baseline``
只被 CI 的 benchmark job 调用，且 coverage 的 ``--source`` 不含 ``benchmarks``。
这些逻辑一旦回归（factor 被忽略、min-delta 边界写成 ``>=``、new/REGRESSED
错判、读取基线失败时静默返回空），门禁会静默失效而 CI 仍然是绿的。本文件
用纯内存数据与临时目录锁定这些语义，不依赖机器速度，也不启动真实用例。

保护的门禁规则（语义来源：``benchmarks/run.py`` 与 ``docs/BENCHMARKS.md``）：

- 基线缺失该用例、条目不是 dict、或缺 ``median_ms`` → ``new``；
- ``factor`` 默认值可被单用例覆盖；
- ``REGRESSED`` 当且仅当 ``median > baseline * factor`` **且**
  ``delta > min_delta_ms``（两处都是严格大于）；
- ``baseline_ms <= 0`` 时 ``ratio`` 为 ``None``；
- 显式传入但不可读的基线必须抛错，避免把门禁静默关掉；
- 写出的基线带 ``schema_version: 1``、``median_ms``（round 9）与 ``factor``，
  ``peak_kib`` 仅在测量成功时写入；
- 仓库基线里的用例名必须仍能在 ``benchmarks.cases.CASES`` 中找到，防止用例
  改名后基线残留旧名、新名字永远判 ``new``。
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from benchmarks.cases import (
    _LAZY_CACHED_ATTR_REPEATS,
    _SCHED_SELECT_REPEATS,
    CASES,
    _make_lazy_module_cached,
    _make_scheduler_select,
)
from benchmarks.run import (
    _compare,
    _load_baseline,
    _write_baseline,
    main,
)
from common.importer import LazyModule
from modules.sql.execute_sql import task_scheduler

BASELINE_PATH = os.path.join(REPO_ROOT, "benchmarks", "baseline.json")


class CompareMissingBaselineTest(unittest.TestCase):
    """``_compare``：基线无法覆盖该用例时必须判 ``new``，而不是当作回归。"""

    def test_missing_entry_is_new(self):
        """基线与用例集合不一致（新增用例）时不得误判 ok/REGRESSED。"""
        rows = _compare(
            [{"name": "case.a", "median_ms": 100.0}],
            {"cases": {"case.b": {"median_ms": 1.0, "factor": 3.0}}},
            3.0,
            1.0,
        )
        self.assertEqual(rows[0]["status"], "new")
        self.assertIsNone(rows[0]["baseline_ms"])
        self.assertIsNone(rows[0]["ratio"])

    def test_non_dict_entry_is_new(self):
        """基线条目被写成数字/列表等非对象时，应判 new 而不是抛错。"""
        rows = _compare(
            [{"name": "case.a", "median_ms": 100.0}],
            {"cases": {"case.a": 1.0}},
            3.0,
            1.0,
        )
        self.assertEqual(rows[0]["status"], "new")

    def test_entry_without_median_is_new(self):
        """条目缺少 median_ms（字段改名/半截写入）时判 new，不得当成 0 比较。"""
        rows = _compare(
            [{"name": "case.a", "median_ms": 100.0}],
            {"cases": {"case.a": {"factor": 3.0}}},
            3.0,
            1.0,
        )
        self.assertEqual(rows[0]["status"], "new")
        self.assertIsNone(rows[0]["ratio"])

    def test_empty_cases_is_new(self):
        """基线文件存在但 cases 为空（例如被清空）时全部判 new。"""
        rows = _compare(
            [{"name": "case.a", "median_ms": 100.0}],
            {"cases": {}},
            3.0,
            1.0,
        )
        self.assertEqual(rows[0]["status"], "new")


class CompareFactorTest(unittest.TestCase):
    """``_compare``：默认 factor 与 per-case factor 覆盖都必须真正生效。"""

    def test_default_factor_applies_when_entry_has_none(self):
        """条目未写 factor 时使用 factor_default：25ms 对 10ms、默认 2 应回归。"""
        rows = _compare(
            [{"name": "case.a", "median_ms": 25.0}],
            {"cases": {"case.a": {"median_ms": 10.0}}},
            2.0,
            1.0,
        )
        self.assertEqual(rows[0]["factor"], 2.0)
        self.assertEqual(rows[0]["status"], "REGRESSED")

    def test_per_case_factor_overrides_default(self):
        """条目自带的 factor 优先于 factor_default。

        10ms 基线，默认 2 倍阈值为 20ms，条目覆盖为 1.5 倍即 15ms；16ms
        的结果只有在覆盖生效时才会被判回归——若覆盖被忽略，门禁会放松。
        """
        rows = _compare(
            [{"name": "case.a", "median_ms": 16.0}],
            {"cases": {"case.a": {"median_ms": 10.0, "factor": 1.5}}},
            2.0,
            1.0,
        )
        self.assertEqual(rows[0]["factor"], 1.5)
        self.assertEqual(rows[0]["status"], "REGRESSED")

    def test_per_case_factor_can_relax_gate(self):
        """覆盖也可以放宽阈值：条目 factor=4 时 25ms 对 10ms 不应判回归。"""
        rows = _compare(
            [{"name": "case.a", "median_ms": 25.0}],
            {"cases": {"case.a": {"median_ms": 10.0, "factor": 4.0}}},
            2.0,
            1.0,
        )
        self.assertEqual(rows[0]["factor"], 4.0)
        self.assertEqual(rows[0]["status"], "ok")


class CompareThresholdBoundaryTest(unittest.TestCase):
    """``_compare``：倍数与增量门槛都是严格大于，边界值必须判 ok。"""

    def test_median_equal_to_factor_threshold_is_ok(self):
        """median == baseline * factor 不得判 REGRESSED（避免边界抖动误报）。"""
        rows = _compare(
            [{"name": "case.a", "median_ms": 30.0}],
            {"cases": {"case.a": {"median_ms": 10.0, "factor": 3.0}}},
            3.0,
            1.0,
        )
        self.assertEqual(rows[0]["status"], "ok")
        self.assertEqual(rows[0]["ratio"], 3.0)

    def test_delta_equal_to_min_delta_is_ok(self):
        """增量恰好等于 min_delta_ms 不得判 REGRESSED（必须是严格大于）。"""
        rows = _compare(
            [{"name": "case.a", "median_ms": 3.0}],
            {"cases": {"case.a": {"median_ms": 1.0, "factor": 2.0}}},
            2.0,
            2.0,
        )
        # 3ms > 1ms × 2 成立，但 delta == min_delta_ms，增量门槛不满足。
        self.assertEqual(rows[0]["status"], "ok")
        self.assertEqual(rows[0]["delta_ms"], 2.0)

    def test_regressed_when_both_thresholds_exceeded(self):
        """倍数与增量同时超过时判 REGRESSED，并给出正确的 ratio/delta。"""
        rows = _compare(
            [{"name": "case.a", "median_ms": 40.0}],
            {"cases": {"case.a": {"median_ms": 10.0, "factor": 3.0}}},
            3.0,
            1.0,
        )
        self.assertEqual(rows[0]["status"], "REGRESSED")
        self.assertEqual(rows[0]["ratio"], 4.0)
        self.assertEqual(rows[0]["delta_ms"], 30.0)
        self.assertEqual(rows[0]["baseline_ms"], 10.0)

    def test_exceed_factor_but_not_delta_is_ok(self):
        """超过倍数但绝对增量低于门槛时判 ok（微基准噪声保护）。"""
        rows = _compare(
            [{"name": "case.a", "median_ms": 4.0}],
            {"cases": {"case.a": {"median_ms": 1.0, "factor": 3.0}}},
            3.0,
            5.0,
        )
        # 4 > 3，但 delta 3ms 未超过 5ms 门槛。
        self.assertEqual(rows[0]["status"], "ok")

    def test_zero_baseline_yields_none_ratio(self):
        """baseline_ms = 0 时 ratio 记 None，避免除零；回归判定仍按绝对增量。"""
        rows = _compare(
            [{"name": "case.a", "median_ms": 5.0}],
            {"cases": {"case.a": {"median_ms": 0.0, "factor": 3.0}}},
            3.0,
            1.0,
        )
        self.assertIsNone(rows[0]["ratio"])
        self.assertEqual(rows[0]["status"], "REGRESSED")
        self.assertEqual(rows[0]["delta_ms"], 5.0)


class LoadBaselineTest(unittest.TestCase):
    """``_load_baseline``：空路径表示“仅报告”，显式路径失败必须抛错。"""

    def test_empty_path_returns_none(self):
        """未传 --baseline 时返回 None，main 因此跳过比对（仅报告模式）。"""
        self.assertIsNone(_load_baseline(""))

    def test_missing_path_raises_instead_of_disabling_gate(self):
        """显式传入但不可读的基线必须抛 FileNotFoundError。

        若这里静默返回 None，CI 会在基线文件丢失/路径写错时以“仅报告”
        通过，性能门禁被悄悄关掉——这正是 docstring 要防的情况。
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = os.path.join(tmpdir, "does-not-exist.json")
            with self.assertRaises(FileNotFoundError):
                _load_baseline(missing)

    def test_valid_json_returns_payload_unchanged(self):
        """合法 JSON 应原样返回（不做字段迁移或默认值填充）。"""
        payload = {
            "schema_version": 1,
            "cases": {"case.a": {"median_ms": 1.5, "factor": 2.0}},
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "baseline.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            self.assertEqual(_load_baseline(path), payload)


class WriteBaselineTest(unittest.TestCase):
    """``_write_baseline``：写出的文件必须能被 ``_compare`` 直接消费。"""

    def _sample_results(self):
        return [
            {
                "name": "case.with_peak",
                "median_ms": 12.345678901234,
                "factor": 3.0,
                "peak_kib": 24.9,
            },
            {
                "name": "case.without_peak",
                "median_ms": 2.0,
                "factor": 4.0,
                "peak_kib": None,
            },
        ]

    def test_written_baseline_schema_and_rounding(self):
        """schema_version=1；median_ms 保留 9 位；peak_kib 仅在非 None 时写入。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "nested", "baseline.json")
            _write_baseline(path, {"python": "3.12.0", "platform": "test"}, self._sample_results())
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)

        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["metadata"]["environment"]["python"], "3.12.0")
        cases = payload["cases"]
        self.assertEqual(cases["case.with_peak"]["median_ms"], 12.345678901)
        self.assertEqual(cases["case.with_peak"]["factor"], 3.0)
        self.assertEqual(cases["case.with_peak"]["peak_kib"], 24.9)
        self.assertEqual(cases["case.without_peak"]["median_ms"], 2.0)
        self.assertNotIn("peak_kib", cases["case.without_peak"])

    def test_written_baseline_round_trips_through_compare(self):
        """写出的基线喂回 ``_compare`` 后行为符合门禁语义。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "baseline.json")
            _write_baseline(path, {"python": "3.12.0"}, self._sample_results())
            baseline = _load_baseline(path)
            rows = _compare(
                [
                    {"name": "case.with_peak", "median_ms": 40.0},
                    {"name": "case.without_peak", "median_ms": 3.0},
                    {"name": "case.brand_new", "median_ms": 1.0},
                ],
                baseline,
                3.0,
                1.0,
            )

        by_name = {row["name"]: row for row in rows}
        # 12.345678901 × 3 ≈ 37.037 < 40，delta > 1ms → 回归。
        self.assertEqual(by_name["case.with_peak"]["status"], "REGRESSED")
        # 条目 factor=4：2 × 4 = 8 > 3ms，不回归。
        self.assertEqual(by_name["case.without_peak"]["status"], "ok")
        self.assertEqual(by_name["case.brand_new"]["status"], "new")

    def test_written_baseline_has_no_stale_entries(self):
        """基线只包含本次传入的用例，不会残留上一次运行的名字。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "baseline.json")
            _write_baseline(path, {}, self._sample_results())
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        self.assertEqual(
            sorted(payload["cases"]),
            ["case.with_peak", "case.without_peak"],
        )


class RepositoryBaselineTest(unittest.TestCase):
    """仓库内 ``benchmarks/baseline.json`` 与用例清单的一致性。"""

    @classmethod
    def setUpClass(cls):
        with open(BASELINE_PATH, encoding="utf-8") as handle:
            cls.payload = json.load(handle)
        cls.case_names = {case.name for case in CASES}

    def test_schema_version_and_entries(self):
        """基线必须是 schema_version=1，且每条都有 median_ms 与 factor。"""
        self.assertEqual(self.payload["schema_version"], 1)
        self.assertTrue(self.payload["cases"], "基线 cases 不应为空")
        for name, entry in self.payload["cases"].items():
            with self.subTest(name=name):
                self.assertIsInstance(entry, dict)
                self.assertIn("median_ms", entry)
                self.assertIn("factor", entry)
                self.assertGreater(float(entry["median_ms"]), 0.0)

    def test_no_stale_case_names(self):
        """基线里的名字都必须仍存在于 CASES，防止用例改名后残留旧键。

        这里不反向断言“每个 CASE 都有基线”：新增用例允许暂时判 ``new``，
        与 harness 语义一致；本测试只抓残留旧名导致的永久静默跳过。
        """
        stale = sorted(set(self.payload["cases"]) - self.case_names)
        self.assertEqual(stale, [], "基线存在已不在 CASES 中的用例名: {}".format(stale))


class SchedulerSelectCaseStabilityTest(unittest.TestCase):
    """``task_scheduler.should_run_task x3``：固定基线键、工作量不变、采样轮数足够。"""

    CASE_NAME = "task_scheduler.should_run_task x3"

    def _find_case(self):
        for case in CASES:
            if case.name == self.CASE_NAME:
                return case
        self.fail("缺少基线用例: {}".format(self.CASE_NAME))

    def test_baseline_key_and_sampling_contract(self):
        """用例名是 baseline 键不能改；加大的是采样轮数而不是单次 work 量。"""
        case = self._find_case()
        with open(BASELINE_PATH, encoding="utf-8") as handle:
            baseline = json.load(handle)
        self.assertIn(self.CASE_NAME, baseline["cases"])
        self.assertEqual(case.repeats, _SCHED_SELECT_REPEATS)
        self.assertGreaterEqual(case.repeats, 101, "采样轮数不得退回 21")
        self.assertEqual(case.runs, 2, "min-of-two 口径（runs=2）不得改变")
        self.assertEqual(case.factor, 4.0, "factor 不得改变")

    def test_single_work_keeps_three_queries_round(self):
        """单次 work() 仍是 3 轮 × 3 次 should_run_task（9 次），median 量级不变。"""
        work, cleanup = _make_scheduler_select()
        try:
            original = task_scheduler.should_run_task
            with mock.patch.object(task_scheduler, "should_run_task", wraps=original) as should:
                work()
        finally:
            if cleanup is not None:
                cleanup()
        self.assertEqual(should.call_count, 9)


class LazyModuleCachedAttrCaseStabilityTest(unittest.TestCase):
    """``lazy_module.cached_attr x1000``：固定基线键、单次 1000 次访问、采样轮数足够。"""

    CASE_NAME = "lazy_module.cached_attr x1000"

    def _find_case(self):
        for case in CASES:
            if case.name == self.CASE_NAME:
                return case
        self.fail("缺少基线用例: {}".format(self.CASE_NAME))

    def test_baseline_key_and_sampling_contract(self):
        """用例名是 baseline 键不能改；加大的是采样轮数而不是单次 work 量。"""
        case = self._find_case()
        with open(BASELINE_PATH, encoding="utf-8") as handle:
            baseline = json.load(handle)
        self.assertIn(self.CASE_NAME, baseline["cases"])
        self.assertEqual(case.repeats, _LAZY_CACHED_ATTR_REPEATS)
        self.assertGreaterEqual(case.repeats, 101, "采样轮数不得退回 21")
        self.assertEqual(case.runs, 2, "min-of-two 口径（runs=2）不得改变")
        self.assertEqual(case.factor, 3.0, "factor 不得改变")

    def test_single_work_keeps_1000_cached_attr_reads(self):
        """单次 work() 仍恰好做 1000 次缓存属性读取（工厂里首次触发加载的不计入）。"""
        work, cleanup = _make_lazy_module_cached()
        try:
            with mock.patch.object(
                LazyModule, "__getattr__", autospec=True, wraps=LazyModule.__getattr__
            ) as getattr_reads:
                work()
        finally:
            if cleanup is not None:
                cleanup()
        self.assertEqual(getattr_reads.call_count, 1000)


class MainListTest(unittest.TestCase):
    """``main(["--list"])``：只列用例，不执行任何基准或断言。"""

    def test_list_returns_zero_without_running_cases(self):
        """--list 应快速返回 0，且不触发 _run_cases/_run_checks 的副作用。"""
        output = io.StringIO()
        with (
            mock.patch("benchmarks.run._run_cases") as run_cases,
            mock.patch("benchmarks.run._run_checks") as run_checks,
            mock.patch("benchmarks.run._load_baseline") as load_baseline,
            contextlib.redirect_stdout(output),
        ):
            code = main(["--list"])

        self.assertEqual(code, 0)
        run_cases.assert_not_called()
        run_checks.assert_not_called()
        load_baseline.assert_not_called()
        printed = output.getvalue()
        for case in CASES:
            self.assertIn(case.name, printed)
