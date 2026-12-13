#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""benchmark 运行器主流程与报告输出的单元测试（不执行真实基准）。

``tests/test_benchmarks_gate.py`` 已覆盖 ``_compare`` / ``_load_baseline`` /
``_write_baseline`` 与 ``main(["--list"])``，而 ``benchmarks/run.py`` 的格式化、
终端表格、Markdown summary、JSON 产物与 ``main`` 正常路径都没有测试；且
``benchmarks/`` 不在 coverage 的 ``--source`` 内，这些逻辑回归时 CI 的
benchmark job 只对 REGRESSED/失败断言敏感，报告内容、退出码或落盘产物可能
静默出错而 job 仍是绿的。本文件用假结果与临时目录锁定这些语义：

- ``_format_ms`` / ``_format_kib``：``None`` 显示 ``-``，避免报告出现 ``None``；
- ``_environment``：四个环境键齐全，写进 JSON/基线元数据；
- ``_parse_args``：默认阈值与各开关不被误改（门禁默认值即安全边界）；
- ``_print_checks`` / ``_print_table``：PASS/FAIL、缺比较行、``ratio=None``、
  ``peak=None`` 的显示必须可读且不误导；
- ``_summary_markdown``：环境、检查表、耗时表、基线门禁行与 report-only 文案；
- ``_write_json``：``schema_version``/``metadata``/``checks``/``cases``/
  ``comparison`` 原样落盘、父目录自动创建；
- ``main``：仅报告模式与全 ok 基线退出 0，REGRESSED 或失败断言退出 1，且
  ``--json`` / ``--summary`` / ``--write-baseline`` 产物可被下游消费。

所有用例只 mock 运行入口（``_environment`` / ``_run_checks`` / ``_run_cases`` /
``_load_baseline``），不启动真实基准、不依赖机器速度。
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

from benchmarks.run import (
    _environment,
    _format_kib,
    _format_ms,
    _parse_args,
    _print_checks,
    _print_table,
    _summary_markdown,
    _write_json,
    main,
)

FAKE_ENV = {
    "python": "3.12.0",
    "platform": "Linux-test",
    "machine": "x86_64",
    "processor": "unknown",
}


def _fake_results():
    """构造两条字段完整的假结果，形状与 ``Case.run`` 的返回值一致。

    包含 ``factor``（``_write_baseline`` 需要）与 ``peak_kib``（子进程用例为
    ``None``），避免测试依赖真实基准的执行时间。
    """
    return [
        {
            "name": "case.alpha",
            "description": "fake alpha",
            "factor": 3.0,
            "repeats": 21,
            "median_ms": 2.0,
            "mean_ms": 2.1,
            "min_ms": 1.5,
            "max_ms": 2.5,
            "stdev_ms": 0.2,
            "samples_ms": [1.5, 2.0, 2.5],
            "peak_kib": 128.5,
            "peak_kib_note": None,
        },
        {
            "name": "case.beta",
            "description": "fake beta",
            "factor": 4.0,
            "repeats": 21,
            "median_ms": 12.5,
            "mean_ms": 12.6,
            "min_ms": 12.0,
            "max_ms": 13.0,
            "stdev_ms": 0.3,
            "samples_ms": [12.0, 12.5, 13.0],
            "peak_kib": None,
            "peak_kib_note": "子进程用例：tracemalloc 仅统计父进程分配",
        },
    ]


def _fake_checks():
    """一条通过、一条失败的断言结果，用于覆盖 PASS/FAIL 两种显示。"""
    return [
        {"name": "check.cache_hit", "passed": True, "detail": "hit ratio 100%"},
        {"name": "check.append_only", "passed": False, "detail": "rewrote 2 files | fail"},
    ]


def _ok_baseline(results):
    """生成一份让所有用例都判 ``ok`` 的基线（中位数与本次结果相同）。"""
    return {
        "schema_version": 1,
        "cases": {
            result["name"]: {"median_ms": result["median_ms"], "factor": result["factor"]}
            for result in results
        },
    }


class FormatHelpersTest(unittest.TestCase):
    """格式化辅助：``None`` 必须显示为 ``-``，数值保留固定精度。"""

    def test_format_ms_none_is_dash(self):
        """缺失耗时应显示 ``-``，不能让 ``None`` 泄漏进报告表格。"""
        self.assertEqual(_format_ms(None), "-")

    def test_format_ms_value_has_six_decimals(self):
        """毫秒值保留 6 位小数，保证同一用例跨次运行列宽稳定。"""
        self.assertEqual(_format_ms(2.0), "2.000000")
        self.assertEqual(_format_ms(12.3456789), "12.345679")

    def test_format_kib_none_is_dash(self):
        """未测量的内存峰值显示 ``-``（报告值，不参与门禁）。"""
        self.assertEqual(_format_kib(None), "-")

    def test_format_kib_value_has_one_decimal(self):
        """KiB 峰值保留 1 位小数，避免报告里出现长浮点尾巴。"""
        self.assertEqual(_format_kib(128.5), "128.5")
        self.assertEqual(_format_kib(24.94), "24.9")


