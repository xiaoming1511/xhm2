# -*- coding: utf-8 -*-
"""gonghao 实时/历史管线的单次扫描重构回归测试。

覆盖：
- 实时模式：计数结果、tongji/gaopin 汇总文件、按工号明细文件内容；
- 历史模式：按 10 分钟窗口聚合后的汇总文件内容；
- 新的单次扫描结果与旧 ``parse_and_count`` 完全一致。
"""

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
    with open(path, encoding=gonghao.get_output_encoding()) as handle:
        return handle.read()


class _FixedNow(datetime):
    """固定时钟：让 period/today/时间范围可断言。"""

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 11, 11, 12, 3, 45)


class RealtimePipelineTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_gonghao_rt_")
        self.addCleanup(shutil.rmtree, self.work, True)

        lines = []
        # 工号 A：/api/x 5 次（超阈值）、/api/y 2 次，另有一行接口缺失
        lines.extend(_log_line("/api/x", "A") for _ in range(5))
        lines.extend(_log_line("/api/y", "A") for _ in range(2))
        lines.append(_log_line("", "A"))
        # 工号 B：/api/x 3 次（低于阈值 4），不应产出目录
        lines.extend(_log_line("/api/x", "B") for _ in range(3))
        # 工号 C：/api/z 恰好 4 次，等于阈值
        lines.extend(_log_line("/api/z", "C") for _ in range(4))
        # 格式不完整的行应被忽略
        lines.append("too|few|fields")
        lines.append("")
        self.all_log = "\n".join(lines)
        self.a_lines = [line for line in lines if line and line.split("|")[9:10] == ["A"]]

    def _run_main(self):
        with (
            mock.patch.object(gonghao, "datetime", _FixedNow),
            mock.patch.object(gonghao, "get_active_cluster_jar_hosts", return_value=["10.0.0.1"]),
            mock.patch.object(gonghao, "_fetch_all_parallel", return_value=[self.all_log]),
            mock.patch.object(gonghao_config, "BASE_DIR", self.work),
            mock.patch.object(gonghao_config, "THRESHOLD", 4),
            mock.patch.object(gonghao, "safe_print"),
        ):
            gonghao.main()

    def test_counts_summary_and_detail_files(self):
        self._run_main()

        period = "202611111203"
        day_dir = os.path.join(self.work, "20261111")
        tongji = os.path.join(day_dir, "tongji", "{}.txt".format(period))
        gaopin = os.path.join(day_dir, "gaopin20261111.txt")
        self.assertEqual(
            _read(tongji),
            "5|/api/x|A|{0}\n4|/api/z|C|{0}\n".format(period),
        )
        self.assertEqual(_read(gaopin), "5|/api/x|A|{0}\n4|/api/z|C|{0}\n".format(period))

        # 明细文件保留该工号的全部原始行（含接口缺失/非异常接口的行），按日志顺序
        detail_a = os.path.join(day_dir, "logs", period, "A", "item.txt")
        self.assertEqual(_read(detail_a), "".join(line + "\n" for line in self.a_lines))
        detail_c = os.path.join(day_dir, "logs", period, "C", "item.txt")
        self.assertEqual(_read(detail_c).count("\n"), 4)
        self.assertFalse(os.path.exists(os.path.join(day_dir, "logs", period, "B")))

    def test_analyze_matches_legacy_counting(self):
        results, spans = gonghao.analyze_realtime_logs(self.all_log, 4)
        self.assertEqual(results, gonghao.parse_and_count(self.all_log, 4))
        self.assertEqual(set(spans), {"A", "C"})
        # 偏移回取的行与原文逐行一致
        rebuilt = []
        for pos in range(0, len(spans["A"]), 2):
            rebuilt.append(self.all_log[spans["A"][pos] : spans["A"][pos + 1]])
        self.assertEqual(rebuilt, self.a_lines)


class HistoricalPipelineTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_gonghao_his_")
        self.addCleanup(shutil.rmtree, self.work, True)

        lines = []
        lines.extend(_log_line("/api/x", "A", "20261111120300") for _ in range(4))
        lines.extend(_log_line("/api/z", "B", "20261111120500") for _ in range(3))
        lines.extend(_log_line("/api/x", "A", "20261111121400") for _ in range(3))
        lines.extend(_log_line("/api/y", "C", "20261111120600") for _ in range(2))
        lines.append(_log_line("/api/x", "A", "not-a-timestamp"))
        self.all_log = "\n".join(lines)

    def test_windowed_summary_file(self):
        with (
            mock.patch.object(gonghao, "get_log_backup_hosts", return_value=["backup1"]),
            mock.patch.object(
                gonghao, "build_mpaasend_file_patterns", return_value=["/dummy/pattern"]
            ),
            mock.patch.object(gonghao, "fetch_historical_logs", return_value=self.all_log),
            mock.patch.object(gonghao_config, "BASE_DIR", self.work),
            mock.patch.object(gonghao_config, "THRESHOLD", 3),
            mock.patch.object(gonghao, "safe_print"),
        ):
            gonghao.run_historical("20261111", "20261111")

        output = os.path.join(self.work, "gaopin_20261111_20261111.txt")
        self.assertEqual(
            _read(output),
            "4|/api/x|A|202611111200\n3|/api/z|B|202611111200\n3|/api/x|A|202611111210\n",
        )

    def test_by_window_matches_direct_parse(self):
        expected = gonghao.parse_and_count_by_window(self.all_log, 3)
        self.assertEqual(
            expected,
            [
                (4, "/api/x", "A", "202611111200"),
                (3, "/api/z", "B", "202611111200"),
                (3, "/api/x", "A", "202611111210"),
            ],
        )


class MultiScanContractTest(unittest.TestCase):
    """save_anomaly_logs_multi 公开契约：目标工号各自成文件，行内容不变。"""

    def test_many_targets_single_scan_output(self):
        work = tempfile.mkdtemp(prefix="xhm_test_gonghao_multi_")
        self.addCleanup(shutil.rmtree, work, True)
        targets = ["g%03d" % i for i in range(300)]
        lines = []
        for index, target in enumerate(targets):
            lines.append(_log_line("/api/x", target, str(index)))
        # 每个工号两行，验证行序与计数
        for index, target in enumerate(targets):
            lines.append(_log_line("/api/x", target, str(index)))
        all_log = "\n".join(lines)

        counts = gonghao.save_anomaly_logs_multi(all_log, targets, os.path.join(work, "out"), "p")
        self.assertEqual(set(counts), set(targets))
        self.assertTrue(all(value == 2 for value in counts.values()))
        written = _read(os.path.join(work, "out", "logs", "p", "g007", "item.txt"))
        self.assertEqual(written.splitlines(), [lines[7], lines[300 + 7]])


if __name__ == "__main__":
    unittest.main()
