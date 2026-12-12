# -*- coding: utf-8 -*-
"""modules/monitor/gonghao 关键路径测试。

覆盖：
- 远程日志采集：时间窗下推、行字段校验、SSH 失败与并行降级；
- 解析聚合：坏行/空行/缺失字段、10 分钟窗口边界、大小写与重复计数；
- 明细与汇总：按工号写明细、非法统计行跳过、特殊规则过滤、排序；
- 历史流程：文件模式构造、find 命令、批量读取、5 步流程各失败分支；
- 主流程：空结果提前返回；文件系统边界全部使用 tempfile。

不联网：SSH/subprocess 全部 mock，不依赖本机环境。
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.monitor.gonghao import config as gonghao_config
from modules.monitor.gonghao import gonghao


def _log_line(jiekou, gonghao_value, timestamp="20261111120300"):
    """构造一行 12 字段的 mpaasEnd 日志（第 6 列接口、第 10 列工号、第 12 列时间）。"""
    fields = ["v"] * 12
    fields[5] = jiekou
    fields[9] = gonghao_value
    fields[11] = timestamp
    return "|".join(fields)


def _read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


class FetchRemoteLogsTest(unittest.TestCase):
    """fetch_remote_logs / _fetch_all_parallel：采集边界。"""

    def test_filters_window_and_malformed_lines(self):
        raw = "\n".join(
            [
                _log_line("/api/x", "A", "100"),
                "",
                _log_line("/api/x", "A", "90"),
                _log_line("/api/x", "A", "110"),
                _log_line("/api/x", "A", "111"),
                _log_line("/api/x", "A", "abc"),
                "too|few",
                "",
            ]
        )
        with mock.patch.object(gonghao, "run_remote_command", return_value=(True, raw)) as run:
            output = gonghao.fetch_remote_logs("10.0.0.1", "90", "110")

        self.assertEqual(
            output.splitlines(),
            [_log_line("/api/x", "A", "100"), _log_line("/api/x", "A", "110")],
        )
        args, kwargs = run.call_args
        self.assertEqual(args[0], "10.0.0.1")
        self.assertIn("awk -F'|'", args[1])
        self.assertIn("-v s=90 -v e=110", args[1])
        self.assertIn("$12+0 > s && $12+0 <= e", args[1])
        self.assertEqual(kwargs["user"], gonghao.DEFAULT_REMOTE_USER)
        self.assertEqual(kwargs["timeout"], gonghao.COMMAND_TIMEOUT)

    def test_ssh_failure_returns_empty_and_warns(self):
        buffer = io.StringIO()
        with (
            mock.patch.object(
                gonghao, "run_remote_command", return_value=(False, "connection refused")
            ),
            mock.patch.object(sys, "stdout", buffer),
        ):
            self.assertEqual(gonghao.fetch_remote_logs("host", "1", "2"), "")
        self.assertIn("SSH 执行失败 host=host", buffer.getvalue())

    def test_parallel_collects_each_host(self):
        with (
            mock.patch.object(gonghao, "fetch_remote_logs", side_effect=["a", "b"]),
            mock.patch("common.framework_config.get", return_value=2),
        ):
            self.assertEqual(gonghao._fetch_all_parallel(["h1", "h2"], "1", "2"), ["a", "b"])

    def test_parallel_isolates_host_exception(self):
        buffer = io.StringIO()

        def flaky(host, _start, _end):
            if host == "bad":
                raise RuntimeError("ssh boom")
            return "ok"

        with (
            mock.patch.object(gonghao, "fetch_remote_logs", side_effect=flaky),
            mock.patch("common.framework_config.get", return_value=2),
            mock.patch.object(sys, "stdout", buffer),
        ):
            result = gonghao._fetch_all_parallel(["good", "bad"], "1", "2")

        self.assertEqual(result, ["ok", ""])
        self.assertIn("采集异常: ssh boom", buffer.getvalue())

    def test_empty_hosts_returns_empty_without_ssh(self):
        with mock.patch.object(gonghao, "fetch_remote_logs") as fetch:
            self.assertEqual(gonghao._fetch_all_parallel([], "1", "2"), [])
        fetch.assert_not_called()

    def test_invalid_parallel_workers_falls_back(self):
        with (
            mock.patch.object(gonghao, "fetch_remote_logs", return_value="x"),
            mock.patch("common.framework_config.get", side_effect=TypeError("bad")),
        ):
            self.assertEqual(gonghao._fetch_all_parallel(["h1"], "1", "2"), ["x"])


class ParsingEdgeTest(unittest.TestCase):
    """行解析、计数与时间窗。"""

    def test_parsed_records_skip_blank_short_and_missing_gonghao(self):
        all_log = "\n".join(
            [
                _log_line("/api/x", "A"),
                "",
                "a|b",
                _log_line("/api/y", ""),
                _log_line("", "B"),
            ]
        )
        records = [
            (jiekou, gh) for _start, _end, jiekou, gh in gonghao._iter_parsed_records(all_log)
        ]
        self.assertEqual(records, [("/api/x", "A"), ("", "B")])

    def test_parse_and_count_ignores_missing_interface(self):
        all_log = "\n".join(
            [_log_line("/api/x", "A")] * 5
            + [_log_line("", "A")] * 3
            + [_log_line("/api/y", "B")] * 2
        )
        self.assertEqual(gonghao.parse_and_count(all_log, 4), [(5, "/api/x", "A")])

    def test_iter_line_spans_handles_trailing_newline_and_no_newline(self):
        self.assertEqual(list(gonghao._iter_line_spans("")), [])
        self.assertEqual(list(gonghao._iter_line_spans("a\nb")), [(0, 1), (2, 3)])
        self.assertEqual(list(gonghao._iter_line_spans("a\n")), [(0, 1)])
        self.assertEqual(list(gonghao._iter_lines("a\nb")), ["a", "b"])

    def test_count_lines(self):
        self.assertEqual(gonghao._count_lines(""), 0)
        self.assertEqual(gonghao._count_lines("a"), 1)
        self.assertEqual(gonghao._count_lines("a\nb"), 2)
        self.assertEqual(gonghao._count_lines("a\n\nb"), 3)

    def test_parse_minute_window_boundaries(self):
        self.assertEqual(gonghao._parse_minute_window("2026-11-11 12:03:45"), ("2026111112", 0))
        self.assertEqual(gonghao._parse_minute_window("20261111120959"), ("2026111112", 0))
        self.assertEqual(gonghao._parse_minute_window("20261111121000"), ("2026111112", 10))
        self.assertEqual(gonghao._parse_minute_window("20261111125959"), ("2026111112", 50))
        self.assertIsNone(gonghao._parse_minute_window("20261111126000"))
        self.assertIsNone(gonghao._parse_minute_window("202613111203"))
        self.assertIsNone(gonghao._parse_minute_window("short"))

    def test_parse_and_count_by_window_aggregates_and_skips_bad_rows(self):
        all_log = "\n".join(
            [_log_line("/api/x", "A", "20261111120300")] * 4
            + [_log_line("/api/y", "B", "20261111120500")] * 3
            + [_log_line("/api/z", "C", "20261111121400")] * 2
            + [_log_line("/api/w", "D", "20261111125959")] * 1
            + [_log_line("/api/x", "A", "not-a-time")]
            + [_log_line("/api/x", "", "20261111120300")]
            + [_log_line("", "A", "20261111120300")]
            + [_log_line("/api/x", "A", "")]
            + ["too|few|fields"]
            + [""]
        )
        self.assertEqual(
            gonghao.parse_and_count_by_window(all_log, 2),
            [
                (4, "/api/x", "A", "202611111200"),
                (3, "/api/y", "B", "202611111200"),
                (2, "/api/z", "C", "202611111210"),
            ],
        )


class DetailFileTest(unittest.TestCase):
    """明细文件写入与路径净化。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_gonghao_detail_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def test_safe_component_blocks_path_traversal(self):
        cleaned = gonghao._safe_component("../../etc/passwd")
        self.assertNotIn("/", cleaned)
        self.assertNotIn("..", cleaned)
        self.assertNotIn(" ", gonghao._safe_component("a b"))
        self.assertEqual(gonghao._safe_component(""), "_")

    def test_collect_line_spans_all_and_filtered(self):
        all_log = "\n".join(
            [
                "",
                "a|b",
                _log_line("/api/x", "A"),
                _log_line("/api/y", ""),
                _log_line("/api/y", "B"),
            ]
        )
        all_spans = gonghao._collect_line_spans(all_log)
        self.assertEqual(set(all_spans), {"A", "B"})
        filtered = gonghao._collect_line_spans(all_log, {"A"})
        self.assertEqual(set(filtered), {"A"})

    def test_save_anomaly_logs_writes_matching_lines_in_chunks(self):
        lines = [_log_line("/api/x", "A", str(index)) for index in range(1001)]
        lines.insert(500, _log_line("/api/x", "B", "other"))
        all_log = "\n".join(lines)
        output = os.path.join(self.work, "nested", "A", "item.txt")

        written = gonghao.save_anomaly_logs(all_log, "A", output)

        self.assertEqual(written, 1001)
        content = _read(output).splitlines()
        self.assertEqual(len(content), 1001)
        self.assertEqual(content[0], _log_line("/api/x", "A", "0"))
        self.assertEqual(content[-1], _log_line("/api/x", "A", "1000"))

    def test_multiple_targets_empty_and_missing_targets(self):
        self.assertEqual(gonghao.save_anomaly_logs_multi("", [], self.work, "p"), {})
        all_log = _log_line("/api/x", "A", "1")
        counts = gonghao.save_anomaly_logs_multi(all_log, ["A", "missing"], self.work, "p")
        self.assertEqual(counts, {"A": 1, "missing": 0})
        missing_file = os.path.join(self.work, "logs", "p", "missing", "item.txt")
        self.assertEqual(_read(missing_file), "")

    def test_save_anomaly_details_uses_supplied_spans(self):
        all_log = _log_line("/api/x", "A", "1")
        gonghao._save_anomaly_details(
            self.work,
            "p",
            [(5, "/api/x", "A")],
            all_log,
            spans=gonghao._collect_line_spans(all_log, {"A"}),
        )
        path = os.path.join(self.work, "logs", "p", "A", "item.txt")
        self.assertEqual(_read(path), all_log + "\n")

    def test_save_anomaly_details_without_spans_scans_once(self):
        all_log = "\n".join([_log_line("/api/x", "A", "1"), _log_line("/api/y", "B", "2")])
        gonghao._save_anomaly_details(self.work, "p", [(5, "/api/x", "A")], all_log)
        path = os.path.join(self.work, "logs", "p", "A", "item.txt")
        self.assertEqual(_read(path), _log_line("/api/x", "A", "1") + "\n")
        self.assertFalse(os.path.exists(os.path.join(self.work, "logs", "p", "B")))

    def test_save_anomaly_details_no_targets_writes_nothing(self):
        gonghao._save_anomaly_details(self.work, "p", [], "")
        self.assertFalse(os.path.exists(os.path.join(self.work, "logs")))