class EnvironmentTest(unittest.TestCase):
    """``_environment``：报告/基线元数据依赖的四个键必须齐全且非空。"""

    def test_environment_keys_present_and_non_empty(self):
        """python/platform/machine/processor 缺失会让 JSON 元数据不可比。"""
        env = _environment()
        self.assertEqual(set(env), {"python", "platform", "machine", "processor"})
        for key, value in env.items():
            with self.subTest(key=key):
                self.assertIsInstance(value, str)
                self.assertTrue(value.strip(), "{} 不应为空".format(key))

    def test_processor_falls_back_to_unknown(self):
        """processor 允许是 ``unknown``（平台未提供时不得为 None/空串）。"""
        env = _environment()
        self.assertIn("processor", env)
        self.assertTrue(env["processor"])


class ParseArgsTest(unittest.TestCase):
    """``_parse_args``：默认阈值与开关是门禁的安全边界。"""

    def test_defaults(self):
        """未传参时：无 baseline/json/summary/write-baseline，factor=3，delta=1。"""
        args = _parse_args([])
        self.assertEqual(args.baseline, "")
        self.assertEqual(args.json, "")
        self.assertEqual(args.summary, "")
        self.assertEqual(args.write_baseline, "")
        self.assertEqual(args.factor, 3.0)
        self.assertEqual(args.min_delta_ms, 1.0)
        self.assertFalse(args.list)

    def test_overrides(self):
        """显式参数必须真正覆盖默认值，否则门禁阈值会被静默忽略。"""
        args = _parse_args(["--factor", "2.5", "--min-delta-ms", "0.5", "--list"])
        self.assertEqual(args.factor, 2.5)
        self.assertEqual(args.min_delta_ms, 0.5)
        self.assertTrue(args.list)


class PrintChecksTest(unittest.TestCase):
    """``_print_checks``：PASS/FAIL 标记与失败原因必须打印到 stdout。"""

    def test_pass_and_fail_lines(self):
        """通过显示 PASS、失败显示 FAIL，并原样带出 detail 便于排障。"""
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            _print_checks(_fake_checks())
        printed = output.getvalue()
        self.assertIn("== 算法性断言（机器无关） ==", printed)
        self.assertIn("  [PASS] check.cache_hit: hit ratio 100%", printed)
        self.assertIn("  [FAIL] check.append_only: rewrote 2 files | fail", printed)


class PrintTableTest(unittest.TestCase):
    """``_print_table``：缺失比较行与 None 值不得显示成误导性的数字。"""

    def _render(self, results, comparison):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            _print_table(results, comparison)
        return output.getvalue().splitlines()

    def test_full_row_shows_ratio_and_status(self):
        """正常比较行显示 ``2.00x``、基线毫秒与 status，并带出 peak。"""
        lines = self._render(
            [_fake_results()[0]],
            [
                {
                    "name": "case.alpha",
                    "status": "ok",
                    "baseline_ms": 1.0,
                    "ratio": 2.0,
                    "delta_ms": 1.0,
                    "factor": 3.0,
                }
            ],
        )
        row = lines[-1].split()
        self.assertEqual(row[0], "case.alpha")
        self.assertEqual(row[1], "2.000000")  # median
        self.assertEqual(row[5], "128.5")  # peak(KiB)
        self.assertEqual(row[6], "1.000000")  # baseline
        self.assertEqual(row[7], "2.00x")  # ratio
        self.assertEqual(row[8], "ok")

    def test_missing_comparison_row_uses_dashes(self):
        """comparison 缺该行时 baseline/ratio/status 都是 ``-``，不误报 ok。"""
        lines = self._render([_fake_results()[0]], [])
        row = lines[-1].split()
        self.assertEqual(row[6], "-")
        self.assertEqual(row[7], "-")
        self.assertEqual(row[8], "-")

    def test_none_ratio_and_baseline_use_dashes(self):
        """``new`` 行 ratio/baseline 为 None：显示 ``-`` 但仍带 status=new。"""
        lines = self._render(
            [_fake_results()[0]],
            [
                {
                    "name": "case.alpha",
                    "status": "new",
                    "baseline_ms": None,
                    "ratio": None,
                    "delta_ms": None,
                    "factor": 3.0,
                }
            ],
        )
        row = lines[-1].split()
        self.assertEqual(row[6], "-")
        self.assertEqual(row[7], "-")
        self.assertEqual(row[8], "new")

    def test_none_peak_is_dash(self):
        """子进程用例 peak_kib=None 时显示 ``-``，不能显示 0.0 误导内存判断。"""
        lines = self._render([_fake_results()[1]], [])
        row = lines[-1].split()
        self.assertEqual(row[5], "-")


