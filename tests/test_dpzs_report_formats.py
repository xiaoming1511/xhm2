# -*- coding: utf-8 -*-
"""DPZS 报表共享层、CSV 解析与模式注册表的关键路径测试。

与 ``tests/test_dpzs_common.py``（共享层配置/落盘）和 ``tests/test_dpzs_modes.py``
（category/csv/collect 端到端逐字节契约）互补：这里只钉住它们未覆盖的细粒度分支——
前缀查询、推送配置回退、推送路由、CSV 行解析、格式写出的空数据/去重/归一化、
报表模式注册表，以及 ``dpzs.main`` 的参数分发与退出码。
"""

import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common.exceptions import XhmError
from common.push import PushManager
from modules.report.dpzs_data import dpzs, dpzs_common


class SharedHelpersTest(unittest.TestCase):
    """共享层中未由 test_dpzs_common 覆盖的分支。"""

    def test_get_prefix(self):
        self.assertEqual(dpzs_common.get_prefix("cat", {"cat": "P"}), "P")
        self.assertEqual(dpzs_common.get_prefix("cat", {}), "UNKNOWN")

    def test_framework_push_cfg(self):
        with mock.patch(
            "common.framework_config.get",
            return_value={"local_dir": "/data", "remote_host": None},
        ):
            cfg = dpzs_common._framework_push_cfg()
        self.assertEqual(cfg, {"local_dir": "/data", "remote_host": ""})

        with mock.patch("common.framework_config.get", return_value="not-dict"):
            self.assertEqual(dpzs_common._framework_push_cfg(), {})

        out = io.StringIO()
        with (
            mock.patch("common.framework_config.get", side_effect=ValueError("bad")),
            redirect_stdout(out),
        ):
            self.assertEqual(dpzs_common._framework_push_cfg(), {})
        self.assertIn("回退 config.ini", out.getvalue())


class PushRouteTest(unittest.TestCase):
    def tearDown(self):
        dpzs_common._PUSH_ROUTES.pop(".json", None)

    def test_normalize_ext(self):
        self.assertEqual(dpzs_common._normalize_ext(""), "*")
        self.assertEqual(dpzs_common._normalize_ext("*"), "*")
        self.assertEqual(dpzs_common._normalize_ext("TOK"), ".tok")
        self.assertEqual(dpzs_common._normalize_ext(".txt"), ".txt")

    def test_register_validation(self):
        with self.assertRaises(TypeError):
            dpzs_common.register_push_route(".json", None)
        with self.assertRaises(ValueError):
            dpzs_common.register_push_route(".tok", lambda mgr, path: None)
        route = dpzs_common.register_push_route(".json", lambda mgr, path: None)
        self.assertIs(dpzs_common.get_push_route("json"), route)
        self.assertIn(".json", dpzs_common.available_push_routes())

    def test_routes_dispatch(self):
        mgr = mock.Mock(spec=PushManager)
        mgr.get_channel.return_value = object()
        dpzs_common.push_report_files(mgr, ["a.tok", "b.txt"])
        self.assertEqual(mgr.push_to.call_args_list[0].args, ("local", "a.tok"))
        self.assertEqual(mgr.push_to.call_args_list[1].args, ("scp", "b.txt"))
        self.assertEqual(mgr.push_all.call_count, 0)

        mgr2 = mock.Mock(spec=PushManager)
        mgr2.get_channel.return_value = None
        out = io.StringIO()
        with redirect_stdout(out):
            dpzs_common.push_report_files(mgr2, ["c.tok"])
        self.assertIn("未配置 local 渠道", out.getvalue())

        dpzs_common.push_report_files(mgr, [])
        dpzs_common.route_report_file(mgr, "")

    def test_default_route_pushes_all(self):
        mgr = mock.Mock(spec=PushManager)
        dpzs_common.push_report_files(mgr, ["x.json"])
        mgr.push_all.assert_called_once_with("x.json")