class HistoricalHelperTest(unittest.TestCase):
    """历史日志：主机、文件模式、find/批量读取。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_gonghao_hist_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def test_get_log_backup_hosts(self):
        buffer = io.StringIO()
        with (
            mock.patch("common.inventory_utils.get_raw_inventory", return_value={"raw": 1}),
            mock.patch("common.inventory_utils.expand_target_hosts", return_value=["h1", "h2"]),
            mock.patch.object(sys, "stdout", buffer),
        ):
            self.assertEqual(gonghao.get_log_backup_hosts(), ["h1", "h2"])
        self.assertIn("日志备份主机: 2 台", buffer.getvalue())

    def test_get_log_backup_hosts_empty_raises(self):
        with (
            mock.patch("common.inventory_utils.get_raw_inventory", return_value={}),
            mock.patch("common.inventory_utils.expand_target_hosts", return_value=[]),
        ):
            with self.assertRaises(ValueError) as ctx:
                gonghao.get_log_backup_hosts()
        self.assertIn("无可用主机", str(ctx.exception))

    def test_build_patterns_per_hour_for_date_range(self):
        with (
            mock.patch.object(
                gonghao_config, "LOG_BACKUP_MPAASEND_PATTERN", "/base/{date}/{hour:02d}"
            ),
            mock.patch.object(sys, "stdout", io.StringIO()),
        ):
            patterns = gonghao.build_mpaasend_file_patterns("20261111", "20261112")
        self.assertEqual(len(patterns), 48)
        self.assertEqual(patterns[0], "/base/2026-11-11/00")
        self.assertEqual(patterns[-1], "/base/2026-11-12/23")

    def test_build_patterns_invalid_date_raises(self):
        with self.assertRaises(ValueError):
            gonghao.build_mpaasend_file_patterns("2026-13-01", "20261112")

    def test_extract_date_patterns(self):
        patterns = [
            "/x/pre2026-11-11_00",
            "/x/pre2026-11-11_01",
            "/x/pre2026-11-12_00",
            "/x/no-date",
        ]
        self.assertEqual(gonghao._extract_date_patterns(patterns), ["2026-11-11", "2026-11-12"])
        self.assertEqual(gonghao._extract_date_patterns(None), [])

    def test_build_historical_find_command(self):
        with (
            mock.patch.object(gonghao_config, "LOG_BACKUP_BASE_DIR", "/base"),
            mock.patch.object(gonghao_config, "LOG_BACKUP_FILE_PREFIX", "pre"),
        ):
            self.assertEqual(
                gonghao._build_historical_find_command([]),
                'find /base -name "pre*" -type f 2>/dev/null',
            )
            self.assertEqual(
                gonghao._build_historical_find_command(["2026-11-11", "2026-11-12"]),
                'find /base \\( -name "pre*2026-11-11*" -o -name "pre*2026-11-12*" \\) '
                "-type f 2>/dev/null",
            )

    def test_read_file_batch_uses_posix_case_and_remote_user(self):
        with (
            mock.patch.object(gonghao_config, "LOG_BACKUP_USER", "wasadmin"),
            mock.patch.object(gonghao_config, "READ_BATCH_TIMEOUT", 300),
            mock.patch.object(gonghao, "run_remote_command", return_value=(True, "data")) as run,
        ):
            result = gonghao._read_file_batch("host", ["/a.log", "/b.gz"])

        self.assertEqual(result, "data")
        command = run.call_args.args[1]
        self.assertIn('case "$f" in *.gz)', command)
        self.assertIn('*) cat "$f" ;;', command)
        self.assertIn("/a.log\n/b.gz", command)
        self.assertEqual(run.call_args.kwargs, {"user": "wasadmin", "timeout": 300})

    def test_read_file_batch_failure_returns_empty(self):
        with mock.patch.object(gonghao, "run_remote_command", return_value=(False, "denied")):
            self.assertEqual(gonghao._read_file_batch("host", ["/a"]), "")

    def test_read_historical_batches_counts_lines_and_skips_empty(self):
        batches = ["a\nb", "", "c"]
        with (
            mock.patch.object(gonghao_config, "BATCH_SIZE", 1),
            mock.patch.object(gonghao, "_read_file_batch", side_effect=batches) as read,
        ):
            results, total = gonghao._read_historical_batches("host", ["f1", "f2", "f3"])
        self.assertEqual(results, ["a\nb", "c"])
        self.assertEqual(total, 3)
        self.assertEqual(read.call_count, 3)

    def test_fetch_historical_logs_success(self):
        with (
            mock.patch.object(
                gonghao, "run_remote_command", return_value=(True, "/log/a\n/log/b\n")
            ),
            mock.patch.object(gonghao, "_read_file_batch", side_effect=["line1", "line2"]) as read,
            mock.patch.object(sys, "stdout", io.StringIO()),
            mock.patch.object(gonghao_config, "FIND_TIMEOUT", 180),
            mock.patch.object(gonghao_config, "BATCH_SIZE", 1),
        ):
            output = gonghao.fetch_historical_logs("host", ["/p/2026-11-11_00"])
        self.assertEqual(output, "line1\nline2")
        self.assertEqual(read.call_count, 2)

    def test_fetch_historical_logs_find_failure(self):
        buffer = io.StringIO()
        with (
            mock.patch.object(gonghao, "run_remote_command", return_value=(False, "denied")),
            mock.patch.object(sys, "stdout", buffer),
        ):
            self.assertEqual(gonghao.fetch_historical_logs("host", []), "")
        self.assertIn("[ERROR] [host] 无法查找日志文件", buffer.getvalue())

    def test_fetch_historical_logs_no_files(self):
        buffer = io.StringIO()
        with (
            mock.patch.object(gonghao, "run_remote_command", return_value=(True, "  \n")),
            mock.patch.object(sys, "stdout", buffer),
        ):
            self.assertEqual(gonghao.fetch_historical_logs("host", []), "")
        self.assertIn("未找到任何匹配的日志文件", buffer.getvalue())

    def test_fetch_historical_logs_all_reads_failed(self):
        buffer = io.StringIO()
        with (
            mock.patch.object(gonghao, "run_remote_command", return_value=(True, "/log/a\n")),
            mock.patch.object(gonghao, "_read_file_batch", return_value=""),
            mock.patch.object(sys, "stdout", buffer),
        ):
            self.assertEqual(gonghao.fetch_historical_logs("host", []), "")
        self.assertIn("所有文件读取失败", buffer.getvalue())


class HistoricalStepTest(unittest.TestCase):
    """run_historical 的 5 步流程及失败分支。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_gonghao_steps_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def _run(self, **patchers):
        output = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(sys, "stdout", output))
            stack.enter_context(mock.patch.object(gonghao_config, "THRESHOLD", 3))
            for patcher in patchers.values():
                stack.enter_context(patcher)
            gonghao.run_historical("20261111", "20261111")
        return output.getvalue()

    def test_step_get_hosts_success_and_failure(self):
        with (
            mock.patch.object(gonghao, "get_log_backup_hosts", return_value=["h"]),
            mock.patch.object(sys, "stdout", io.StringIO()),
        ):
            self.assertEqual(gonghao._step_get_hosts(), ["h"])
        with (
            mock.patch.object(gonghao, "get_log_backup_hosts", side_effect=ValueError("no group")),
            mock.patch.object(sys, "stdout", io.StringIO()),
        ):
            self.assertIsNone(gonghao._step_get_hosts())

    def test_step_build_patterns_failure(self):
        with (
            mock.patch.object(
                gonghao, "build_mpaasend_file_patterns", side_effect=ValueError("bad date")
            ),
            mock.patch.object(sys, "stdout", io.StringIO()),
        ):
            self.assertIsNone(gonghao._step_build_patterns("20261111", "20261111"))

    def test_step_fetch_logs_partial_and_empty(self):
        with (
            mock.patch.object(gonghao, "fetch_historical_logs", side_effect=["a", ""]),
            mock.patch.object(sys, "stdout", io.StringIO()),
        ):
            self.assertEqual(gonghao._step_fetch_logs(["h1", "h2"], []), "a")
        with (
            mock.patch.object(gonghao, "fetch_historical_logs", return_value=""),
            mock.patch.object(sys, "stdout", io.StringIO()),
        ):
            self.assertIsNone(gonghao._step_fetch_logs(["h"], []))

    def test_step_analyze_failure(self):
        with (
            mock.patch.object(gonghao, "parse_and_count_by_window", side_effect=ValueError("bad")),
            mock.patch.object(sys, "stdout", io.StringIO()),
        ):
            self.assertIsNone(gonghao._step_analyze("log"))

    def test_step_write_results_filters_special_rules(self):
        results = [
            (10, "/carry/reApply", "A", "202611111200"),
            (5, "/api/x", "B", "202611111200"),
        ]
        with (
            mock.patch.object(gonghao_config, "BASE_DIR", self.work),
            mock.patch.object(sys, "stdout", io.StringIO()),
        ):
            self.assertTrue(gonghao._step_write_results(results, "20261111", "20261111"))
        output = os.path.join(self.work, "gaopin_20261111_20261111.txt")
        self.assertEqual(_read(output), "5|/api/x|B|202611111200\n")

    def test_step_write_results_oserror_returns_false(self):
        with (
            mock.patch.object(gonghao_config, "BASE_DIR", self.work),
            mock.patch("builtins.open", side_effect=OSError("disk full")),
            mock.patch.object(sys, "stdout", io.StringIO()),
        ):
            self.assertFalse(gonghao._step_write_results([(1, "/x", "A", "p")], "a", "b"))

    def test_run_stops_when_no_hosts(self):
        output = self._run(
            **{
                "hosts": mock.patch.object(gonghao, "_step_get_hosts", return_value=None),
                "patterns": mock.patch.object(gonghao, "_step_build_patterns", return_value=["p"]),
            }
        )
        self.assertNotIn("STEP 2/5", output)

    def test_run_stops_when_no_patterns(self):
        output = self._run(
            **{
                "hosts": mock.patch.object(gonghao, "_step_get_hosts", return_value=["h"]),
                "patterns": mock.patch.object(gonghao, "_step_build_patterns", return_value=None),
            }
        )
        self.assertNotIn("STEP 3/5", output)

    def test_run_stops_when_no_logs(self):
        output = self._run(
            **{
                "hosts": mock.patch.object(gonghao, "_step_get_hosts", return_value=["h"]),
                "patterns": mock.patch.object(gonghao, "_step_build_patterns", return_value=["p"]),
                "logs": mock.patch.object(gonghao, "_step_fetch_logs", return_value=None),
            }
        )
        self.assertNotIn("STEP 4/5", output)

    def test_run_reports_analysis_failure(self):
        output = self._run(
            **{
                "hosts": mock.patch.object(gonghao, "_step_get_hosts", return_value=["h"]),
                "patterns": mock.patch.object(gonghao, "_step_build_patterns", return_value=["p"]),
                "logs": mock.patch.object(gonghao, "_step_fetch_logs", return_value="log"),
                "analyze": mock.patch.object(gonghao, "_step_analyze", return_value=None),
            }
        )
        self.assertIn("日志分析失败，历史高频分析终止", output)

    def test_run_reports_no_high_frequency(self):
        output = self._run(
            **{
                "hosts": mock.patch.object(gonghao, "_step_get_hosts", return_value=["h"]),
                "patterns": mock.patch.object(gonghao, "_step_build_patterns", return_value=["p"]),
                "logs": mock.patch.object(gonghao, "_step_fetch_logs", return_value="log"),
                "analyze": mock.patch.object(gonghao, "_step_analyze", return_value=[]),
            }
        )
        self.assertIn("未发现超过阈值 3 的高频条目", output)

    def test_run_success_and_write_failure(self):
        output = self._run(
            **{
                "hosts": mock.patch.object(gonghao, "_step_get_hosts", return_value=["h"]),
                "patterns": mock.patch.object(gonghao, "_step_build_patterns", return_value=["p"]),
                "logs": mock.patch.object(gonghao, "_step_fetch_logs", return_value="log"),
                "analyze": mock.patch.object(
                    gonghao, "_step_analyze", return_value=[(3, "/x", "A", "w")]
                ),
                "write": mock.patch.object(gonghao, "_step_write_results", return_value=False),
            }
        )
        self.assertNotIn("历史高频分析完成", output)
        self.assertIn("=========================================", output)


