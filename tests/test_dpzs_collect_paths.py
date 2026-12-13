# -*- coding: utf-8 -*-
"""DPZS collect 模式关键路径测试。

覆盖字段规格/值类型注册表、时间解析、任务设置合并、行构造的数据异常、
文件名模板、输出失败转换、源文件缓存，以及 process_data_by_collect 的
端到端生成/推送/报错契约。文件系统用临时目录，推送 mock。
"""

import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common.exceptions import ValidationError
from modules.report.dpzs_data import config as dpzs_config
from modules.report.dpzs_data import dpzs_collect as collect


class ValueTypeTest(unittest.TestCase):
    def tearDown(self):
        collect._COLLECT_VALUE_TYPES.pop("bogus_type", None)

    def test_fmt_helpers(self):
        self.assertEqual(collect._fmt_int("42"), "42")
        self.assertEqual(collect._fmt_int("3.9"), "3")
        self.assertEqual(collect._fmt_float2("3.14159"), "3.14")

    def test_register_value_type(self):
        with self.assertRaises(TypeError):
            collect.register_collect_value_type("x", None)
        with self.assertRaises(ValueError):
            collect.register_collect_value_type("", lambda raw: raw)
        with self.assertRaises(ValueError):
            collect.register_collect_value_type("int", lambda raw: raw)
        collect.register_collect_value_type("bogus_type", lambda raw: raw.upper())
        self.assertIn("bogus_type", collect.available_collect_value_types())

    def test_parse_field_spec(self):
        self.assertIsNone(collect._parse_field_spec(""))
        self.assertIsNone(collect._parse_field_spec("abc"))
        self.assertIsNone(collect._parse_field_spec("0:x"))
        self.assertIsNone(collect._parse_field_spec("-1:x"))
        self.assertIsNone(collect._parse_field_spec("2:"))
        self.assertEqual(collect._parse_field_spec("2:name"), (2, "name", "int"))
        self.assertEqual(collect._parse_field_spec("3:rate:FLOAT2"), (3, "rate", "float2"))
        with self.assertWarns(UserWarning):
            self.assertEqual(collect._parse_field_spec("4:raw:unknown-type"), (4, "raw", "raw"))

    def test_format_field_value(self):
        self.assertEqual(collect._format_field_value(' "5" ', "int"), "5")
        self.assertEqual(collect._format_field_value("1.5", "float2"), "1.50")
        self.assertEqual(collect._format_field_value("keep", "raw"), "keep")
        with self.assertWarns(UserWarning):
            self.assertEqual(collect._format_field_value("x", "not-registered"), "x")

    def test_parse_field_time(self):
        self.assertIsNone(collect._parse_field_time(""))
        self.assertEqual(collect._parse_field_time("20261203120000"), "20261203120000")
        self.assertEqual(collect._parse_field_time("2026-12-03 12:00:00"), "20261203120000")
        self.assertEqual(collect._parse_field_time("2026/12/03 12:00"), "20261203120000")
        self.assertEqual(collect._parse_field_time("2026-12-03"), "20261203000000")
        self.assertIsNone(collect._parse_field_time("not-a-time"))


class CollectSettingsTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_collect_cfg_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def test_collect_config_path(self):
        args = SimpleNamespace(collect_config="/cli/collect.ini")
        self.assertEqual(collect._collect_config_path(args), "/cli/collect.ini")
        with mock.patch.dict(dpzs_config.__dict__, {"COLLECT": {"config_ini": "cfg.ini"}}):
            self.assertEqual(
                collect._collect_config_path(SimpleNamespace(collect_config=None)), "cfg.ini"
            )
        with mock.patch.dict(dpzs_config.__dict__, {"COLLECT": {}}):
            self.assertEqual(
                collect._collect_config_path(SimpleNamespace(collect_config=None)),
                collect._COLLECT_DEFAULT_INI,
            )
        # COLLECT 非字典（异常配置形态）时不能调用 .get，直接回落内置默认路径。
        with mock.patch.dict(dpzs_config.__dict__, {"COLLECT": ["not", "a", "dict"]}):
            self.assertEqual(
                collect._collect_config_path(SimpleNamespace(collect_config=None)),
                collect._COLLECT_DEFAULT_INI,
            )

    def test_locate_collect_file(self):
        path = os.path.join(self.work, "collect.ini")
        open(path, "w", encoding="utf-8").close()
        self.assertEqual(collect._collect_locate_file(path), path)
        self.assertIsNone(collect._collect_locate_file(os.path.join(self.work, "no.ini")))

    def test_merged_settings_defaults_and_overrides(self):
        cfg = collect._merged_job_settings(
            {"key_field": "3", "time_field": "4", "fields": "5:a:int, 6:b :float2"},
            {"prefix": "P*"},
        )
        self.assertEqual(cfg["key_field"], 3)
        self.assertEqual(cfg["time_field"], 4)
        self.assertEqual(cfg["prefix"], "P*")
        self.assertEqual(cfg["separator"], ",")
        self.assertEqual(cfg["specs_raw"], ["5:a:int", "6:b :float2"])
        self.assertFalse(cfg["strict_value"])

        invalid = collect._merged_job_settings({"key_field": "x", "time_field": "y"}, {})
        self.assertEqual((invalid["key_field"], invalid["time_field"]), (2, 1))

        self.assertTrue(collect._merged_job_settings({}, {"strict_value": "YES"})["strict_value"])
        self.assertEqual(collect._merged_job_settings({"separator": ""}, {})["separator"], ",")

    def test_merged_settings_empty_stringified_separator_falls_back(self):
        """非字符串覆盖值 str() 后为空时，分隔符仍回退逗号（防 split("") 崩溃）。"""

        class _EmptyStr:
            def __str__(self):
                return ""

        cfg = collect._merged_job_settings({}, {"separator": _EmptyStr()})
        self.assertEqual(cfg["separator"], ",")

    def test_merged_settings_rejects_non_positive_fields(self):
        with self.assertRaises(ValidationError):
            collect._merged_job_settings({"key_field": "0"}, {})
        with self.assertRaises(ValidationError):
            collect._merged_job_settings({"time_field": "-1"}, {})

    def test_cli_overrides(self):
        args = SimpleNamespace(
            src_file="/src", sep="|", prefix=None, key_field=2, time_field=None, fields="1:a"
        )
        self.assertEqual(
            collect._collect_cli_overrides(args),
            {"file": "/src", "separator": "|", "key_field": 2, "fields": "1:a"},
        )

    def test_parse_specs_warns_invalid(self):
        buffer = []
        with mock.patch.object(collect, "safe_print", side_effect=buffer.append):
            specs = collect._parse_specs(["2:a:int", "bad"])
        self.assertEqual(specs, [(2, "a", "int")])
        self.assertTrue(any("忽略非法字段规格" in item for item in buffer))

    def test_load_collect_profiles_collect_override(self):
        path = os.path.join(self.work, "collect.ini")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(
                "[COLLECT]\n"
                "filename = from_collect.tok\n"
                "[DEFAULT]\n"
                "filename = from_default.tok\n"
                "prefix = P\n"
                "[a]\n"
                "fields = 1:x\n"
            )
        cfg, jobs, _renames = collect._load_collect_profiles(path)
        self.assertEqual(cfg["filename"], "from_collect.tok")
        self.assertEqual(jobs["a"]["prefix"], "P")

    def test_load_collect_profiles_without_collect_section(self):
        """缺少 [COLLECT] 段时全局配置为空，任务段照常解析。"""
        path = os.path.join(self.work, "no_collect.ini")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("[a]\nfields = 1:x\n")
        cfg, jobs, renames = collect._load_collect_profiles(path)
        self.assertEqual(cfg, {})
        self.assertEqual(jobs, {"a": {"fields": "1:x"}})
        self.assertEqual(renames, {})

    def test_load_collect_profiles_ignores_non_rename_subsection(self):
        """带冒号但不是 rename 用途的子段被跳过，不进入任务或重命名表。"""
        path = os.path.join(self.work, "other_sub.ini")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("[a:other]\nfields = 1:x\n[b]\nfields = 2:y\n")
        _cfg, jobs, renames = collect._load_collect_profiles(path)
        self.assertEqual(jobs, {"b": {"fields": "2:y"}})
        self.assertEqual(renames, {})