class CsvParseTest(unittest.TestCase):
    """CSV 行解析：表头/短行、合法行、空数值、畸形行的告警与计数。"""

    def setUp(self):
        dpzs._CSV_SKIP_COUNT = 0
        self.addCleanup(setattr, dpzs, "_CSV_SKIP_COUNT", 0)

    def test_short_and_header_lines(self):
        self.assertIsNone(dpzs._parse_csv_line("a,b"))
        self.assertIsNone(dpzs._parse_csv_line("time_bucket_end,a,b,c,d,e"))

    def test_valid_line_and_decimal_rate(self):
        row = dpzs._parse_csv_line("2026-12-03 12:00:00,cap,10,9,90,1")
        self.assertEqual(
            row,
            {
                "time_bucket_end": "20261203120000",
                "capability_code": "cap",
                "total_count": 10,
                "success_count": 9,
                "chenggonglv": 90.0,
                "fail_count": 1,
                "sysfail_count": 0,
            },
        )
        decimal = dpzs._parse_csv_line('"2026-12-03 12:00:00","cap","10","9","0.99","1","2"')
        self.assertAlmostEqual(decimal["chenggonglv"], 99.0)
        self.assertEqual(decimal["sysfail_count"], 2)

    def test_empty_numeric_fields(self):
        row = dpzs._parse_csv_line("2026-12-03 12:00:00,cap,,,,")
        self.assertEqual(row["total_count"], 0)
        self.assertEqual(row["success_count"], 0)
        self.assertEqual(row["chenggonglv"], 0.0)
        self.assertEqual(row["fail_count"], 0)

    def test_malformed_line_warns_and_counts(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertIsNone(dpzs._parse_csv_line("2026-12-03 12:00:00,cap,x,9,90,1"))
        self.assertEqual(dpzs._CSV_SKIP_COUNT, 1)
        self.assertIn("CSV 行解析失败已跳过", out.getvalue())


class FormatWriterTest(unittest.TestCase):
    """v1/v2/v3 写出函数的边界：空数据、无输出目录、去重与归一化。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_dpzs_fmt_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def _read(self, path):
        with open(path, encoding="gbk") as handle:
            return handle.read()

    def test_parse_line_shapes(self):
        cat_map = {"qqt": "家庭群组"}
        stats_city, stats_category = {}, {}
        dpzs._parse_line("QQT|SUCCESS|10", cat_map, stats_city, stats_category)
        dpzs._parse_line("cd|QQT|SUCCESS|5", cat_map, stats_city, stats_category)
        dpzs._parse_line("cd|QQT|FAIL|7", cat_map, stats_city, stats_category)
        dpzs._parse_line("bad-line", cat_map, stats_city, stats_category)
        self.assertEqual(stats_category, {"家庭群组": [10, 10]})
        self.assertEqual(stats_city[("cd", "QQT")], [12, 5])

    def test_parse_line_handles_bad_counts(self):
        stats_city, stats_category = {}, {}
        dpzs._parse_line("QQT|SUCCESS|not-int", {}, {}, stats_category)
        dpzs._parse_line("cd|QQT|SUCCESS|bad", {}, stats_city, {})
        self.assertEqual(stats_category, {"其他": [0, 0]})
        self.assertEqual(stats_city[("cd", "QQT")], [0, 0])

    def test_v1_empty_returns_nothing(self):
        self.assertEqual(
            dpzs._write_format_v1({}, {}, {}, {}, "202612031230", output_dir=self.work), []
        )
        self.assertEqual(os.listdir(self.work), [])

    def test_v1_without_output_dir_uses_cwd(self):
        old = os.getcwd()
        os.chdir(self.work)
        try:
            files = dpzs._write_format_v1(
                {("cd", "QQT"): [1, 1]},
                city_map={},
                cat_map={"qqt": "家庭群组"},
                biz_name_map={},
                ts_min="202612031230",
            )
        finally:
            os.chdir(old)
        self.assertEqual(
            [os.path.basename(p) for p in files], ["bsm_dashboard_yx_jtqz_ds_202612031230.txt"]
        )

    def test_v2_skips_unknown_category_and_dedupes(self):
        path = dpzs._write_format_v2(
            {"家庭群组": [10, 8]},
            cat_map={"qqt": "家庭群组", "yff": "家庭群组", "other": "未知"},
            suffix_map={"missing": "x", "qqt": "QQT", "yff": "QQT"},
            prefix_map={"家庭群组": "JTQZ"},
            ts_min="202612031230",
            ts_long="20261203123000",
            h_name="h",
            h_ip="1.1.1.1",
            output_dir=self.work,
        )
        self.assertEqual(
            self._read(path),
            "YX*HSH*JTQZ*QQT|success_rate_table|80.00|20261203123000\n"
            "YX*HSH*JTQZ*QQT|process_volume_table|10|20261203123000\n",
        )

    def test_v3_normalizes_variants(self):
        path = dpzs._write_format_v3(
            [
                {
                    "capability_code": "mixproductorder_pre",
                    "chenggonglv": 1.5,
                    "success_count": 2,
                    "time_bucket_end": "20261203120000",
                },
                {
                    "capability_code": None,
                    "chenggonglv": 0.0,
                    "success_count": 0,
                    "time_bucket_end": "20261203120000",
                },
            ],
            ts_min="202612031230",
            ts_long="20261203123000",
            h_name="h",
            h_ip="1.1.1.1",
            output_dir=self.work,
        )
        self.assertIn("YX*HSH*mixorderchkinfo|success_rate_table|1.50|", self._read(path))
        self.assertIn("YX*HSH*None|process_volume_table|0|", self._read(path))


class ReportModeRegistryTest(unittest.TestCase):
    def tearDown(self):
        dpzs._REPORT_MODES.pop("custom", None)

    def test_register_validation_and_run(self):
        with self.assertRaises(TypeError):
            dpzs.register_report_mode("x", None)
        with self.assertRaises(ValueError):
            dpzs.register_report_mode("", lambda a, c: None)
        with self.assertRaises(ValueError):
            dpzs.register_report_mode("csv", lambda a, c: None)
        called = []
        dpzs.register_report_mode("custom", lambda args, cfg: called.append((args, cfg)))
        self.assertIn("custom", dpzs.available_report_modes())
        dpzs.run_report_mode("CUSTOM", "a", "c")
        self.assertEqual(called, [("a", "c")])
        with self.assertRaises(XhmError):
            dpzs.run_report_mode("missing", None, "")


class MainDispatchTest(unittest.TestCase):
    """dpzs.main：默认/显式模式、collect/csv 标志、退出码与业务异常。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_dpzs_main_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def _run(self, argv, output_result=0):
        formatter = mock.Mock(output_result=mock.Mock(return_value=output_result))
        with (
            mock.patch.object(sys, "argv", ["dpzs", "--src-dir", self.work, *argv]),
            mock.patch("common.output.create_formatter", return_value=formatter),
            mock.patch.object(dpzs, "run_report_mode") as run,
        ):
            with self.assertRaises(SystemExit) as ctx:
                dpzs.main()
        return ctx.exception.code, run, formatter

    def test_default_category(self):
        code, run, _ = self._run([])
        self.assertEqual(code, 0)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], "category")

    def test_explicit_mode(self):
        code, run, _ = self._run(["--mode", "csv", "--config", "c.ini"])
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.args[0], "csv")

    def test_collect_and_csv_flags(self):
        _code, run, _ = self._run(["--collect", "--config", "c.ini"])
        self.assertEqual(run.call_args.args[0], "collect")
        _code, run, _ = self._run(["--csv", "--config", "c.ini"])
        self.assertEqual(run.call_args.args[0], "csv")

    def test_nonzero_output_result_becomes_exit_code(self):
        code, _run, _formatter = self._run(["--mode", "csv", "--config", "c.ini"], output_result=2)
        self.assertEqual(code, 2)

    def test_business_error_exits_2(self):
        with (
            mock.patch.object(sys, "argv", ["dpzs", "--src-dir", self.work, "--config", "c.ini"]),
            mock.patch("common.output.create_formatter", return_value=mock.Mock()),
            mock.patch.object(dpzs, "run_report_mode", side_effect=XhmError("bad input")),
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as ctx:
                dpzs.main()
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