class SummaryTest(unittest.TestCase):
    """当日汇总与主流程空结果。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_gonghao_summary_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def test_build_summary_skips_invalid_and_sorts_by_period(self):
        tongji = os.path.join(self.work, "tongji")
        os.makedirs(tongji)
        with open(os.path.join(tongji, "t1.txt"), "w", encoding="utf-8") as handle:
            handle.write(
                "5|/api/x|A|202611111200\n"
                "3|/api/y|C|202611111210\n"
                "notint|/api/z|D|202611111220\n"
                "2|/carry/reApply|B|202611111230\n"
            )
        with open(os.path.join(tongji, "t2.txt"), "wb") as handle:
            handle.write("4|/api/w|E|202611111240\n".encode("gbk"))

        buffer = io.StringIO()
        with mock.patch.object(sys, "stdout", buffer):
            gonghao._build_summary(tongji, self.work, "20261111")

        gaopin = os.path.join(self.work, "gaopin20261111.txt")
        self.assertEqual(
            _read(gaopin),
            "5|/api/x|A|202611111200\n3|/api/y|C|202611111210\n4|/api/w|E|202611111240\n",
        )
        self.assertIn("跳过非法统计行 t1.txt", buffer.getvalue())

    def test_main_returns_early_when_no_findings(self):
        class FixedNow(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 11, 12, 3, 45)

        buffer = io.StringIO()
        with (
            mock.patch.object(gonghao, "datetime", FixedNow),
            mock.patch.object(gonghao, "get_active_cluster_jar_hosts", return_value=[]),
            mock.patch.object(gonghao, "_fetch_all_parallel", return_value=[]),
            mock.patch.object(gonghao_config, "BASE_DIR", self.work),
            mock.patch.object(gonghao_config, "THRESHOLD", 4),
            mock.patch.object(sys, "stdout", buffer),
        ):
            gonghao.main()

        self.assertIn("未发现异常高频条目", buffer.getvalue())
        self.assertTrue(os.path.isdir(os.path.join(self.work, "20261111", "tongji")))


if __name__ == "__main__":
    unittest.main()