class SummaryMarkdownTest(unittest.TestCase):
    """``_summary_markdown``：job summary 的内容与门禁说明必须准确。"""

    def _render(self, baseline_path):
        return _summary_markdown(
            FAKE_ENV,
            _fake_checks(),
            _fake_results(),
            [
                {
                    "name": "case.alpha",
                    "status": "ok",
                    "baseline_ms": 1.0,
                    "ratio": 2.0,
                    "delta_ms": 1.0,
                    "factor": 3.0,
                }
            ],
            baseline_path,
            1.0,
        )

    def test_contains_environment_checks_and_timings(self):
        """summary 必须包含环境行、断言表（含 FAIL）与耗时表。"""
        markdown = self._render("benchmarks/baseline.json")
        self.assertIn("## Performance benchmark", markdown)
        self.assertIn("Environment: Python 3.12.0, Linux-test", markdown)
        self.assertIn("| Check | Result | Detail |", markdown)
        self.assertIn("| check.cache_hit | PASS | hit ratio 100% |", markdown)
        self.assertIn("| check.append_only | **FAIL** |", markdown)
        self.assertIn("### Timings", markdown)
        self.assertIn("| Case | median (ms) |", markdown)
        self.assertIn("| case.alpha | 2.000000 |", markdown)
        self.assertIn("2.00x", markdown)

    def test_baseline_gate_line(self):
        """提供基线时必须说明门禁路径与 ``delta > 1ms`` 阈值。"""
        markdown = self._render("benchmarks/baseline.json")
        self.assertIn("Baseline: `benchmarks/baseline.json`", markdown)
        self.assertIn("delta > 1ms", markdown)

    def test_report_only_wording_without_baseline(self):
        """无基线时必须明确写 report-only，读者不能误以为跑了门禁。"""
        markdown = self._render("")
        self.assertIn("Report-only run: no baseline comparison.", markdown)
        self.assertNotIn("Baseline:", markdown)

    def test_pipe_in_detail_is_escaped(self):
        """detail 里的 ``|`` 必须转义，否则 Markdown 表格列会错位。"""
        markdown = self._render("")
        self.assertIn("rewrote 2 files \\| fail", markdown)


class WriteJsonTest(unittest.TestCase):
    """``_write_json``：下游消费的完整结果 JSON 的字段与格式。"""

    def test_payload_round_trip_and_parent_creation(self):
        """父目录不存在也要创建；checks/cases/comparison 原样写入，末尾换行。"""
        checks = _fake_checks()
        results = _fake_results()
        comparison = [
            {
                "name": "case.alpha",
                "status": "ok",
                "baseline_ms": 1.0,
                "ratio": 2.0,
                "delta_ms": 1.0,
                "factor": 3.0,
            }
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "nested", "results.json")
            _write_json(path, FAKE_ENV, checks, results, comparison)
            with open(path, encoding="utf-8") as handle:
                raw = handle.read()
            payload = json.loads(raw)

        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["metadata"]["environment"], FAKE_ENV)
        self.assertTrue(payload["metadata"]["generated_at"])
        self.assertEqual(payload["checks"], checks)
        self.assertEqual(payload["cases"], results)
        self.assertEqual(payload["comparison"], comparison)
        self.assertTrue(raw.endswith("\n"), "JSON 文件应以换行结尾")


