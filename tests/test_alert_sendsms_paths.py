# -*- coding: utf-8 -*-
"""alert/sendsms 关键路径测试。

覆盖范围：
- config.py：默认值、framework 覆盖、int 强转、非法值回退；
- alert.py：配置发现/加载、规则与模板校验、条件判定、模板渲染、目标身份、
  行格式解析、时间戳校验、文件模式与直接触发、去重失败撤销、退出码；
- send_sms.py：网关解析、命令拼装、SSH 边界 mock、CLI 退出码；
- dedup_state.py：落盘/读取、损坏降级、锁失败与超时、合并写、重试、过期清理。

所有外部边界（SSH/subprocess/时钟/sleep/状态目录）均 mock 或使用 tempfile，
不联网、不真实等待。
"""

from __future__ import annotations

import argparse
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common.exceptions import ConfigParseError, ValidationError
from modules.alert.sendsms import alert, dedup_state
from modules.alert.sendsms import config as alert_config
from modules.alert.sendsms import send_sms as send_sms_module


def _read_text(path, encoding="utf-8"):
    with open(path, encoding=encoding) as handle:
        return handle.read()


class _AlertCase(unittest.TestCase):
    """公共夹具：隔离告警进程级缓存，避免用例间串状态。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_alert_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self._reset_globals()
        self.addCleanup(self._reset_globals)

    @staticmethod
    def _reset_globals():
        alert._state_cache = None
        alert._state_path_cache = None
        alert._cycle_token = 0.0
        alert._dirty_keys.clear()
        alert._dropped_keys.clear()
        alert._send_failures.clear()

    def _write(self, name, content, encoding="utf-8"):
        path = os.path.join(self.work, name)
        with open(path, "w", encoding=encoding, newline="\n") as handle:
            handle.write(content)
        return path

    def _write_config(self, name="config.json", **overrides):
        payload = {
            "channel": "chan",
            "code": "100",
            "fields": [],
            "alert_rules": {},
            "templates": {},
        }
        payload.update(overrides)
        path = os.path.join(self.work, name)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        return path

    def _run_main(self, argv, send_result=(True, "ok"), send_side_effect=None):
        buffer = io.StringIO()
        send_kwargs = {}
        if send_side_effect is not None:
            send_kwargs["side_effect"] = send_side_effect
        else:
            send_kwargs["return_value"] = send_result
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(sys, "stdout", buffer),
            mock.patch.object(alert, "_log_alert"),
            mock.patch.object(alert, "call_send_sms", **send_kwargs),
        ):
            try:
                alert.main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, buffer.getvalue()


class AlertConfigTest(_AlertCase):
    """config.py：默认值、覆盖与非法配置。"""

    def test_defaults_when_framework_missing(self):
        with mock.patch("common.settings._fc_get", side_effect=lambda s, k, d: d):
            self.assertEqual(alert_config.STATE_FILE, "~/.xhm/alert_state.json")
            self.assertEqual(alert_config.SENDSMS_COMMAND, "sendsms")
            self.assertEqual(alert_config.REMOTE_USER, "wasadmin")
            self.assertEqual(alert_config.REMOTE_HOST, "")
            self.assertEqual(alert_config.CONFIG_JSON, "")
            self.assertEqual(alert_config.ACTIVE_INTERVAL, 300)
            self.assertEqual(alert_config.CONTENT_VALID_SEC, 600)

    def test_framework_values_override_defaults(self):
        values = {
            ("sendsms", "remote_cmd_prefix"): "prefix",
            ("sendsms", "remote_host"): "sms-host",
            ("sendsms", "remote_user"): "sms-user",
            ("alert", "state_file"): "/tmp/alert_state.json",
            ("alert", "sendsms_command"): "/opt/bin/sendsms",
            ("alert", "default_active_interval"): "42",
            ("alert", "default_content_valid_sec"): "77",
        }
        with mock.patch(
            "common.settings._fc_get",
            side_effect=lambda s, k, d: values.get((s, k), d),
        ):
            self.assertEqual(alert_config.REMOTE_CMD_PREFIX, "prefix")
            self.assertEqual(alert_config.REMOTE_HOST, "sms-host")
            self.assertEqual(alert_config.REMOTE_USER, "sms-user")
            self.assertEqual(alert_config.STATE_FILE, "/tmp/alert_state.json")
            self.assertEqual(alert_config.SENDSMS_COMMAND, "/opt/bin/sendsms")
            self.assertEqual(alert_config.ACTIVE_INTERVAL, 42)
            self.assertEqual(alert_config.CONTENT_VALID_SEC, 77)

    def test_int_transform_falls_back_on_invalid_value(self):
        values = {
            ("alert", "default_active_interval"): "not-a-number",
            ("alert", "default_content_valid_sec"): ["bad"],
        }
        with mock.patch(
            "common.settings._fc_get",
            side_effect=lambda s, k, d: values.get((s, k), d),
        ):
            self.assertEqual(alert_config.ACTIVE_INTERVAL, 300)
            self.assertEqual(alert_config.CONTENT_VALID_SEC, 600)

    def test_environment_overrides_default_sms_code(self):
        try:
            with mock.patch.dict(os.environ, {"SMS_DEFAULT_CODE": "424242"}):
                module = importlib.reload(alert_config)
                self.assertEqual(module._SPEC["DEFAULT_SMS_CODE"][2], "424242")
        finally:
            importlib.reload(alert_config)


class AlertConfigDiscoveryTest(_AlertCase):
    """find_config/load_config：候选筛选、编码回退与报错文案。"""

    def test_custom_path_returned_untouched(self):
        self.assertEqual(alert.find_config("/x/custom.json"), "/x/custom.json")

    def test_configured_config_json_wins(self):
        cfg = self._write_config()
        with mock.patch.object(alert_config, "CONFIG_JSON", cfg):
            self.assertEqual(alert.find_config(), cfg)

    def test_cwd_candidate_requires_alert_rules(self):
        cwd = os.path.join(self.work, "cwd")
        os.makedirs(cwd)
        candidate = os.path.join(cwd, "config.json")
        missing_script = os.path.join(self.work, "no-such", "alert.py")
        with (
            mock.patch.object(alert_config, "CONFIG_JSON", ""),
            mock.patch.object(alert, "__file__", missing_script),
            mock.patch.object(alert.os, "getcwd", return_value=cwd),
        ):
            self._write("ignored.json", "{}")
            with open(candidate, "w", encoding="utf-8") as handle:
                handle.write("{broken")
            self.assertIsNone(alert.find_config())

            with open(candidate, "w", encoding="utf-8") as handle:
                json.dump({"jobs": []}, handle)
            self.assertIsNone(alert.find_config())

            with open(candidate, "w", encoding="utf-8") as handle:
                json.dump({"alert_rules": {}}, handle)
            self.assertEqual(alert.find_config(), candidate)

    def test_load_config_missing_path(self):
        with self.assertRaises(ConfigParseError) as ctx:
            alert.load_config(None)
        self.assertIn("未找到 config.json 配置文件", str(ctx.exception))

    def test_load_config_missing_alert_rules_reports_path(self):
        path = self._write("bad.json", '{"jobs": []}')
        with self.assertRaises(ConfigParseError) as ctx:
            alert.load_config(path)
        self.assertIn("无效告警配置(缺 alert_rules)", str(ctx.exception))
        self.assertIn(path, str(ctx.exception))

    def test_load_config_unreadable_reports_failure(self):
        missing = os.path.join(self.work, "nope.json")
        with self.assertRaises(ConfigParseError) as ctx:
            alert.load_config(missing)
        self.assertIn("加载配置文件失败", str(ctx.exception))
        self.assertIn(missing, str(ctx.exception))

    def test_load_config_accepts_gbk(self):
        path = os.path.join(self.work, "gbk.json")
        payload = {"alert_rules": {"规则": {"log_path": "x"}}, "templates": {}}
        with open(path, "wb") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False).encode("gbk"))
        loaded = alert.load_config(path)
        self.assertIn("规则", loaded["alert_rules"])


class AlertHelperTest(_AlertCase):
    """alert.py 内部辅助：路径、日志、命令解析、身份与模板。"""

    def test_resolve_path_keeps_absolute_and_expands_relative(self):
        self.assertEqual(alert._resolve_path(""), "")
        self.assertEqual(alert._resolve_path("/abs/x"), "/abs/x")
        with mock.patch("common.paths.get_repo_root", return_value="/repo"):
            self.assertEqual(alert._resolve_path("logs/a.txt"), "/repo/logs/a.txt")

    def test_log_alert_appends_timestamped_line(self):
        target = os.path.join(self.work, "alerting.txt")
        with mock.patch.object(alert, "_ALERT_LOG_FILE", target):
            alert._log_alert("hello")
        text = _read_text(target)
        self.assertRegex(text, r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] hello\n$")

    def test_log_alert_write_failure_is_reported(self):
        buffer = io.StringIO()
        with (
            mock.patch.object(alert, "_ALERT_LOG_FILE", self.work),
            mock.patch.object(sys, "stdout", buffer),
        ):
            alert._log_alert("failed")
        self.assertIn("告警日志写入失败", buffer.getvalue())

    def test_get_sendsms_command_absolute_executable(self):
        with (
            mock.patch.object(alert_config, "SENDSMS_COMMAND", "/opt/sendsms"),
            mock.patch("os.path.isfile", return_value=True),
            mock.patch("os.access", return_value=True),
        ):
            self.assertEqual(alert._get_sendsms_command(), "/opt/sendsms")

    def test_get_sendsms_command_from_path(self):
        with (
            mock.patch.object(alert_config, "SENDSMS_COMMAND", "sendsms"),
            mock.patch.object(alert.shutil, "which", return_value="/usr/local/bin/sendsms"),
        ):
            self.assertEqual(alert._get_sendsms_command(), "/usr/local/bin/sendsms")

    def test_get_sendsms_command_fallback_path(self):
        def fake_isfile(path):
            return path == "/usr/local/bin/sendsms"

        with (
            mock.patch.object(alert_config, "SENDSMS_COMMAND", "sendsms"),
            mock.patch.object(alert.shutil, "which", return_value=None),
            mock.patch("os.path.isfile", side_effect=fake_isfile),
            mock.patch("os.access", return_value=True),
        ):
            self.assertEqual(alert._get_sendsms_command(), "/usr/local/bin/sendsms")

    def test_get_sendsms_command_last_resort_returns_configured(self):
        with (
            mock.patch.object(alert_config, "SENDSMS_COMMAND", "sendsms"),
            mock.patch.object(alert.shutil, "which", return_value=None),
            mock.patch("os.path.isfile", return_value=False),
        ):
            self.assertEqual(alert._get_sendsms_command(), "sendsms")

    def test_check_condition_numeric_and_unknown_operator(self):
        self.assertTrue(alert.check_condition("10", ">", "9"))
        self.assertFalse(alert.check_condition("10", "<=", "9"))
        self.assertTrue(alert.check_condition("b", ">", "a"))
        buffer = io.StringIO()
        with mock.patch.object(sys, "stdout", buffer):
            self.assertFalse(alert.check_condition(1, "=>", 1))
        self.assertIn("未识别的比较运算符", buffer.getvalue())
        self.assertIn("=>", buffer.getvalue())

    def test_safe_gbk_replaces_unsupported_characters(self):
        self.assertEqual(alert._safe_gbk("正常"), "正常".encode("gbk"))
        logged = []
        with mock.patch.object(alert, "_log_alert", side_effect=logged.append):
            encoded = alert._safe_gbk("emoji \U0001f600")
        self.assertEqual(encoded, "emoji ?".encode("gbk"))
        self.assertTrue(any("GBK 不支持字符" in item for item in logged))

    def test_alert_identity_rule_override_and_fallback(self):
        self.assertEqual(
            alert._alert_identity({"api": "/a", "ip": "1.1.1.1"}),
            "1.1.1.1|/a",
        )
        self.assertEqual(
            alert._alert_identity({"api": "/a", "ip": "1.1.1.1"}, {"identity_fields": ["api"]}),
            "/a",
        )
        # 重复值只保留一次
        self.assertEqual(alert._alert_identity({"app_name": "a", "name": "a"}), "a")
        # 全缺失时以去除时间戳的日志行兜底
        raw = "2026-11-11 12:00:00 order failed"
        self.assertEqual(alert._alert_identity({"raw_line": raw}), "order failed")
        self.assertEqual(alert._alert_identity({"raw_line": "20261111120000 order"}), "order")
        self.assertEqual(alert._alert_identity({}), "-")

    def test_register_line_format_contract(self):
        name = "test_fmt_alert"
        alert._LINE_FORMATS.pop(name, None)
        self.addCleanup(alert._LINE_FORMATS.pop, name, None)

        def parser(line, config, rule):
            return {"value": line}

        alert.register_line_format(name, parser)
        self.assertIn(name, alert.available_line_formats())
        with self.assertRaises(ValueError) as ctx:
            alert.register_line_format(name, parser)
        self.assertIn("已注册", str(ctx.exception))
        alert.register_line_format(name, parser, replace=True)
        with self.assertRaises(TypeError):
            alert.register_line_format("not_callable_fmt", "x")

    def test_parse_line_wraps_scalars_and_keeps_raw_line(self):
        parsed = alert._parse_line("42", {}, {})
        self.assertEqual(parsed, {"value": 42, "raw_line": "42"})
        parsed = alert._parse_line("[1,2]", {}, {})
        self.assertEqual(parsed, {"value": [1, 2], "raw_line": "[1,2]"})
        parsed = alert._parse_line('{"a": 1}', {}, {})
        self.assertEqual(parsed, {"a": 1, "raw_line": '{"a": 1}'})

    def test_parse_line_delim_and_tok(self):
        parsed = alert._parse_line("a|b", {"fields": ["x", "y"]}, {"format": "delim"})
        self.assertEqual(parsed, {"x": "a", "y": "b", "raw_line": "a|b"})
        parsed = alert._parse_line("k|n|v|t", {}, {"format": "tok"})
        self.assertEqual(
            parsed,
            {"key": "k", "name": "n", "value": "v", "event_time": "t", "raw_line": "k|n|v|t"},
        )
        parsed = alert._parse_line("k|n|v", {}, {"format": "tok"})
        self.assertEqual(parsed, {"key": "k", "name": "n", "value": "v", "raw_line": "k|n|v"})
        parsed = alert._parse_line("only", {}, {"format": "tok"})
        self.assertEqual(parsed, {"value": "only", "raw_line": "only"})

    def test_parse_line_unknown_format_warns_and_falls_back(self):
        buffer = io.StringIO()
        with mock.patch.object(sys, "stdout", buffer):
            parsed = alert._parse_line("a|b", {"fields": ["x", "y"]}, {"format": "bogus_fmt"})
        self.assertIn("未知的行格式", buffer.getvalue())
        self.assertEqual(parsed["x"], "a")
        self.assertEqual(parsed["raw_line"], "a|b")

    def test_malformed_or_missing_condition_fields_never_trigger(self):
        # 非 dict 条件项直接跳过；缺 check_field 的条件不会命中任何字段
        self.assertIsNone(alert._evaluate_conditions({"a": "1"}, {}, ["bad"]))
        self.assertIsNone(alert._evaluate_conditions({"a": "1"}, {}, [{"threshold": "0"}]))
        # 单条件规则引用不存在的字段时不应触发
        self.assertIsNone(alert._evaluate_conditions({"a": "1"}, {"check_field": "missing"}, None))

    def test_open_file_with_encoding_missing_returns_none(self):
        self.assertIsNone(alert._open_file_with_encoding(os.path.join(self.work, "none")))


class AlertTimestampTest(_AlertCase):
    """时间戳探测与新鲜度校验。"""

    def test_probe_dt_format_cached_and_fallback(self):
        dt, fmt = alert._probe_dt_format("2026-11-11 12:03:45", None)
        self.assertEqual(dt, datetime(2026, 11, 11, 12, 3, 45))
        self.assertEqual(fmt, "%Y-%m-%d %H:%M:%S")
        dt, fmt = alert._probe_dt_format("20261111120345", None)
        self.assertEqual(fmt, "%Y%m%d%H%M%S")
        # 缓存格式命中
        dt, fmt = alert._probe_dt_format("20261111120345", "%Y%m%d%H%M%S")
        self.assertEqual(dt, datetime(2026, 11, 11, 12, 3, 45))
        # 缓存格式失配后回退探测
        dt, fmt = alert._probe_dt_format("2026-11-11 12:03:45", "%Y%m%d%H%M%S")
        self.assertEqual(fmt, "%Y-%m-%d %H:%M:%S")
        self.assertEqual(alert._probe_dt_format("garbage", None), (None, None))

    def test_validate_timestamp_boundaries(self):
        now = datetime(2026, 11, 11, 12, 10, 0).timestamp()
        self.assertEqual(alert._validate_timestamp({}, None, 60, now), (False, None))
        self.assertEqual(
            alert._validate_timestamp({"event_time": "garbage"}, None, 60, now), (False, None)
        )
        fresh = {"event_time": "2026-11-11 12:09:59"}
        self.assertEqual(
            alert._validate_timestamp(fresh, None, 60, now), (False, "%Y-%m-%d %H:%M:%S")
        )
        stale = {"event_time": "2026-11-11 11:00:00"}
        is_old, fmt = alert._validate_timestamp(stale, None, 60, now)
        self.assertTrue(is_old)
        self.assertEqual(fmt, "%Y-%m-%d %H:%M:%S")

    def test_untriggered_line_does_not_send(self):
        now = time.time()
        event_time = datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")
        line = "app|metric|5|{}".format(event_time)
        rule = {"format": "tok", "check_field": "value", "operator": ">=", "threshold": "10"}
        with mock.patch.object(alert, "call_send_sms") as send:
            cached = alert._process_line(
                line, {"format": "tok"}, rule, "{value}", "r", None, 3600, now
            )
        send.assert_not_called()
        self.assertEqual(cached, "%Y-%m-%d %H:%M:%S")

    def test_parse_data_file_handles_missing_and_unreadable(self):
        missing = os.path.join(self.work, "missing.log")
        self.assertEqual(
            alert._parse_data_file(missing, {}, {}, "t", "r", "cached", 60, 0.0), "cached"
        )
        existing = self._write("log.txt", "line\n")
        buffer = io.StringIO()
        with (
            mock.patch.object(alert, "_open_file_with_encoding", return_value=None),
            mock.patch.object(sys, "stdout", buffer),
        ):
            self.assertEqual(
                alert._parse_data_file(existing, {}, {}, "t", "r", "cached", 60, 0.0), "cached"
            )
        self.assertIn("无法识别文件编码", buffer.getvalue())

    def test_stat_files_skips_vanished_and_errors(self):
        existing = self._write("one.log", "x")
        with mock.patch.object(alert.os.path, "getmtime", side_effect=OSError("gone")):
            self.assertEqual(alert._stat_files([existing]), [])
        with (
            mock.patch.object(alert.os.path, "isfile", return_value=True),
            mock.patch.object(alert.os.path, "getmtime", return_value=123.0),
        ):
            self.assertEqual(alert._stat_files([existing]), [(existing, 123.0)])


class AlertFileModeTest(_AlertCase):
    """mode_file_parsing：配置校验、活跃窗口与端到端发送。"""

    def setUp(self):
        super().setUp()
        self.state_path = os.path.join(self.work, "state.json")
        self._state_patch = mock.patch.object(alert_config, "STATE_FILE", self.state_path)
        self._state_patch.start()
        self.addCleanup(self._state_patch.stop)

    def test_unknown_rule_reports_invalid_config(self):
        buffer = io.StringIO()
        with mock.patch.object(sys, "stdout", buffer):
            with self.assertRaises(ConfigParseError) as ctx:
                alert.mode_file_parsing(
                    argparse.Namespace(rule="nope", file=None), {"alert_rules": {}}
                )
        self.assertIn("规则 'nope' 在 config.json 中未定义", str(ctx.exception))

    def test_missing_data_path_reports_invalid_config(self):
        config = {"alert_rules": {"r": {"active_interval": 60}}, "templates": {"r": "x"}}
        with self.assertRaises(ConfigParseError) as ctx:
            alert.mode_file_parsing(argparse.Namespace(rule="r", file=None), config)
        self.assertIn("未指定数据路径", str(ctx.exception))

    def test_missing_template_reports_invalid_config(self):
        log = self._write("active.log", "")
        config = {"alert_rules": {"r": {"log_path": log}}, "templates": {}}
        with mock.patch.object(alert, "_finalize_run"):
            with self.assertRaises(ConfigParseError) as ctx:
                alert.mode_file_parsing(argparse.Namespace(rule="r", file=log), config)
        self.assertIn("未找到规则 'r' 对应的告警模板", str(ctx.exception))

    def test_stale_file_is_skipped(self):
        log = self._write("stale.log", "should-not-be-read\n")
        old = time.time() - 10 * 86400
        os.utime(log, (old, old))
        config = {
            "active_interval": 1,
            "alert_rules": {"r": {"log_path": log}},
            "templates": {"r": "{value}"},
        }
        parsed = []
        with (
            mock.patch.object(alert, "_parse_data_file", side_effect=lambda *a: parsed.append(a)),
            mock.patch.object(alert, "_finalize_run") as finalize,
        ):
            alert.mode_file_parsing(argparse.Namespace(rule="r", file=log), config)
        self.assertEqual(parsed, [])
        finalize.assert_called_once()

    def test_active_file_triggers_single_alert_and_persists_state(self):
        app = {"app_name": "order", "status": "0"}
        log = self._write("active.log", json.dumps(app) + "\n\n")
        config = {
            "channel": "chan",
            "code": "100",
            "alert_rules": {
                "r": {
                    "log_path": log,
                    "check_field": "status",
                    "operator": "==",
                    "threshold": "0",
                }
            },
            "templates": {"r": "应用 {app_name} 状态 {status}"},
        }
        sent = []
        with mock.patch.object(
            alert,
            "call_send_sms",
            side_effect=lambda m, c, code: sent.append((m, c, code)) or (True, "ok"),
        ):
            alert.mode_file_parsing(argparse.Namespace(rule="r", file=log), config)

        self.assertEqual(sent, [("应用 order 状态 0", "chan", "100")])
        saved = json.loads(_read_text(self.state_path))
        self.assertIn("r:order:0", saved)
        self.assertIn("cycle", saved["r:order:0"])

    def test_send_failure_drops_dedup_key(self):
        log = self._write("active.log", json.dumps({"app_name": "pay", "status": "0"}) + "\n")
        config = {
            "alert_rules": {
                "r": {
                    "log_path": log,
                    "check_field": "status",
                    "operator": "==",
                    "threshold": "0",
                }
            },
            "templates": {"r": "{app_name}"},
        }
        with mock.patch.object(alert, "call_send_sms", return_value=(False, "gateway down")):
            alert.mode_file_parsing(argparse.Namespace(rule="r", file=log), config)

        saved = json.loads(_read_text(self.state_path)) if os.path.exists(self.state_path) else {}
        self.assertEqual([key for key in saved if key.startswith("r:")], [])
        self.assertTrue(any("短信通道返回失败" in item for item in alert._send_failures))


class AlertFinalizeTest(_AlertCase):
    """状态保存失败与失败清单的可见性。"""

    def test_flush_state_early_return_without_cache(self):
        with mock.patch.object(dedup_state, "save_state") as save:
            alert._flush_state()
        save.assert_not_called()

    def test_flush_state_failure_is_recorded(self):
        alert._state_cache = {"k": {"ts": 1.0, "cycle": 1.0}}
        alert._state_path_cache = os.path.join(self.work, "state.json")
        buffer = io.StringIO()
        with (
            mock.patch.object(dedup_state, "save_state", return_value=False),
            mock.patch.object(sys, "stdout", buffer),
        ):
            alert._flush_state()
        self.assertIn("告警去重状态保存失败", buffer.getvalue())
        self.assertTrue(any("去重状态保存失败" in item for item in alert._send_failures))

    def test_record_send_failure_removes_key_and_tracks_dropped(self):
        state = {"r:id:0": {"ts": 1.0, "cycle": 1.0}}
        with mock.patch.object(alert, "_open_state", return_value=state):
            alert._record_send_failure("r:id:0", "boom")
        self.assertNotIn("r:id:0", state)
        self.assertIn("r:id:0", alert._dropped_keys)
        self.assertEqual(alert._send_failures, ["r:id:0: boom"])

    def test_record_send_failure_unknown_key_only_records(self):
        with mock.patch.object(alert, "_open_state", return_value={}):
            alert._record_send_failure("missing", "boom")
        self.assertEqual(alert._send_failures, ["missing: boom"])
        self.assertEqual(alert._dropped_keys, set())


class AlertDirectTriggerTest(_AlertCase):
    """mode_direct_trigger 与 main 的直接触发路径。"""

    def test_missing_template_reports_invalid_config(self):
        config = {"templates": {}}
        with self.assertRaises(ConfigParseError) as ctx:
            alert.mode_direct_trigger(argparse.Namespace(rule="t", params=None), config)
        self.assertIn("模板 't' 未定义", str(ctx.exception))

    def test_params_are_rendered_and_event_time_defaulted(self):
        config = {"channel": "chan", "code": "9", "templates": {"t": "{a}|{b}|{event_time}"}}
        args = argparse.Namespace(rule="t", params=["a=1", "b=x=y", "ignored"])
        sent = []
        buffer = io.StringIO()
        with (
            mock.patch.object(alert, "format_timestamp", return_value="2026-11-11 12:00:00"),
            mock.patch.object(
                alert,
                "call_send_sms",
                side_effect=lambda m, c, code: sent.append((m, c, code)) or (True, ""),
            ),
            mock.patch.object(sys, "stdout", buffer),
        ):
            alert.mode_direct_trigger(args, config)
        self.assertEqual(sent, [("1|x=y|2026-11-11 12:00:00", "chan", "9")])
        self.assertIn("直接触发告警: t", buffer.getvalue())
        self.assertIn("结果: 成功", buffer.getvalue())
        self.assertEqual(alert._send_failures, [])

    def test_send_failure_is_reported(self):
        config = {"templates": {"t": "{a}"}}
        args = argparse.Namespace(rule="t", params=["a=1"])
        buffer = io.StringIO()
        with (
            mock.patch.object(alert, "call_send_sms", return_value=(False, "down")),
            mock.patch.object(sys, "stdout", buffer),
        ):
            alert.mode_direct_trigger(args, config)
        self.assertIn("结果: 失败 down", buffer.getvalue())
        self.assertEqual(alert._send_failures, ["直接触发 t: 短信通道返回失败 down"])

    def test_exception_is_reported(self):
        config = {"templates": {"t": "{a}"}}
        args = argparse.Namespace(rule="t", params=["a=1"])
        buffer = io.StringIO()
        with (
            mock.patch.object(alert, "call_send_sms", side_effect=alert.XhmError("channel boom")),
            mock.patch.object(sys, "stdout", buffer),
        ):
            alert.mode_direct_trigger(args, config)
        self.assertIn("执行异常", buffer.getvalue())
        self.assertTrue(any("执行异常" in item for item in alert._send_failures))

    def test_main_direct_trigger_exit_zero(self):
        cfg = self._write_config(templates={"t": "{a}|{event_time}"})
        sent = []
        buffer = io.StringIO()
        with (
            mock.patch.object(
                alert, "call_send_sms", side_effect=lambda m, c, code: sent.append(m) or (True, "")
            ),
            mock.patch.object(sys, "stdout", buffer),
            mock.patch.object(alert, "_log_alert"),
            mock.patch.object(alert, "format_timestamp", return_value="fixed"),
        ):
            with mock.patch.object(
                sys, "argv", ["alert", "-rule", "t", "-config", cfg, "-params", "a=1"]
            ):
                try:
                    alert.main()
                    code = 0
                except SystemExit as exc:
                    code = exc.code
        self.assertEqual(code, 0)
        self.assertEqual(sent, ["1|fixed"])
        self.assertIn("直接触发告警: t", buffer.getvalue())


class AlertMainFileModeTest(_AlertCase):
    """main 文件模式：部分失败聚合与退出码。"""

    def setUp(self):
        super().setUp()
        self.state_path = os.path.join(self.work, "state.json")
        self._state_patch = mock.patch.object(alert_config, "STATE_FILE", self.state_path)
        self._state_patch.start()
        self.addCleanup(self._state_patch.stop)

    def _config_with_lines(self, lines, rule="r"):
        log = os.path.join(self.work, "active.log")
        with open(log, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(lines) + "\n")
        payload = {
            "channel": "chan",
            "code": "100",
            "fields": [],
            "alert_rules": {
                rule: {
                    "log_path": log,
                    "check_field": "status",
                    "operator": "==",
                    "threshold": "0",
                }
            },
            "templates": {rule: "{app_name} down"},
        }
        path = os.path.join(self.work, "config.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        return path

    def test_seven_failures_are_aggregated_and_exit_nonzero(self):
        lines = [
            json.dumps({"app_name": "app{}".format(index), "status": "0"}) for index in range(7)
        ]
        cfg = self._config_with_lines(lines)
        code, output = self._run_main(
            ["alert", "-rule", "r", "-config", cfg, "--json"],
            send_result=(False, "gateway down"),
        )
        self.assertEqual(code, 1)
        self.assertIn("另有 2 条未送达", output)
        self.assertIn("7 条告警未送达", output)
        payload = json.loads(output[output.find("{") :])
        self.assertFalse(payload["success"])
        self.assertTrue(payload["errors"])

    def test_all_sends_succeed_exit_zero(self):
        lines = [
            json.dumps({"app_name": "app{}".format(index), "status": "0"}) for index in range(2)
        ]
        cfg = self._config_with_lines(lines)
        sent = []
        code, output = self._run_main(
            ["alert", "-rule", "r", "-config", cfg, "--json"],
            send_side_effect=lambda m, c, code_: sent.append(m) or (True, "ok"),
        )
        self.assertEqual(code, 0)
        self.assertEqual(sorted(sent), ["app0 down", "app1 down"])
        self.assertFalse(alert._send_failures)
        payload = json.loads(output[output.find("{") :])
        self.assertTrue(payload["success"])

    def test_missing_template_exits_config_code(self):
        log = self._write("active.log", "")
        payload = {
            "alert_rules": {"r": {"log_path": log}},
            "templates": {},
        }
        path = os.path.join(self.work, "config.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        buffer = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["alert", "-rule", "r", "-config", path]),
            mock.patch.object(sys, "stdout", buffer),
            mock.patch.object(alert, "_log_alert"),
        ):
            with self.assertRaises(SystemExit) as ctx:
                alert.main()
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("未找到规则 'r' 对应的告警模板", buffer.getvalue())


class CallSendSmsTest(_AlertCase):
    """call_send_sms：子进程边界参数、超时与失败返回。"""

    def _run(self, run_result=None, run_side_effect=None, command="/usr/bin/sendsms"):
        kwargs = {}
        if run_side_effect is not None:
            kwargs["side_effect"] = run_side_effect
        else:
            kwargs["return_value"] = run_result
        logged = []
        with (
            mock.patch.object(alert, "_get_sendsms_command", return_value=command),
            mock.patch("subprocess.run", **kwargs) as run,
            mock.patch.object(alert, "_log_alert", side_effect=logged.append),
        ):
            result = alert.call_send_sms("消息", "chan", "code")
        return result, run, logged

    def test_success_passes_gbk_bytes_and_returns_stdout(self):
        completed = mock.Mock(returncode=0, stdout="发送成功".encode("gbk"), stderr=b"")
        (ok, output), run, logged = self._run(run_result=completed)
        self.assertTrue(ok)
        self.assertEqual(output, "发送成功")
        args, kwargs = run.call_args
        self.assertEqual(args[0], [b"/usr/bin/sendsms", "消息".encode("gbk"), b"chan", b"code"])
        self.assertEqual(kwargs["timeout"], 30)
        self.assertFalse(kwargs["shell"])
        self.assertTrue(any("成功" in item for item in logged))

    def test_python_command_uses_current_interpreter(self):
        completed = mock.Mock(returncode=0, stdout=b"ok", stderr=b"")
        (ok, _output), run, _logged = self._run(
            run_result=completed, command="/opt/tools/send_sms.py"
        )
        self.assertTrue(ok)
        self.assertEqual(run.call_args.args[0][0], sys.executable.encode("utf-8"))

    def test_nonzero_exit_returns_stderr(self):
        completed = mock.Mock(returncode=7, stdout=b"out", stderr=b"denied")
        (ok, output), _run_mock, logged = self._run(run_result=completed)
        self.assertFalse(ok)
        self.assertEqual(output, "denied")
        self.assertTrue(any("失败" in item and "denied" in item for item in logged))

    def test_nonzero_exit_falls_back_to_stdout(self):
        completed = mock.Mock(returncode=7, stdout=b"rate limited", stderr=b"")
        (ok, output), _run_mock, _logged = self._run(run_result=completed)
        self.assertFalse(ok)
        self.assertEqual(output, "rate limited")

    def test_subprocess_exception_returns_false(self):
        (ok, output), _run_mock, logged = self._run(
            run_side_effect=subprocess.TimeoutExpired("sendsms", 30)
        )
        self.assertFalse(ok)
        self.assertIn("timed out", output)
        self.assertTrue(any("异常" in item for item in logged))

    def test_unsupported_characters_are_replaced(self):
        completed = mock.Mock(returncode=0, stdout=b"ok", stderr=b"")
        logged = []
        with (
            mock.patch.object(alert, "_get_sendsms_command", return_value="/usr/bin/sendsms"),
            mock.patch("subprocess.run", return_value=completed) as run,
            mock.patch.object(alert, "_log_alert", side_effect=logged.append),
        ):
            ok, _output = alert.call_send_sms("emoji \U0001f600", "c", "1")
        self.assertTrue(ok)
        self.assertEqual(run.call_args.args[0][1], b"emoji ?")
        self.assertTrue(any("GBK 不支持字符" in item for item in logged))


class SendSmsModuleTest(_AlertCase):
    """send_sms.py：网关解析、命令拼装、SSH 边界与 CLI。"""

    def test_get_remote_cmd_prefix_reads_config(self):
        with mock.patch.object(alert_config, "REMOTE_CMD_PREFIX", "prefix"):
            self.assertEqual(send_sms_module._get_remote_cmd_prefix(), "prefix")

    def test_read_file_content_strips(self):
        path = self._write("msg.txt", "  hello  \n")
        self.assertEqual(send_sms_module.read_file_content(path), "hello")

    def test_sms_gateway_env_overrides_config(self):
        with (
            mock.patch.object(alert_config, "REMOTE_HOST", "cfg-host"),
            mock.patch.object(alert_config, "REMOTE_USER", "cfg-user"),
            mock.patch.object(
                send_sms_module.os,
                "getenv",
                side_effect=lambda key, default=None: {"SMS_REMOTE_HOST": "env-host"}.get(key),
            ),
        ):
            self.assertEqual(send_sms_module._sms_gateway(), ("env-host", "cfg-user"))

    def test_sms_gateway_missing_config_raises_validation_error(self):
        with (
            mock.patch.object(alert_config, "REMOTE_HOST", ""),
            mock.patch.object(alert_config, "REMOTE_USER", ""),
            mock.patch.object(send_sms_module.os, "getenv", return_value=None),
        ):
            with self.assertRaises(ValidationError) as ctx:
                send_sms_module._sms_gateway()
        self.assertIn("未配置短信网关", str(ctx.exception))

    def test_send_sms_quotes_message_and_uses_ssh(self):
        with (
            mock.patch.object(send_sms_module, "_sms_gateway", return_value=("host", "user")),
            mock.patch.object(send_sms_module, "_get_remote_cmd_prefix", return_value="prefix"),
            mock.patch.object(
                send_sms_module, "run_remote_command", return_value=(True, "ok")
            ) as run,
        ):
            result = send_sms_module.send_sms("hello world", "chan", "code")

        self.assertEqual(result, (True, "ok"))
        args, kwargs = run.call_args
        self.assertEqual(args[0], "host")
        self.assertEqual(args[1], "prefix 'hello world' chan code")
        self.assertEqual(kwargs, {"user": "user", "timeout": 30})

    def test_main_requires_two_arguments(self):
        buffer = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["sendsms", "only"]),
            mock.patch.object(sys, "stdout", buffer),
        ):
            with self.assertRaises(SystemExit) as ctx:
                send_sms_module.main()
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("参数不足", buffer.getvalue())

    def test_main_reads_file_and_uses_default_code(self):
        path = self._write("msg.txt", "from file\n")
        sent = []
        with (
            mock.patch.object(sys, "argv", ["sendsms", path, "chan"]),
            mock.patch.object(alert_config, "DEFAULT_SMS_CODE", "999"),
            mock.patch.object(
                send_sms_module,
                "send_sms",
                side_effect=lambda m, c, code: sent.append((m, c, code)) or (True, "ok"),
            ),
        ):
            with self.assertRaises(SystemExit) as ctx:
                send_sms_module.main()
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(sent, [("from file", "chan", "999")])

    def test_main_json_failure_outputs_error_and_nonzero(self):
        buffer = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["sendsms", "hello", "chan", "77", "--json"]),
            mock.patch.object(sys, "stdout", buffer),
            mock.patch.object(send_sms_module, "send_sms", return_value=(False, "rate limited")),
        ):
            with self.assertRaises(SystemExit) as ctx:
                send_sms_module.main()
        self.assertEqual(ctx.exception.code, 1)
        payload = json.loads(buffer.getvalue())
        self.assertFalse(payload["success"])
        self.assertTrue(any("rate limited" in item for item in payload["errors"]))


class DedupStateTest(unittest.TestCase):
    """dedup_state：落盘、损坏降级、并发锁与过期清理。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_dedup_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.path = os.path.join(self.work, "alert_state.json")

    def test_load_state_missing_corrupt_and_non_dict(self):
        self.assertEqual(dedup_state.load_state(self.path), {})
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("{broken")
        self.assertEqual(dedup_state.load_state(self.path), {})
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("[1, 2]")
        self.assertEqual(dedup_state.load_state(self.path), {})

    def test_save_roundtrip_and_permissions(self):
        state = {"r:a:0": {"ts": 1.0, "cycle": 2.0}}
        self.assertTrue(dedup_state.save_state(self.path, state))
        self.assertEqual(dedup_state.load_state(self.path), state)
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        self.assertEqual(_read_text(self.path), json.dumps(state, ensure_ascii=False))

    def test_corrupt_disk_state_is_merged_as_empty_baseline(self):
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("{broken")
        self.assertTrue(dedup_state.save_state(self.path, {"mine": {"ts": 1.0}}, touched={"mine"}))
        self.assertEqual(dedup_state.load_state(self.path), {"mine": {"ts": 1.0}})

    def test_strict_read_oserror_aborts_merge_write(self):
        with mock.patch("builtins.open", side_effect=PermissionError("denied")):
            self.assertFalse(
                dedup_state.save_state(self.path, {"mine": {"ts": 1.0}}, touched={"mine"})
            )

    def test_lock_open_failure_degrades_to_unlocked_write(self):
        real_open = os.open

        def selective_open(path, *args, **kwargs):
            if str(path).endswith(".lock"):
                raise OSError("no lock")
            return real_open(path, *args, **kwargs)

        with mock.patch.object(dedup_state.os, "open", side_effect=selective_open):
            self.assertTrue(dedup_state.save_state(self.path, {"k": {"ts": 1.0}}))
        self.assertEqual(dedup_state.load_state(self.path), {"k": {"ts": 1.0}})

    def test_save_without_fcntl_still_works(self):
        with mock.patch.object(dedup_state, "fcntl", None):
            self.assertTrue(dedup_state.save_state(self.path, {"k": {"ts": 1.0}}))
        self.assertEqual(dedup_state.load_state(self.path), {"k": {"ts": 1.0}})

    def test_lock_timeout_returns_false(self):
        with (
            mock.patch.object(dedup_state.fcntl, "flock", side_effect=OSError("busy")),
            mock.patch.object(dedup_state.time, "monotonic", side_effect=[100.0, 111.0]),
            mock.patch.object(dedup_state.time, "sleep"),
        ):
            self.assertFalse(dedup_state.save_state(self.path, {"k": {"ts": 1.0}}))

    def test_replace_retries_permission_error(self):
        real_replace = os.replace
        calls = []

        def flaky(src, dst):
            calls.append((src, dst))
            if len(calls) < 3:
                raise PermissionError("busy")
            real_replace(src, dst)

        with (
            mock.patch.object(dedup_state.os, "replace", side_effect=flaky),
            mock.patch.object(dedup_state.time, "sleep") as sleep,
        ):
            self.assertTrue(dedup_state.save_state(self.path, {"k": {"ts": 1.0}}))
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleep.call_count, 2)

    def test_replace_failure_cleans_temp_file(self):
        with mock.patch.object(dedup_state.os, "replace", side_effect=OSError("boom")):
            self.assertFalse(dedup_state.save_state(self.path, {"k": {"ts": 1.0}}))
        leftovers = [name for name in os.listdir(self.work) if name.endswith(".tmp")]
        self.assertEqual(leftovers, [])
        self.assertFalse(os.path.exists(self.path))

    def test_unwritable_target_directory_returns_false(self):
        blocker = os.path.join(self.work, "blocker")
        with open(blocker, "w", encoding="utf-8") as handle:
            handle.write("x")
        self.assertFalse(
            dedup_state.save_state(os.path.join(blocker, "state.json"), {"k": {"ts": 1.0}})
        )

    def test_edge_decision_same_and_new_cycle(self):
        state = {}
        self.assertEqual(dedup_state.edge_decision(state, "k", 10.0, 100.0), (True, "new_cycle"))
        self.assertEqual(state["k"], {"ts": 10.0, "cycle": 100.0})
        self.assertEqual(dedup_state.edge_decision(state, "k", 20.0, 100.0), (False, "same_cycle"))
        self.assertEqual(dedup_state.edge_decision(state, "k", 30.0, 200.0), (True, "new_cycle"))
        self.assertEqual(state["k"], {"ts": 30.0, "cycle": 200.0})

    def test_prune_state_removes_stale_and_invalid_entries(self):
        state = {
            "stale": {"ts": 1.0},
            "fresh": {"ts": 199000.0},
            "string-ts": {"ts": "bad"},
            "none-ts": {"ts": None},
            "non-dict": "oops",
        }
        removed = dedup_state.prune_state(state, now_ts=200000.0, max_age_sec=86400)
        self.assertEqual(removed, 4)
        self.assertEqual(state, {"fresh": {"ts": 199000.0}})

    def test_prune_state_keeps_boundary(self):
        state = {"edge": {"ts": 100.0}}
        self.assertEqual(dedup_state.prune_state(state, now_ts=100.0 + 86400), 0)
        self.assertIn("edge", state)


if __name__ == "__main__":
    unittest.main()
