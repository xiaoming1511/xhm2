# -*- coding: utf-8 -*-
"""DPZS 共享层与两代输出的回归测试。

dpzs.py（v1/v2/v3）与 dpzs_collect.py（collect）的配置读取、输出目录解析、
输入扫描、落盘路径已收敛到 ``dpzs_common``；这里锁定收敛后的行为与格式输出，
避免后续再出现「两代各自实现、输出悄悄漂移」。

字段规格解析 / 字段格式化 / collect 端到端样例已有覆盖，直接复用：
- ``tests/test_command_catalog.py::ReportModeTest``
- ``tests/test_collect_selection.py`` / ``tests/test_collect_source_cache.py``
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

from modules.report.dpzs_data import dpzs, dpzs_common


class _TempDirTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_dpzs_")
        self.addCleanup(shutil.rmtree, self.work, True)


class ConfigLoadTest(_TempDirTest):
    """config.ini：GBK 优先、禁用插值、配置定位回退。"""

    def test_load_config_gbk_and_no_interpolation(self):
        path = os.path.join(self.work, "config.ini")
        with open(path, "wb") as handle:
            handle.write("[OUTPUT]\noutput_dir = C:\\报表\\%Y\n".encode("gbk"))
        config = dpzs_common.load_config(path)
        # % 值不得触发 configparser 插值，否则 items() 会抛异常
        self.assertEqual(dpzs_common.get_output_dir(config), "C:\\报表\\%Y")

    def test_get_output_dir_absent_section(self):
        path = os.path.join(self.work, "empty.ini")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("[PUSH]\nlocal_dir = /tmp\n")
        config = dpzs_common.load_config(path)
        self.assertEqual(dpzs_common.get_output_dir(config), "")

    def test_locate_config_prefers_given_existing_path(self):
        path = os.path.join(self.work, "config.ini")
        open(path, "w", encoding="utf-8").close()
        self.assertEqual(dpzs_common.locate_config(path), path)

    def test_locate_config_falls_back_to_module_dir(self):
        # 用假的 __file__ 把「模块目录」指向临时目录，避免往仓库里写文件
        module_file = os.path.join(self.work, "dpzs_common.py")
        open(module_file, "w", encoding="utf-8").close()
        config_in_module = os.path.join(self.work, "collect.ini")
        open(config_in_module, "w", encoding="utf-8").close()
        with mock.patch.object(dpzs_common, "__file__", module_file):
            self.assertEqual(dpzs_common.locate_config("collect.ini"), config_in_module)

    def test_locate_config_unknown_returns_input(self):
        self.assertEqual(dpzs_common.locate_config(""), "")
        self.assertEqual(dpzs_common.locate_config("no-such-file.ini"), "no-such-file.ini")


class OutputHelpersTest(_TempDirTest):
    """输出目录解析 / 落盘路径 / 输入扫描（两代共用）。"""

    def test_output_file_path_creates_dir(self):
        target_dir = os.path.join(self.work, "nested", "out")
        path = dpzs_common.output_file_path(target_dir, "a.tok")
        self.assertEqual(path, os.path.join(target_dir, "a.tok"))
        self.assertTrue(os.path.isdir(target_dir))

    def test_output_file_path_empty_dir_uses_cwd_name(self):
        self.assertEqual(dpzs_common.output_file_path("", "a.tok"), "a.tok")

    def test_scan_input_files_sorted_and_message(self):
        for name in ("b_result.txt", "a_result.txt", "ignore.csv"):
            open(os.path.join(self.work, name), "w", encoding="utf-8").close()
        files = dpzs_common.scan_input_files(self.work, "*_result.txt")
        self.assertEqual([os.path.basename(p) for p in files], ["a_result.txt", "b_result.txt"])

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(dpzs_common.scan_input_files(self.work, "*.json"), [])
        self.assertIn("未找到 *.json 文件", out.getvalue())

    def test_scan_input_files_missing_dir_message(self):
        out = io.StringIO()
        missing = os.path.join(self.work, "absent")
        with redirect_stdout(out):
            self.assertEqual(dpzs_common.scan_input_files(missing, "*.csv"), [])
        self.assertIn("源数据目录未找到", out.getvalue())


class FormatOutputTest(_TempDirTest):
    """v1 / v2 / v3 输出样例（文件名、编码、字段顺序、格式）。"""

    def _read(self, path):
        with open(path, encoding="gbk") as handle:
            return handle.read()

    def test_write_format_v1_sample(self):
        stats_city = {("cd", "QQT"): [100, 99], ("cd", "YFF"): [50, 50]}
        files = dpzs._write_format_v1(
            stats_city,
            city_map={"cd": "成都"},
            cat_map={"qqt": "家庭群组", "yff": "其他"},
            biz_name_map={"qqt": "QQT", "yff": "YFF"},
            ts_min="202612031230",
            output_dir=self.work,
        )
        names = sorted(os.path.basename(p) for p in files)
        self.assertEqual(
            names,
            [
                "bsm_dashboard_yx_dstj_202612031230.txt",
                "bsm_dashboard_yx_jtqz_ds_202612031230.txt",
            ],
        )
        self.assertEqual(
            self._read(os.path.join(self.work, "bsm_dashboard_yx_jtqz_ds_202612031230.txt")),
            "成都|家庭群组|QQT|100|99.0|202612031230\n",
        )
        self.assertEqual(
            self._read(os.path.join(self.work, "bsm_dashboard_yx_dstj_202612031230.txt")),
            "成都|其他|YFF|50|100.0|202612031230\n",
        )

    def test_write_format_v2_sample(self):
        path = dpzs._write_format_v2(
            {"家庭群组": [100, 99]},
            cat_map={"qqt": "家庭群组"},
            suffix_map={"qqt": "qqt"},
            prefix_map={"家庭群组": "JTQZ"},
            ts_min="202612031230",
            ts_long="20261203123000",
            h_name="host1",
            h_ip="10.0.0.1",
            output_dir=self.work,
        )
        self.assertEqual(os.path.basename(path), "host1_10.0.0.1_202612031230.tok")
        self.assertEqual(
            self._read(path),
            "YX*HSH*JTQZ*QQT|success_rate_table|99.00|20261203123000\n"
            "YX*HSH*JTQZ*QQT|process_volume_table|100|20261203123000\n",
        )

    def test_write_format_v3_sample(self):
        path = dpzs._write_format_v3(
            [
                {
                    "capability_code": "odchkorderinfo_echannel",
                    "chenggonglv": 99.0,
                    "success_count": 5,
                    "time_bucket_end": "20261203120000",
                }
            ],
            ts_min="202612031230",
            ts_long="20261203123000",
            h_name="host1",
            h_ip="10.0.0.1",
            output_dir=self.work,
        )
        self.assertEqual(os.path.basename(path), "host1_nk_10.0.0.1_202612031230.tok")
        # 能力编码归一化（_echannel -> 主编码）与两行指标格式保持不变
        self.assertEqual(
            self._read(path),
            "YX*HSH*odchkorderinfo|success_rate_table|99.00|20261203120000\n"
            "YX*HSH*odchkorderinfo|process_volume_table|5|20261203120000\n",
        )


class CollectReuseTest(unittest.TestCase):
    """collect 端到端样例已由现有测试覆盖，这里只校验共享层被真正复用。"""

    def test_collect_output_dir_delegates_to_common(self):
        import configparser

        from modules.report.dpzs_data import dpzs_collect

        config = configparser.ConfigParser()
        config.read_string("[OUTPUT]\noutput_dir = /tmp/out\n")
        with mock.patch.object(dpzs_collect, "_get_output_dir", return_value="shared") as shared:
            self.assertEqual(dpzs_collect._collect_output_dir(config), "shared")
        shared.assert_called_once_with(config)


if __name__ == "__main__":
    unittest.main()