class MainTest(unittest.TestCase):
    """``main``：正常路径的退出码、提示文本与落盘产物。"""

    def _run_main(self, argv, checks=None, results=None, baseline=None, compare=None):
        """以假结果跑 ``main``，返回 (exit code, stdout)。"""
        checks = checks if checks is not None else _fake_checks()
        results = results if results is not None else _fake_results()
        output = io.StringIO()
        patches = [
            mock.patch("benchmarks.run._environment", return_value=FAKE_ENV),
            mock.patch("benchmarks.run._run_checks", return_value=checks),
            mock.patch("benchmarks.run._run_cases", return_value=results),
            mock.patch("benchmarks.run._load_baseline", return_value=baseline),
        ]
        if compare is not None:
            patches.append(mock.patch("benchmarks.run._compare", new=compare))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            with contextlib.redirect_stdout(output):
                code = main(argv)
        return code, output.getvalue()

    def test_prints_environment_header(self):
        """运行时必须在 stdout 顶部打印环境与规模，便于对照 CI 日志。"""
        code, printed = self._run_main([], checks=_fake_checks()[:1])
        self.assertEqual(code, 0)
        self.assertIn("== 环境 ==", printed)
        self.assertIn("  Python 3.12.0 / Linux-test", printed)

    def test_report_mode_without_baseline_exits_zero(self):
        """仅报告模式：不比对基线、退出 0，且不打印性能回归提示。"""
        compare = mock.Mock()
        code, printed = self._run_main([], checks=_fake_checks()[:1], compare=compare)
        self.assertEqual(code, 0)
        compare.assert_not_called()
        self.assertNotIn("性能回归", printed)
        self.assertIn("PASS", printed)

    def test_all_ok_baseline_exits_zero(self):
        """基线全部 ok 时退出 0（真实 ``_compare`` 参与，验证集成路径）。"""
        results = _fake_results()
        code, printed = self._run_main(
            ["--baseline", "b.json"],
            checks=_fake_checks()[:1],
            baseline=_ok_baseline(results),
        )
        self.assertEqual(code, 0)
        self.assertNotIn("性能回归", printed)
        self.assertNotIn("算法性断言失败", printed)

    def test_regression_exits_one_with_message(self):
        """出现 REGRESSED 必须退出 1 并打印回归提示，否则门禁形同虚设。"""
        regressed = [
            {
                "name": "case.alpha",
                "status": "REGRESSED",
                "baseline_ms": 1.0,
                "ratio": 2.0,
                "delta_ms": 1.0,
                "factor": 3.0,
            }
        ]
        code, printed = self._run_main(
            ["--baseline", "b.json"],
            checks=_fake_checks()[:1],
            baseline={"cases": {"case.alpha": {"median_ms": 1.0}}},
            compare=lambda *args, **kwargs: regressed,
        )
        self.assertEqual(code, 1)
        self.assertIn("性能回归", printed)
        self.assertIn("case.alpha", printed)

    def test_failed_check_exits_one_with_message(self):
        """断言失败必须退出 1 并点名失败断言，不能被耗时门禁掩盖。"""
        code, printed = self._run_main([], checks=_fake_checks())
        self.assertEqual(code, 1)
        self.assertIn("算法性断言失败: check.append_only", printed)

    def test_json_output_is_written(self):
        """``--json`` 落盘后可解析，且 checks/cases/comparison 与运行结果一致。"""
        results = _fake_results()
        checks = _fake_checks()[:1]  # 全通过，保证退出 0
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "nested", "results.json")
            code, _ = self._run_main(["--json", path], checks=checks, results=results)
            self.assertEqual(code, 0)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)

        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["metadata"]["environment"], FAKE_ENV)
        self.assertEqual(payload["cases"], results)
        self.assertEqual(payload["comparison"], [])

    def test_summary_output_is_written(self):
        """``--summary`` 追加写出的 Markdown 含环境、阈值与基线说明。"""
        results = _fake_results()
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "summary.md")
            code, _ = self._run_main(
                ["--summary", path, "--baseline", "benchmarks/baseline.json"],
                checks=_fake_checks()[:1],
                results=results,
                baseline=_ok_baseline(results),
            )
            self.assertEqual(code, 0)
            with open(path, encoding="utf-8") as handle:
                markdown = handle.read()

        self.assertIn("## Performance benchmark", markdown)
        self.assertIn("Python 3.12.0", markdown)
        self.assertIn("Baseline: `benchmarks/baseline.json`", markdown)
        self.assertIn("delta > 1ms", markdown)

    def test_write_baseline_output_is_written(self):
        """``--write-baseline`` 产物 schema_version=1，且可被基线比对直接消费。"""
        results = _fake_results()
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "nested", "baseline.json")
            code, _ = self._run_main(
                ["--write-baseline", path], checks=_fake_checks()[:1], results=results
            )
            self.assertEqual(code, 0)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)

        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["metadata"]["environment"], FAKE_ENV)
        self.assertEqual(sorted(payload["cases"]), ["case.alpha", "case.beta"])
        self.assertEqual(payload["cases"]["case.alpha"]["median_ms"], 2.0)
        self.assertEqual(payload["cases"]["case.alpha"]["factor"], 3.0)
        # peak_kib=None 的用例不应写入该字段。
        self.assertNotIn("peak_kib", payload["cases"]["case.beta"])


if __name__ == "__main__":
    unittest.main()
