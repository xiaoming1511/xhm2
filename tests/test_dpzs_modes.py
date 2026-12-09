# -*- coding: utf-8 -*-
"""DPZS 各运行模式的特征测试（category / csv / collect）。

目标：把 v1/v2/v3 与 collect 两代实现的对外契约锁定成可执行基线——
输入扫描、字段解析、输出文件名、编码、列顺序与分隔符、推送清单、错误分支，
而不是只断言「函数被调用过」。重构（收敛到 dpzs_common）后这些断言必须
逐字节保持不变。
"""

import argparse
import contextlib
import datetime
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
from modules.report.dpzs_data import dpzs, dpzs_collect

_FIXED = datetime.datetime(2026, 12, 8, 10, 0, 0)
_HOST = ("golden-host", "10.0.0.9")


class _FixedDatetime(datetime.datetime):
    """把 ``datetime.datetime.now()`` 固定到 2026-12-08 10:00。"""

    @classmethod
    def now(cls, tz=None):
        return _FIXED


@contextlib.contextmanager
def _fixed_env():
    """固定时间/主机并拦截推送，返回被推送文件列表。"""
    pushed = []

    def _record(_mgr, files):
        pushed.extend(files)

    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch("datetime.datetime", _FixedDatetime))
        for module in (dpzs, dpzs_collect):
            stack.enter_context(mock.patch.object(module, "get_host_info", return_value=_HOST))
            stack.enter_context(
                mock.patch.object(module, "_push_report_files", side_effect=_record)
            )
        yield pushed


class _TempDirTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_dpzs_modes_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.out = os.path.join(self.work, "out")

    def _write(self, rel_path, text, encoding="utf-8"):
        path = os.path.join(self.work, rel_path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding=encoding, newline="\n") as handle:
            handle.write(text)
        return path

    def _config(self, extra=""):
        """写一份 GBK config.ini（生产配置文件即 GBK 口径）。"""
        content = (
            "[OUTPUT]\n"
            "output_dir = {out}\n"
            "[CITY_MAP]\n"
            "CD = 成都\n"
            "SZ = 深圳\n"
            "[CAT_MAP]\n"
            "QQT = 家庭群组\n"
            "YFF = 其他\n"
            "[PREFIX_MAP]\n"
            "家庭群组 = JTQZ01\n"
            "其他 = QTTJ01\n"
            "[BIZ_NAME_MAP]\n"
            "QQT = 家庭群组业务\n"
            "YFF = 其他业务\n"
            "[SUFFIX_MAP]\n"
            "QQT = QQT\n"
            "YFF = YFF\n"
            "ZZZ = UNK\n"
            "[PUSH]\n"
            "{extra}"
        ).format(out=self.out, extra=extra)
        return self._write("config.ini", content, encoding="gbk")

    def _read_gbk(self, name):
        with open(os.path.join(self.out, name), encoding="gbk") as handle:
            return handle.read()

    def _out_files(self):
        if not os.path.isdir(self.out):
            return []
        return sorted(os.listdir(self.out))


