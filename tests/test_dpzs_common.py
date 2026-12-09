# -*- coding: utf-8 -*-
"""DPZS 共享层与两代输出的回归测试。

dpzs.py（v1/v2/v3）与 dpzs_collect.py（collect）的配置读取、输出目录解析、
输入扫描、落盘路径已收敛到 ``dpzs_common``；这里锁定收敛后的行为与格式输出，
避免后续再出现「两代各自实现、输出悄悄漂移」。

字段规格解析 / 字段格式化 / collect 端到端样例已有覆盖，直接复用：
- ``tests/test_command_catalog.py::ReportModeTest``
- ``tests/test_collect_selection.py`` / ``tests/test_collect_source_cache.py``
"""

import configparser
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


class TextHelpersTest(unittest.TestCase):
    """strip_quotes / format_datetime / resolve_path 的边界行为。"""

    def test_strip_quotes(self):
        self.assertEqual(dpzs_common.strip_quotes('"x"'), "x")
        self.assertEqual(dpzs_common.strip_quotes("'y'"), "y")
        self.assertEqual(dpzs_common.strip_quotes("plain"), "plain")

    def test_format_datetime_supported_formats(self):
        self.assertEqual(dpzs_common.format_datetime("2026-12-08 10:00:00"), "20261208100000")
        self.assertEqual(dpzs_common.format_datetime('"2026/12/08 10:00"'), "20261208100000")
        # 无法解析时退化为「去掉分隔符」的近似值（保持旧行为）
        self.assertEqual(dpzs_common.format_datetime("2026-13-40"), "20261340")

    def test_resolve_path(self):
        self.assertEqual(dpzs_common.resolve_path(""), "")
        self.assertEqual(dpzs_common.resolve_path("/abs/x"), "/abs/x")
        with mock.patch("common.paths.get_repo_root", return_value="/repo"):
            self.assertEqual(dpzs_common.resolve_path("dpzs_data/out"), "/repo/dpzs_data/out")


class HostInfoTest(unittest.TestCase):
    """get_host_info：配置优先，探测失败回退 127.0.0.1。"""

    def test_configured_ip_wins(self):
        with mock.patch.dict(os.environ, {"XHM_DPZS_LOCAL_IP": "10.1.2.3"}):
            with mock.patch("socket.gethostname", return_value="h1"):
                self.assertEqual(dpzs_common.get_host_info(), ("h1", "10.1.2.3"))

    def test_probe_success_and_oserror_fallback(self):
        class _Sock:
            def __init__(self, ip):
                self.ip = ip

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def connect(self, _addr):
                if self.ip is None:
                    raise OSError("no route")
                return None

            def getsockname(self):
                return (self.ip, 0)

        with mock.patch.dict(os.environ, {"XHM_DPZS_LOCAL_IP": ""}):
            with mock.patch("modules.report.dpzs_data.config.LOCAL_IP", ""):
                with mock.patch("socket.gethostname", return_value="h1"):
                    with mock.patch("socket.socket", return_value=_Sock("10.9.8.7")):
                        self.assertEqual(dpzs_common.get_host_info(), ("h1", "10.9.8.7"))
                    with mock.patch("socket.socket", return_value=_Sock(None)):
                        self.assertEqual(dpzs_common.get_host_info(), ("h1", "127.0.0.1"))


class BuildPushManagerTest(unittest.TestCase):
    """推送管理器：framework 优先、config.ini 兜底、空配置告警。"""

    def _config(self, body):
        config = configparser.ConfigParser(interpolation=None)
        config.read_string(body)
        return config

    def test_framework_config_wins(self):
        framework = {
            "local_dir": "/fw/local",
            "remote_host": "1.1.1.1",
            "remote_user": "fwuser",
            "remote_dir": "/fw/remote",
            "file_mode": "640",
        }
        with mock.patch.object(dpzs_common, "_framework_push_cfg", return_value=framework):
            mgr = dpzs_common.build_push_manager(self._config("[PUSH]\nlocal_dir = /ini/local\n"))
        self.assertEqual(mgr.list_channels(), ["local", "scp"])
        local = mgr.get_channel("local")
        self.assertEqual((local.dest_dir, local.file_mode), ("/fw/local", 0o640))
        scp = mgr.get_channel("scp")
        self.assertEqual((scp.host, scp.dest_dir, scp.user), ("1.1.1.1", "/fw/remote", "fwuser"))

    def test_config_ini_fallback_and_invalid_mode(self):
        body = (
            "[PUSH]\n"
            "local_dir = /ini/local\n"
            "remote_host = 2.2.2.2\n"
            "remote_dir = /ini/remote\n"
            "file_mode = not-octal\n"
        )
        with mock.patch.object(dpzs_common, "_framework_push_cfg", return_value={}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                mgr = dpzs_common.build_push_manager(self._config(body))
        self.assertIn("file_mode 配置无效", buf.getvalue())
        self.assertEqual(mgr.get_channel("local").file_mode, 0o755)
        self.assertEqual(mgr.get_channel("scp").host, "2.2.2.2")

    def test_empty_push_config_warns(self):
        with mock.patch.object(dpzs_common, "_framework_push_cfg", return_value={}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                mgr = dpzs_common.build_push_manager(self._config(""))
        self.assertIn("[PUSH] 配置为空", buf.getvalue())
        self.assertEqual(mgr.list_channels(), [])

    def test_push_report_files_empty_noop(self):
        mgr = mock.Mock()
        dpzs_common.push_report_files(mgr, [])
        mgr.push_all.assert_not_called()
        mgr.push_to.assert_not_called()


class ConfigModuleTest(unittest.TestCase):
    """config.py：懒加载常量、默认值派生与未知属性。"""

    def test_lazy_values_and_defaults(self):
        from modules.report.dpzs_data import config as dpzs_config

        values = {
            "default_src_dir": "",
            "local_ip": "10.0.0.8",
            "config_ini": "custom.ini",
            "collect": {"config_ini": "collect.ini"},
        }

        def fake_get(_section, key, default=None):
            return values.get(key, default)

        with mock.patch("common.settings._fc_get", side_effect=fake_get):
            with mock.patch.object(dpzs_config, "get_repo_root", return_value="/repo"):
                self.assertEqual(dpzs_config.DEFAULT_SRC_DIR, os.path.join("/repo", "dpzs_data"))
                self.assertEqual(dpzs_config.LOCAL_IP, "10.0.0.8")
                self.assertEqual(dpzs_config.CONFIG_INI, "custom.ini")
                self.assertEqual(dpzs_config.COLLECT, {"config_ini": "collect.ini"})
                with self.assertRaises(AttributeError):
                    _ = dpzs_config.NOT_A_REAL_SETTING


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
