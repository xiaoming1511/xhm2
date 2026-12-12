# -*- coding: utf-8 -*-
"""短信告警单行处理回归测试（modules/alert/sendsms/alert.py）。

``_process_line`` 原本是一整块 18 复杂度的流程；本次拆出派生字段、阈值注入、
条件判定和发送四个辅助函数。这里逐段验证行为不变，并用 tok 行做一次端到端
触发/抑制/过期时间戳用例。
"""

import os
import sys
import time
import unittest
from datetime import datetime
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.alert.sendsms import alert


class DerivedFieldsTest(unittest.TestCase):
    def test_percent_fields(self):
        data = {"a": "3", "b": "4"}
        alert._apply_percent_fields(data, {"percent_fields": {"pct": ["a", "b"]}})
        self.assertEqual(data["pct"], 75.0)

    def test_percent_field_skipped_on_missing_or_zero(self):
        for data in ({"a": "3"}, {"a": "3", "b": "0"}, {"a": "x", "b": "4"}):
            alert._apply_percent_fields(data, {"percent_fields": {"pct": ["a", "b"]}})
            self.assertNotIn("pct", data)

    def test_float_fields(self):
        data = {"a": "1.5", "keep": "x"}
        alert._apply_float_fields(data, {"float_fields": ["a", "missing"]})
        self.assertEqual(data["a"], 1.5)
        self.assertNotIn("missing", data)
        self.assertEqual(data["keep"], "x")


class ThresholdAndConditionTest(unittest.TestCase):
    def test_inject_thresholds_returns_conditions(self):
        data = {}
        conditions = [{"check_field": "v", "threshold": "5"}, "bad"]
        rule = {"threshold": "10", "conditions": conditions}
        self.assertIs(alert._inject_thresholds(data, rule), conditions)
        self.assertEqual(data["threshold"], "10")
        self.assertEqual(data["v_threshold"], "5")
        self.assertNotIn("bad_threshold", data)

    def test_multi_condition_first_match(self):
        data = {"a": "1", "b": "7"}
        conditions = [
            {"check_field": "a", "operator": ">", "threshold": "5"},
            {"check_field": "b", "operator": ">", "threshold": "5"},
        ]
        self.assertEqual(alert._evaluate_conditions(data, {}, conditions), ("b", "7"))

    def test_single_condition_fallback(self):
        data = {"value": "20"}
        rule = {"check_field": "value", "operator": ">=", "threshold": "10"}
        self.assertEqual(alert._evaluate_conditions(data, rule, None), ("value", "20"))

    def test_condition_not_triggered(self):
        data = {"value": "1"}
        rule = {"check_field": "value", "operator": ">=", "threshold": "10"}
        self.assertIsNone(alert._evaluate_conditions(data, rule, []))


class ProcessLineTest(unittest.TestCase):
    """tok 行端到端：触发发送、周期抑制、过期时间戳。"""

    RULE = {"format": "tok", "check_field": "value", "operator": ">=", "threshold": "10"}
    CONFIG = {"format": "tok"}

    @staticmethod
    def _line(event_time):
        return "app|metric|20|{}".format(event_time)

    def test_trigger_sends_and_returns_cached_format(self):
        now = time.time()
        event_time = datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")
        sent = []

        def fake_send(message, _channel, _code):
            sent.append(message)
            return True, ""

        with (
            mock.patch.object(alert, "call_send_sms", side_effect=fake_send),
            mock.patch.object(alert, "_edge_decision", return_value=(True, "")),
            mock.patch.object(alert, "_record_send_failure") as record_failure,
        ):
            cached = alert._process_line(
                self._line(event_time), self.CONFIG, self.RULE, "v={value}", "r", None, 3600, now
            )

        self.assertEqual(sent, ["v=20"])
        self.assertEqual(cached, "%Y-%m-%d %H:%M:%S")
        record_failure.assert_not_called()

    def test_suppressed_by_dedup(self):
        now = time.time()
        event_time = datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")
        with (
            mock.patch.object(alert, "call_send_sms") as send,
            mock.patch.object(alert, "_edge_decision", return_value=(False, "同周期已发送")),
        ):
            alert._process_line(
                self._line(event_time), self.CONFIG, self.RULE, "v={value}", "r", None, 3600, now
            )
        send.assert_not_called()

    def test_too_old_timestamp_skips_send(self):
        now = time.time()
        old_time = "2000-01-01 00:00:00"
        with mock.patch.object(alert, "call_send_sms") as send:
            alert._process_line(
                self._line(old_time), self.CONFIG, self.RULE, "v={value}", "r", None, 1, now
            )
        send.assert_not_called()

    def test_render_failure_is_recorded(self):
        now = time.time()
        event_time = datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")
        with (
            mock.patch.object(alert, "_edge_decision", return_value=(True, "")),
            mock.patch.object(alert, "_record_send_failure") as record_failure,
        ):
            alert._process_line(
                self._line(event_time),
                self.CONFIG,
                self.RULE,
                "v={missing}",
                "r",
                None,
                3600,
                now,
            )
        record_failure.assert_called_once()


if __name__ == "__main__":
    unittest.main()