class CategoryModeTest(_TempDirTest):
    """category 模式：*_result.txt → v1 地市明细 + v2 大类指标。"""

    def _prepare(self):
        self._write(
            "src/a_result.txt",
            "QQT|SUCCESS|100\nQQT|FAIL|20\nYFF|SUCCESS|50\nZZZ|SUCCESS|7\n",
        )
        self._write(
            "src/b_result.txt", "CD|QQT|SUCCESS|40\nCD|QQT|FAIL|10\nSZ|YFF|SUCCESS|extra|30\n"
        )

    def test_generates_v1_and_v2_with_exact_format(self):
        self._prepare()
        config = self._config()
        with _fixed_env() as pushed:
            buf = io.StringIO()
            with redirect_stdout(buf):
                dpzs.process_data_by_category_summary(os.path.join(self.work, "src"), config)

        self.assertIn("地市明细 2 条，大类汇总 2 条", buf.getvalue())
        self.assertEqual(
            self._out_files(),
            [
                "bsm_dashboard_yx_dstj_202612081000.txt",
                "bsm_dashboard_yx_jtqz_ds_202612081000.txt",
                "golden-host_10.0.0.9_202612081000.tok",
            ],
        )
        # v1：字段顺序 city|cat|biz|total|rate|ts，GBK 编码，家庭群组分流
        self.assertEqual(
            self._read_gbk("bsm_dashboard_yx_jtqz_ds_202612081000.txt"),
            "成都|家庭群组|家庭群组业务|50|80.0|202612081000\n",
        )
        self.assertEqual(
            self._read_gbk("bsm_dashboard_yx_dstj_202612081000.txt"),
            "深圳|其他|其他业务|30|100.0|202612081000\n",
        )
        # v2：同一大类共用汇总；未知业务归入「其他」并用 UNKNOWN 前缀
        self.assertEqual(
            self._read_gbk("golden-host_10.0.0.9_202612081000.tok"),
            "YX*HSH*JTQZ01*QQT|success_rate_table|83.33|20261208100000\n"
            "YX*HSH*JTQZ01*QQT|process_volume_table|120|20261208100000\n"
            "YX*HSH*QTTJ01*YFF|success_rate_table|100.00|20261208100000\n"
            "YX*HSH*QTTJ01*YFF|process_volume_table|57|20261208100000\n"
            "YX*HSH*QTTJ01*UNK|success_rate_table|100.00|20261208100000\n"
            "YX*HSH*QTTJ01*UNK|process_volume_table|57|20261208100000\n",
        )
        self.assertEqual(
            [os.path.basename(path) for path in pushed],
            [
                "bsm_dashboard_yx_jtqz_ds_202612081000.txt",
                "bsm_dashboard_yx_dstj_202612081000.txt",
                "golden-host_10.0.0.9_202612081000.tok",
            ],
        )

    def test_only_city_rows_skips_v2_but_pushes_v1(self):
        self._write("src/only_city_result.txt", "CD|QQT|SUCCESS|40\n")
        config = self._config()
        with _fixed_env() as pushed:
            buf = io.StringIO()
            with redirect_stdout(buf):
                dpzs.process_data_by_category_summary(os.path.join(self.work, "src"), config)

        self.assertIn("大类汇总为空", buf.getvalue())
        self.assertEqual(self._out_files(), ["bsm_dashboard_yx_jtqz_ds_202612081000.txt"])
        self.assertEqual(
            [os.path.basename(path) for path in pushed],
            ["bsm_dashboard_yx_jtqz_ds_202612081000.txt"],
        )

    def test_unparseable_rows_raise_instead_of_pushing_nothing(self):
        self._write("src/bad_result.txt", "QQT|SUCCESS\n")
        config = self._config()
        with _fixed_env():
            with self.assertRaises(XhmError) as ctx:
                dpzs.process_data_by_category_summary(os.path.join(self.work, "src"), config)
        self.assertIn("未生成任何报表文件", str(ctx.exception))
        self.assertEqual(self._out_files(), [])

    def test_missing_input_dir_raises(self):
        config = self._config()
        with self.assertRaises(XhmError) as ctx:
            dpzs.process_data_by_category_summary(os.path.join(self.work, "absent"), config)
        self.assertIn("没有 *_result.txt", str(ctx.exception))


class CsvModeTest(_TempDirTest):
    """csv 模式：直接按列提取字段生成 v3 指标文件。"""

    CSV = (
        "time_bucket_end,capability_code,total_count,success_count,chenggonglv,fail_count,sysfail_count\n"
        '"2026-12-08 10:00:00","odchkorderinfo_echannel",100,99,0.99,1,0\n'
        "2026-12-08 10:05:00,mixproductorder_pre,50,45,90.0,5,0\n"
        "badrow\n"
        '"2026-12-08 10:20:00",badcode,10,x,0.5,0\n'
        "2026/12/08 10:10:00,realUsrAreaInfo,20,20,100,0\n"
    )

    def test_generates_v3_with_normalized_codes(self):
        self._write("csv/report.csv", self.CSV)
        config = self._config()
        with _fixed_env() as pushed:
            buf = io.StringIO()
            with redirect_stdout(buf):
                dpzs.process_data_by_csv(os.path.join(self.work, "csv"), config)

        # 畸形行计入跳过数并告警，但其余行照常输出
        self.assertIn("跳过畸形行 1 行", buf.getvalue())
        self.assertIn("警告：CSV 行解析失败已跳过", buf.getvalue())
        self.assertEqual(self._out_files(), ["golden-host_nk_10.0.0.9_202612081000.tok"])
        self.assertEqual(
            self._read_gbk("golden-host_nk_10.0.0.9_202612081000.tok"),
            "YX*HSH*odchkorderinfo|success_rate_table|99.00|20261208100000\n"
            "YX*HSH*odchkorderinfo|process_volume_table|99|20261208100000\n"
            "YX*HSH*mixorderchkinfo|success_rate_table|90.00|20261208100500\n"
            "YX*HSH*mixorderchkinfo|process_volume_table|45|20261208100500\n"
            "YX*HSH*realUsrAreaInfo|success_rate_table|100.00|20261208101000\n"
            "YX*HSH*realUsrAreaInfo|process_volume_table|20|20261208101000\n",
        )
        self.assertEqual(
            [os.path.basename(path) for path in pushed],
            ["golden-host_nk_10.0.0.9_202612081000.tok"],
        )

    def test_no_csv_raises(self):
        os.makedirs(os.path.join(self.work, "empty"))
        config = self._config()
        with self.assertRaises(XhmError) as ctx:
            dpzs.process_data_by_csv(os.path.join(self.work, "empty"), config)
        self.assertIn("没有 *.csv", str(ctx.exception))

    def test_only_invalid_rows_raise(self):
        self._write(
            "csv/bad.csv",
            "time_bucket_end,capability_code,total_count,success_count,chenggonglv,fail_count\n"
            "x,y,z,1,2,3\n",
        )
        config = self._config()
        with _fixed_env():
            with self.assertRaises(XhmError) as ctx:
                dpzs.process_data_by_csv(os.path.join(self.work, "csv"), config)
        self.assertIn("未解析出任何有效记录", str(ctx.exception))
        self.assertEqual(self._out_files(), [])