class BuildRowsTest(unittest.TestCase):
    OPTS = {
        "separator": ",",
        "prefix": "PRE*",
        "key_field": 1,
        "time_field": 3,
        "strict_value": False,
    }
    SPECS = [(2, "metric", "int")]

    def test_rows_and_rename(self):
        rows, timestamps = collect._build_collect_rows(
            "OLD,42,20261203120000\n",
            self.OPTS,
            self.SPECS,
            renames={"old": "New"},
        )
        self.assertEqual(rows, ["PRE*New|metric|42|20261203120000\n"])
        self.assertEqual(timestamps, ["20261203120000"])

    def test_column_shortage_reports_missing_fields(self):
        with self.assertRaises(ValidationError) as ctx:
            collect._build_collect_rows("too\n", self.OPTS, self.SPECS, source="src.csv")
        message = str(ctx.exception)
        self.assertIn("列数不足", message)
        self.assertIn("metric(第2列)", message)
        self.assertIn("time_field(第3列)", message)
        self.assertIn("src.csv", message)

    def test_column_shortage_omits_time_field_when_column_present(self):
        """time_field 未越界时错误信息里不应点名它，只报真正缺的列。"""
        opts = dict(self.OPTS, key_field=3, time_field=1)
        with self.assertRaises(ValidationError) as ctx:
            collect._build_collect_rows("a,b\n", opts, [(4, "metric", "int")])
        message = str(ctx.exception)
        self.assertIn("metric(第4列)", message)
        self.assertIn("key_field(第3列)", message)
        self.assertNotIn("time_field", message)

    def test_bad_time_and_empty_key(self):
        with self.assertRaises(ValidationError) as ctx:
            collect._build_collect_rows("app,1,not-a-time\n", self.OPTS, self.SPECS)
        self.assertIn("不是合法时间", str(ctx.exception))
        with self.assertRaises(ValidationError) as ctx:
            collect._build_collect_rows(",1,20261203120000\n", self.OPTS, self.SPECS)
        self.assertIn("key_field）为空", str(ctx.exception))

    def test_strict_and_tolerant_values(self):
        strict = dict(self.OPTS, strict_value=True)
        with self.assertRaises(ValidationError) as ctx:
            collect._build_collect_rows("app,abc,20261203120000\n", strict, self.SPECS)
        self.assertIn("值非法", str(ctx.exception))

        rows, _ = collect._build_collect_rows("app,abc,20261203120000\n", self.OPTS, self.SPECS)
        self.assertEqual(rows, ["PRE*app|metric|abc|20261203120000\n"])

    def test_error_details_are_capped(self):
        content = "\n".join([",1,20261203120000"] * 6) + "\n"
        with self.assertRaises(ValidationError) as ctx:
            collect._build_collect_rows(content, self.OPTS, self.SPECS)
        self.assertIn("共 6 处", str(ctx.exception))


class CollectOutputTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_collect_out_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def test_build_filename_sanitizes_task(self):
        name = collect._build_collect_filename(
            "{host}_{ip}_{ts}_{task}.tok", "h", "1.1.1.1", "202612031230", "a/b:c"
        )
        self.assertEqual(name, "h_1.1.1.1_202612031230_a_b_c.tok")

    def test_write_format_collect_converts_encoding_error(self):
        error = UnicodeEncodeError("gbk", "x", 0, 1, "bad")
        with mock.patch.object(collect, "_write_report_file", side_effect=error):
            with self.assertRaises(ValidationError) as ctx:
                collect._write_format_collect(["x\n"], "a.tok", output_dir=self.work)
        self.assertIn("生成采集文件失败", str(ctx.exception))

    def test_write_format_collect_writes(self):
        path = collect._write_format_collect(["a|b\n"], "a.tok", output_dir=self.work)
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "a|b\n")

    def test_read_source_cache(self):
        path = os.path.join(self.work, "src.txt")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("x")
        self.assertEqual(collect._read_collect_source(path, None), "x")
        cache = {}
        with mock.patch.object(collect, "read_text_auto", wraps=collect.read_text_auto) as reader:
            collect._read_collect_source(path, cache)
            collect._read_collect_source(path, cache)
        self.assertEqual(reader.call_count, 1)

    def test_collect_one_job_output_dir_and_skip(self):
        src = os.path.join(self.work, "src.csv")
        with open(src, "w", encoding="utf-8") as handle:
            handle.write("app,1,20261203120000\n")
        job = {
            "file": src,
            "key_field": "1",
            "time_field": "3",
            "fields": "2:metric:int",
            "filename": "out.tok",
            "output_dir": self.work,
        }
        rows, path = collect._collect_one_job(
            "job", job, {}, {}, "h", "ip", "202612031230", "/elsewhere", {}
        )
        self.assertEqual(rows, 1)
        self.assertEqual(os.path.dirname(path), self.work)

        skipped = collect._collect_one_job(
            "job", {**job, "fields": ""}, {}, {}, "h", "ip", "202612031230", self.work, {}
        )
        self.assertEqual(skipped, (0, None))

    def test_print_profiles(self):
        buffer = []
        with mock.patch.object(collect, "safe_print", side_effect=buffer.append):
            collect._print_collect_profiles({"a": {"file": "/f", "fields": "1:x"}})
        self.assertIn("a", buffer[0])


class ProcessDataByCollectTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_collect_e2e_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.src = os.path.join(self.work, "src.csv")
        with open(self.src, "w", encoding="utf-8") as handle:
            handle.write("app1,42,20261203120000\napp2,7,20261203120100\n")
        self.out = os.path.join(self.work, "out")
        self.config_path = os.path.join(self.work, "config.ini")
        with open(self.config_path, "w", encoding="utf-8") as handle:
            handle.write("[OUTPUT]\noutput_dir = {}\n".format(self.out))
        self.profiles = os.path.join(self.work, "collect.ini")

    def _write_profiles(self, body):
        with open(self.profiles, "w", encoding="utf-8") as handle:
            handle.write(body)

    def _args(self, **overrides):
        base = {
            "collect_config": self.profiles,
            "profile": None,
            "list_profiles": False,
            "src_file": None,
            "sep": None,
            "prefix": None,
            "key_field": None,
            "time_field": None,
            "fields": None,
            "no_push": True,
        }
        base.update(overrides)
        return SimpleNamespace(**base)

    def _standard_profiles(self):
        self._write_profiles(
            "[COLLECT]\n"
            "enabled = a\n"
            "[DEFAULT]\n"
            "filename = {{task}}_{{ts}}.tok\n"
            "[a]\n"
            "file = {}\n"
            "key_field = 1\n"
            "time_field = 3\n"
            "fields = 2:metric:int\n".format(self.src)
        )

    def test_no_push_false_pushes(self):
        self._standard_profiles()
        with (
            mock.patch.object(collect, "get_host_info", return_value=("host", "1.1.1.1")),
            mock.patch.object(collect, "_build_push_manager", return_value=mock.Mock()) as build,
            mock.patch.object(collect, "_push_report_files") as push_files,
            redirect_stdout(io.StringIO()),
        ):
            collect.process_data_by_collect(self._args(no_push=False), self.config_path)
        build.assert_called_once()
        self.assertEqual(len(push_files.call_args.args[1]), 1)

    def test_missing_config_raises(self):
        with self.assertRaises(ValidationError):
            collect.process_data_by_collect(
                self._args(collect_config=os.path.join(self.work, "absent.ini")),
                self.config_path,
            )

    def test_unknown_profile_raises(self):
        self._standard_profiles()
        with self.assertRaises(ValidationError) as ctx:
            collect.process_data_by_collect(self._args(profile="missing"), self.config_path)
        self.assertIn("任务不存在", str(ctx.exception))

    def test_missing_source_raises(self):
        self._write_profiles(
            "[COLLECT]\nenabled = a\n[a]\nfile = {}\nfields = 2:m:int\ntime_field = 3\n".format(
                os.path.join(self.work, "absent.csv")
            )
        )
        with self.assertRaises(ValidationError) as ctx:
            collect.process_data_by_collect(self._args(), self.config_path)
        self.assertIn("源文件不存在", str(ctx.exception))

    def test_no_generated_file_raises(self):
        self._write_profiles("[COLLECT]\nenabled = a\n[a]\nfile = {}\nfields =\n".format(self.src))
        with self.assertRaises(ValidationError) as ctx:
            collect.process_data_by_collect(self._args(), self.config_path)
        self.assertIn("均未产出", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