class CollectModeTest(_TempDirTest):
    """collect 模式：collect.ini 任务 → 每任务一个 tok 文件。"""

    SRC = "app1,42,20261203120000\napp2,7,20261203120100\n"

    def _args(self, **overrides):
        values = {
            "collect_config": os.path.join(self.work, "collect.ini"),
            "profile": None,
            "list_profiles": False,
            "no_push": False,
            "src_file": None,
            "sep": None,
            "prefix": None,
            "key_field": None,
            "time_field": None,
            "fields": None,
        }
        values.update(overrides)
        return argparse.Namespace(**values)

    def _prepare(self):
        src = self._write("src.csv", self.SRC)
        collect_ini = (
            "[COLLECT]\n"
            "enabled = a,b\n"
            "[DEFAULT]\n"
            "separator = ,\n"
            "prefix = YX*HSH*\n"
            "key_field = 1\n"
            "time_field = 3\n"
            "[a]\n"
            "file = {src}\n"
            "fields = 2:success_rate_table:float2,2:process_volume_table:int\n"
            "[a:rename]\n"
            "app1 = app_one\n"
            "[b]\n"
            "file = {src}\n"
            "fields = 2:metric:int\n"
            "filename = fixed_{{ts}}.tok\n"
        ).format(src=src)
        self._write("collect.ini", collect_ini)
        return self._config()

    def test_two_jobs_end_to_end(self):
        config = self._prepare()
        with _fixed_env() as pushed:
            buf = io.StringIO()
            with redirect_stdout(buf):
                dpzs_collect.process_data_by_collect(self._args(), config)

        self.assertIn("任务 a,b / 2 个文件 / 6 行", buf.getvalue())
        self.assertEqual(
            self._out_files(),
            ["fixed_202612081000.tok", "golden-host_10.0.0.9_202612081000.tok"],
        )
        self.assertEqual(
            self._read_gbk("golden-host_10.0.0.9_202612081000.tok"),
            "YX*HSH*app_one|success_rate_table|42.00|20261203120000\n"
            "YX*HSH*app_one|process_volume_table|42|20261203120000\n"
            "YX*HSH*app2|success_rate_table|7.00|20261203120100\n"
            "YX*HSH*app2|process_volume_table|7|20261203120100\n",
        )
        self.assertEqual(
            self._read_gbk("fixed_202612081000.tok"),
            "YX*HSH*app1|metric|42|20261203120000\nYX*HSH*app2|metric|7|20261203120100\n",
        )
        self.assertEqual(
            [os.path.basename(path) for path in pushed],
            ["golden-host_10.0.0.9_202612081000.tok", "fixed_202612081000.tok"],
        )

    def test_list_profiles_prints_and_skips_push(self):
        config = self._prepare()
        with _fixed_env() as pushed:
            buf = io.StringIO()
            with redirect_stdout(buf):
                dpzs_collect.process_data_by_collect(self._args(list_profiles=True), config)
        self.assertIn("- a", buf.getvalue())
        self.assertIn("fields=2:success_rate_table", buf.getvalue())
        self.assertEqual(pushed, [])

    def test_no_push_skips_push(self):
        config = self._prepare()
        with _fixed_env() as pushed:
            buf = io.StringIO()
            with redirect_stdout(buf):
                dpzs_collect.process_data_by_collect(self._args(no_push=True), config)
        self.assertIn("--no-push：跳过推送", buf.getvalue())
        self.assertEqual(pushed, [])

    def test_config_without_jobs_raises(self):
        self._write("collect.ini", "[COLLECT]\nenabled = a\n")
        config = self._config()
        with self.assertRaises(XhmError) as ctx:
            dpzs_collect.process_data_by_collect(self._args(), config)
        self.assertIn("没有任何任务段", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
