#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""file_check_monitor 关键路径测试（check_files + output_store）。

全部外部边界（远程 ansible、时间、配置目录）均被 mock / 固定，不联网、
不依赖本机环境，临时目录一律用 tempfile 并清理。断言集中在用户可见行为：
结果行字段、中文文案、写入文件内容、退出码与汇总统计。
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, time, timedelta
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common.exceptions import ValidationError
from modules.monitor.file_check_monitor import check_files, output_store

NOW = datetime(2026, 11, 23, 10, 0, 0)


def _rule(**overrides):
    """构造一条合法规则的快捷方法。"""
    rule = {
        "enabled": True,
        "name": "检查项",
        "app_name": "APP",
        "target": "",
        "check_dir": "/data/logs",
        "pattern": "prefix_{date}.log",
        "date_days_ago": 0,
        "expected": 1,
        "operator": "==",
    }
    rule.update(overrides)
    return rule


class _TempDirMixin:
    """提供自动清理的临时目录。"""

    def make_tempdir(self, prefix="xhm_test_fc_"):
        path = tempfile.mkdtemp(prefix=prefix)
        self.addCleanup(_rmtree_quiet, path)
        return path


def _rmtree_quiet(path):
    import shutil

    shutil.rmtree(path, ignore_errors=True)


def _touch(path, content=""):
    """创建/覆盖一个文本文件（测试夹具）。"""
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)
    return path


@contextlib.contextmanager
def _patched_output_dir(path):
    """把 config.OUTPUT_DIR 指向临时目录（模块用 PEP 562 惰性属性）。"""
    with mock.patch("modules.monitor.file_check_monitor.config.OUTPUT_DIR", str(path), create=True):
        yield str(path)


# ============================================================
# output_store
# ============================================================


class WriteResultsTest(_TempDirMixin, unittest.TestCase):
    """结果落盘：JSON 行格式、覆盖、空结果与非法日期。"""

    def setUp(self):
        self.dir = self.make_tempdir()
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(os.environ, {"XHM_OUTPUT_ENCODING": "utf-8"}).start()

    def _read(self, path):
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()

    def test_writes_one_json_object_per_line(self):
        rows = [
            {"name": "中文项", "status": "1", "file_count": 2},
            {"name": "second", "status": "0"},
        ]
        with _patched_output_dir(self.dir):
            path = output_store.write_results(rows, "20261122")
        self.assertEqual(path, os.path.join(self.dir, "file_check_20261122.txt"))
        text = self._read(path)
        self.assertTrue(text.endswith("\n"))
        lines = text.splitlines()
        self.assertEqual(len(lines), 2)
        # ensure_ascii=False：中文按原字符落盘，而不是 \uXXXX
        self.assertIn("中文项", text)
        self.assertEqual(json.loads(lines[0]), rows[0])
        self.assertEqual(json.loads(lines[1]), rows[1])

    def test_empty_rows_creates_empty_file(self):
        with _patched_output_dir(self.dir):
            path = output_store.write_results([], "20261122")
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(self._read(path), "")

    def test_second_write_replaces_previous_content(self):
        with _patched_output_dir(self.dir):
            path = output_store.write_results([{"a": 1}, {"a": 2}], "20261122")
            output_store.write_results([{"a": 3}], "20261122")
        self.assertEqual([json.loads(x) for x in self._read(path).splitlines()], [{"a": 3}])

    def test_invalid_date_rejected_before_touching_disk(self):
        bad_values = ["", "2026-11-22", "2026112", "202611221", "../20261122", "abcdefgh", None]
        with _patched_output_dir(self.dir):
            for value in bad_values:
                with self.assertRaises(ValueError) as ctx:
                    output_store.write_results([], value)
                self.assertIn("8 位数字", str(ctx.exception))
        self.assertEqual(os.listdir(self.dir), [])

    def test_concurrent_writes_never_leave_partial_json(self):
        """原子替换：并发写同一个文件，读者看到的始终是完整的一批行。"""
        barrier = threading.Barrier(2)

        def worker(marker):
            rows = [{"marker": marker, "i": i} for i in range(5)]
            barrier.wait()
            for _ in range(10):
                output_store.write_results(rows, "20261122")

        with _patched_output_dir(self.dir):
            threads = [threading.Thread(target=worker, args=(m,)) for m in ("a", "b")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            text = self._read(os.path.join(self.dir, "file_check_20261122.txt"))
        parsed = [json.loads(line) for line in text.splitlines()]
        self.assertEqual(len(parsed), 5)
        self.assertEqual(len({row["marker"] for row in parsed}), 1)
        self.assertEqual([row["i"] for row in parsed], list(range(5)))


class PruneOutputsTest(_TempDirMixin, unittest.TestCase):
    """历史清理：只删严格命名且确实过期的文件，失败静默。"""

    def setUp(self):
        self.dir = self.make_tempdir()

    def _make(self, days_ago):
        stamp = (datetime.now() - timedelta(days=days_ago)).strftime("%Y%m%d")
        path = os.path.join(self.dir, "file_check_{}.txt".format(stamp))
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{}\n")
        return path

    def test_keeps_files_inside_retention_window(self):
        keep = [self._make(0), self._make(1), self._make(6), self._make(7)]
        old = [self._make(8), self._make(30)]
        with _patched_output_dir(self.dir):
            output_store.prune_outputs(7)
        for path in keep:
            self.assertTrue(os.path.exists(path), path)
        for path in old:
            self.assertFalse(os.path.exists(path), path)

    def test_non_matching_names_are_untouched(self):
        names = [
            "file_check_2026-01-01.txt",
            "file_check_2026010.txt",
            "notes.txt",
            "file_check_20260101.txt.bak",
        ]
        for name in names:
            with open(os.path.join(self.dir, name), "w", encoding="utf-8") as handle:
                handle.write("x")
        # 名称匹配但日期非法（13 月）也要跳过而不是删掉
        invalid = os.path.join(self.dir, "file_check_20261340.txt")
        with open(invalid, "w", encoding="utf-8") as handle:
            handle.write("x")
        with _patched_output_dir(self.dir):
            output_store.prune_outputs(7)
        for name in names:
            self.assertTrue(os.path.exists(os.path.join(self.dir, name)), name)
        self.assertTrue(os.path.exists(invalid))

    def test_invalid_keep_days_falls_back_to_seven(self):
        fresh = self._make(1)
        stale = self._make(9)
        with _patched_output_dir(self.dir):
            output_store.prune_outputs("not-a-number")
            self.assertTrue(os.path.exists(fresh))
            self.assertFalse(os.path.exists(stale))
            # None 同样不可 int()，按 7 天处理
            fresh2 = self._make(3)
            output_store.prune_outputs(None)
            self.assertTrue(os.path.exists(fresh2))

    def test_non_positive_keep_days_disables_pruning(self):
        old = self._make(100)
        with _patched_output_dir(self.dir):
            output_store.prune_outputs(0)
            self.assertTrue(os.path.exists(old))
            output_store.prune_outputs(-5)
            self.assertTrue(os.path.exists(old))

    def test_delete_failure_is_suppressed(self):
        stale = self._make(30)
        with (
            _patched_output_dir(self.dir),
            mock.patch.object(
                output_store.os, "remove", side_effect=OSError("permission denied")
            ) as remover,
        ):
            output_store.prune_outputs(7)
        remover.assert_called_once_with(stale)
        self.assertTrue(os.path.exists(stale))

    def test_missing_output_dir_is_noop(self):
        missing = os.path.join(self.dir, "does-not-exist")
        with _patched_output_dir(missing):
            output_store.prune_outputs(7)  # 不应抛异常


# ============================================================
# 配置加载与字段体检
# ============================================================


class LoadRulesTest(_TempDirMixin, unittest.TestCase):
    """配置解析：缺文件、非数组、空规则、过滤 disabled 与字段告警。"""

    def _write(self, data):
        path = os.path.join(self.make_tempdir(), "config.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
        return path

    def test_missing_file_raises_filenotfound(self):
        missing = os.path.join(self.make_tempdir(), "nope.json")
        with self.assertRaises(FileNotFoundError) as ctx:
            check_files._load_rules(missing)
        self.assertIn("配置文件不存在", str(ctx.exception))

    def test_non_array_rejected(self):
        path = self._write({"name": "not-a-list"})
        with self.assertRaises(ValueError) as ctx:
            check_files._load_rules(path)
        self.assertIn("必须是 JSON 数组", str(ctx.exception))

    def test_empty_or_all_disabled_rejected_with_chinese_message(self):
        for data in ([], [_rule(enabled=False)]):
            path = self._write(data)
            with self.assertRaises(ValidationError) as ctx:
                check_files._load_rules(path)
            self.assertIn("未启用任何规则", str(ctx.exception))
            self.assertIn("请检查配置", str(ctx.exception))

    def test_disabled_rules_filtered_and_default_enabled(self):
        enabled = _rule(name="on")
        path = self._write([enabled, _rule(enabled=False, name="off"), _rule(name="implicit")])
        # 去掉显式 enabled 键，验证默认视为启用
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        del data[2]["enabled"]
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)

        rules = check_files._load_rules(path)
        self.assertEqual([r["name"] for r in rules], ["on", "implicit"])

    def test_invalid_field_and_not_before_are_reported(self):
        path = self._write(
            [
                _rule(name="missing-dir", check_dir=""),
                _rule(name="bad-op", operator="~"),
                _rule(name="bad-expected", expected="abc"),
                _rule(name="bad-not-before", not_before="25:99"),
            ]
        )
        buffer = io.StringIO()
        with mock.patch.object(check_files, "safe_print", side_effect=buffer.write):
            rules = check_files._load_rules(path)
        self.assertEqual(len(rules), 4)
        output = buffer.getvalue()
        self.assertIn("missing-dir", output)
        self.assertIn("缺少必填项 check_dir", output)
        self.assertIn("bad-op", output)
        self.assertIn("operator 非法", output)
        self.assertIn("expected 不是整数", output)
        self.assertIn("bad-not-before", output)
        self.assertIn("not_before 格式非法", output)


class RuleConfigErrorTest(unittest.TestCase):
    """单条规则字段合法性：返回可读错误或 None。"""

    def test_valid_rule_returns_none(self):
        self.assertIsNone(check_files._rule_config_error(_rule()))

    def test_required_string_fields(self):
        for field in ("check_dir", "pattern"):
            for value in ("", "   ", None, 123):
                error = check_files._rule_config_error(_rule(**{field: value}))
                self.assertIn(field, error)
                self.assertIn("缺少必填项", error)

    def test_operator_validation(self):
        self.assertIn("operator 非法", check_files._rule_config_error(_rule(operator="~")))

    def test_expected_required_and_integer(self):
        rule = _rule()
        del rule["expected"]
        self.assertIn("缺少必填项 expected", check_files._rule_config_error(rule))
        self.assertIn("expected 不是整数", check_files._rule_config_error(_rule(expected="x")))
        # 字符串数字可接受（配置由 JSON 读取时常见）
        self.assertIsNone(check_files._rule_config_error(_rule(expected="3")))


# ============================================================
# 纯函数：日期、模式、比较、预览
# ============================================================


class RuleHelpersTest(unittest.TestCase):
    def test_format_pattern_substitutes_date_only(self):
        self.assertEqual(
            check_files._format_pattern("a_{date}_b_{date}.log", "20261122"),
            "a_20261122_b_20261122.log",
        )
        self.assertEqual(
            check_files._format_pattern("no-placeholder", "20261122"), "no-placeholder"
        )

    def test_rule_date_defaults_to_yesterday_and_handles_invalid(self):
        self.assertEqual(check_files._rule_date({}, NOW), "20261122")
        self.assertEqual(check_files._rule_date({"date_days_ago": 0}, NOW), "20261123")
        self.assertEqual(check_files._rule_date({"date_days_ago": "x"}, NOW), "20261122")

    def test_defer_threshold_parsing(self):
        self.assertEqual(check_files._defer_threshold({"not_before": "09:30"}), time(9, 30))
        self.assertIsNone(check_files._defer_threshold({}))
        self.assertIsNone(check_files._defer_threshold({"not_before": "  "}))
        self.assertIsNone(check_files._defer_threshold({"not_before": "9"}))
        self.assertIsNone(check_files._defer_threshold({"not_before": "25:00"}))
        self.assertIsNone(check_files._defer_threshold({"not_before": None}))

    def test_is_deferred_compares_current_time(self):
        rule = {"not_before": "12:00"}
        self.assertTrue(check_files._is_deferred(rule, datetime(2026, 11, 23, 11, 59)))
        self.assertFalse(check_files._is_deferred(rule, datetime(2026, 11, 23, 12, 0)))
        self.assertFalse(check_files._is_deferred({}, NOW))

    def test_norm_expected_and_operator(self):
        self.assertEqual(check_files._norm_expected({"expected": "4"}), 4)
        self.assertEqual(check_files._norm_expected({"expected": "bad"}), 0)
        self.assertEqual(check_files._norm_expected({}), 0)
        self.assertEqual(check_files._norm_operator({"operator": ">="}), ">=")
        self.assertEqual(check_files._norm_operator({"operator": "~"}), "==")
        self.assertEqual(check_files._norm_operator({}), "==")

    def test_evaluate_all_operators(self):
        cases = [
            ("==", 2, 2, check_files.STATUS_OK),
            ("!=", 2, 1, check_files.STATUS_OK),
            (">", 3, 2, check_files.STATUS_OK),
            (">=", 2, 2, check_files.STATUS_OK),
            ("<", 1, 2, check_files.STATUS_OK),
            ("<=", 2, 2, check_files.STATUS_OK),
            ("==", 1, 2, check_files.STATUS_BIZ_FAIL),
        ]
        for operator, actual, expected, want_status in cases:
            status, message = check_files._evaluate(
                {"operator": operator, "expected": expected}, actual
            )
            self.assertEqual(status, want_status, (operator, actual, expected))
            if want_status == check_files.STATUS_OK:
                self.assertEqual(message, "正常")
            else:
                self.assertEqual(message, "文件数 1 == 期望 2")

    def test_files_preview(self):
        self.assertEqual(check_files._files_preview([]), "(无)")
        self.assertEqual(check_files._files_preview(["/a/1.log", "/a/2.log"]), "1.log, 2.log")
        many = ["/a/f{}.log".format(i) for i in range(7)]
        self.assertEqual(
            check_files._files_preview(many), "f0.log, f1.log, f2.log, f3.log, f4.log, ... 等 7 个"
        )

    def test_build_result_row_full_shape(self):
        row = check_files._build_result_row(
            _rule(name="N", app_name="A"),
            "2026-11-23 10:00:00",
            "local",
            ["/data/x/a.log", "/data/x/b.log"],
            check_files.STATUS_BIZ_FAIL,
            "文件数 2 == 期望 3",
            "20261123",
        )
        self.assertEqual(
            row,
            {
                "event_time": "2026-11-23 10:00:00",
                "app_name": "A",
                "name": "N",
                "ip": "local",
                "status": "0",
                "message": "文件数 2 == 期望 3",
                "deferred": False,
                "check_date": "20261123",
                "file_count": 2,
                "expected_count": 1,
                "operator": "==",
                "actual_files": ["a.log", "b.log"],
                "actual_files_preview": "a.log, b.log",
                "module": "file_check_monitor",
            },
        )

    def test_prepare_context_joins_dir_and_pattern(self):
        context = check_files._prepare_context(
            _rule(check_dir="/data", pattern="p_{date}.log"), NOW
        )
        self.assertEqual(context["check_date"], "20261123")
        self.assertEqual(context["full_pattern"], os.path.join("/data", "p_20261123.log"))
        self.assertEqual(context["label"], "local")
        # None 字段兜底为空串，交给配置校验报缺项
        none_context = check_files._prepare_context({"pattern": None, "check_dir": None}, NOW)
        self.assertEqual(none_context["check_dir"], "")
        self.assertEqual(none_context["pattern"], "")


# ============================================================
# 采集：本地 / 远程 / target 解析
# ============================================================


class ResolveTargetTest(unittest.TestCase):
    def test_blank_target_is_local(self):
        self.assertEqual(check_files._resolve_target(""), (None, "local"))
        self.assertEqual(check_files._resolve_target("   "), (None, "local"))
        self.assertEqual(check_files._resolve_target(None), (None, "local"))

    def test_remote_target_delegates_to_host_target(self):
        with mock.patch(
            "common.host_target.resolve_host_target", return_value=("jara1", "jara1")
        ) as resolver:
            self.assertEqual(check_files._resolve_target("jara1"), ("jara1", "jara1"))
        resolver.assert_called_once_with("jara1")

    def test_unresolvable_target_propagates_valueerror(self):
        with mock.patch(
            "common.host_target.resolve_host_target", side_effect=ValueError("组内多台主机")
        ):
            with self.assertRaises(ValueError):
                check_files._resolve_target("group")


class CollectLocalTest(_TempDirMixin, unittest.TestCase):
    def test_missing_dir_is_environment_error(self):
        missing = os.path.join(self.make_tempdir(), "nope")
        context = {
            "check_dir": missing,
            "full_pattern": os.path.join(missing, "*.log"),
            "label": "local",
            "check_date": "20261123",
        }
        files, err, label, date = check_files._collect_local(context)
        self.assertEqual(files, [])
        self.assertIn("目录不可达", err)
        self.assertIn(missing, err)
        self.assertEqual((label, date), ("local", "20261123"))

    def test_glob_results_sorted(self):
        directory = self.make_tempdir()
        for name in ("b.log", "a.log", "c.txt"):
            _touch(os.path.join(directory, name))
        context = {
            "check_dir": directory,
            "full_pattern": os.path.join(directory, "*.log"),
            "label": "local",
            "check_date": "20261123",
        }
        files, err, _label, _date = check_files._collect_local(context)
        self.assertIsNone(err)
        self.assertEqual([os.path.basename(p) for p in files], ["a.log", "b.log"])

    def test_glob_oserror_becomes_execution_error(self):
        directory = self.make_tempdir()
        context = {
            "check_dir": directory,
            "full_pattern": os.path.join(directory, "*.log"),
            "label": "local",
            "check_date": "20261123",
        }
        with mock.patch.object(check_files.glob_mod, "glob", side_effect=OSError("io error")):
            files, err, _label, _date = check_files._collect_local(context)
        self.assertEqual(files, [])
        self.assertIn("执行异常", err)
        self.assertIn("io error", err)


class CollectRemoteTest(unittest.TestCase):
    """远程采集：单主机直连与多主机并发，错误按主机隔离。"""

    def _context(self, check_dir="/data"):
        return {"check_dir": check_dir, "label": "host", "check_date": "20261123"}

    def test_single_host_runs_inline_and_rewrites_nodir(self):
        collected = {}
        groups = {"jara1": [(0, self._context("/data/a")), (1, self._context("/data/b"))]}

        def fake_batch(target, items, quiet=False):
            return {0: (["/data/a/x.log"], None), 1: ([], "目录不可达")}

        with mock.patch(
            "modules.monitor.file_check_monitor.remote_batch.check_remote_batch",
            side_effect=fake_batch,
        ) as batch:
            check_files._collect_remote(groups, collected, json_mode=True)
        batch.assert_called_once()
        self.assertEqual(collected[0], (["/data/a/x.log"], None, "host", "20261123"))
        self.assertEqual(collected[1][1], "目录不可达: /data/b")

    def test_missing_rule_in_batch_reports_not_collected(self):
        collected = {}
        groups = {"jara1": [(0, self._context()), (1, self._context())]}
        with mock.patch(
            "modules.monitor.file_check_monitor.remote_batch.check_remote_batch",
            return_value={0: ([], None)},
        ):
            check_files._collect_remote(groups, collected, json_mode=True)
        self.assertIn("未获取到远程输出", collected[1][1])

    def test_multi_host_isolation_and_progress_line(self):
        collected = {}
        groups = {
            "ok": [(0, self._context())],
            "raises": [(1, self._context())],
            "nodir": [(2, self._context("/x"))],
        }

        def fake_batch(target, items, quiet=False):
            if target == "raises":
                raise RuntimeError("worker boom")
            if target == "nodir":
                return {2: ([], "目录不可达")}
            return {0: (["f.log"], None)}

        buffer = io.StringIO()
        with (
            mock.patch(
                "modules.monitor.file_check_monitor.remote_batch.check_remote_batch",
                side_effect=fake_batch,
            ),
            mock.patch("common.utils.get_dynamic_parallel_count", return_value=2),
            mock.patch.object(check_files, "safe_print", side_effect=buffer.write),
        ):
            check_files._collect_remote(groups, collected, json_mode=False)

        self.assertEqual(collected[0][0], ["f.log"])
        self.assertIn("worker boom", collected[1][1])
        self.assertEqual(collected[2][1], "目录不可达: /x")
        self.assertIn("并发", buffer.getvalue())

    def test_json_mode_suppresses_progress_line(self):
        collected = {}
        groups = {"h1": [(0, self._context())], "h2": [(1, self._context())]}
        buffer = io.StringIO()
        with (
            mock.patch(
                "modules.monitor.file_check_monitor.remote_batch.check_remote_batch",
                return_value={0: ([], None), 1: ([], None)},
            ),
            mock.patch("common.utils.get_dynamic_parallel_count", return_value=2),
            mock.patch.object(check_files, "safe_print", side_effect=buffer.write),
        ):
            check_files._collect_remote(groups, collected, json_mode=True)
        self.assertEqual(buffer.getvalue(), "")


class CollectResultsTest(_TempDirMixin, unittest.TestCase):
    def test_local_remote_and_target_error_are_aggregated(self):
        directory = self.make_tempdir()
        _touch(os.path.join(directory, "a.log"))
        rules = [
            _rule(check_dir=directory, pattern="*.log", expected=1),
            _rule(target="jara1", name="remote", check_dir="/data", pattern="*.log"),
            _rule(target="bad-group", name="bad"),
        ]

        def fake_resolve(target):
            if target == "bad-group":
                raise ValueError("组内多台主机")
            return target, "jara1"

        with (
            mock.patch.object(
                check_files,
                "_resolve_target",
                side_effect=lambda t: (None, "local") if not t else fake_resolve(t),
            ),
            mock.patch(
                "modules.monitor.file_check_monitor.remote_batch.check_remote_batch",
                return_value={1: (["/data/x.log"], None)},
            ),
        ):
            collected = check_files._collect_results(rules, NOW, json_mode=True)

        self.assertEqual(len(collected[0][0]), 1)
        self.assertEqual(collected[1][0], ["/data/x.log"])
        self.assertEqual(collected[1][2], "jara1")
        self.assertIn("target 解析失败", collected[2][1])
        self.assertIn("组内多台主机", collected[2][1])
        self.assertEqual(collected[2][2], "bad-group")


# ============================================================
# 判定与输出行
# ============================================================


class BuildRowTest(unittest.TestCase):
    def test_config_error_becomes_env_fail(self):
        row = check_files._build_row(
            _rule(check_dir=""), NOW, "2026-11-23 10:00:00", [], "20261123", "local"
        )
        self.assertEqual(row["status"], check_files.STATUS_ENV_FAIL)
        self.assertIn("规则配置错误", row["message"])
        self.assertIn("check_dir", row["message"])

    def test_success_and_business_failure_messages(self):
        ok = check_files._build_row(_rule(expected=1), NOW, "t", ["a.log"], "20261123", "local")
        self.assertEqual(ok["status"], check_files.STATUS_OK)
        self.assertEqual(ok["message"], "正常")
        bad = check_files._build_row(_rule(expected=2), NOW, "t", ["a.log"], "20261123", "local")
        self.assertEqual(bad["status"], check_files.STATUS_BIZ_FAIL)
        self.assertEqual(bad["message"], "文件数 1 == 期望 2")

    def test_deferred_when_before_threshold_and_short(self):
        rule = _rule(expected=2, not_before="12:00")
        row = check_files._build_row(rule, NOW, "t", ["a.log"], "20261123", "local")
        self.assertEqual(row["status"], check_files.STATUS_OK)
        self.assertTrue(row["deferred"])
        self.assertIn("未到判定时刻", row["message"])
        self.assertIn("当前文件数 1，期望 == 2", row["message"])

    def test_not_deferred_after_threshold_or_when_enough(self):
        after = check_files._build_row(
            _rule(expected=2, not_before="08:00"), NOW, "t", ["a.log"], "20261123", "local"
        )
        self.assertFalse(after["deferred"])
        self.assertEqual(after["status"], check_files.STATUS_BIZ_FAIL)

        enough = check_files._build_row(
            _rule(expected=1, not_before="12:00"), NOW, "t", ["a.log"], "20261123", "local"
        )
        self.assertFalse(enough["deferred"])
        self.assertEqual(enough["status"], check_files.STATUS_OK)


class PrintRowTest(unittest.TestCase):
    def _row(self, **overrides):
        row = {
            "status": check_files.STATUS_BIZ_FAIL,
            "name": "检查项",
            "file_count": 0,
            "expected_count": 2,
            "message": "文件数 0 == 期望 2",
            "deferred": False,
        }
        row.update(overrides)
        return row

    def test_text_mode_prints_tag_counts_and_message(self):
        buffer = io.StringIO()
        with mock.patch.object(check_files, "safe_print", side_effect=buffer.write):
            check_files._print_row(self._row(), json_mode=False)
        output = buffer.getvalue()
        self.assertIn("[异常]", output)
        self.assertIn("检查项", output)
        self.assertIn("文件数=0 期望=2", output)
        self.assertIn("文件数 0 == 期望 2", output)

    def test_deferred_row_uses_pending_tag(self):
        buffer = io.StringIO()
        with mock.patch.object(check_files, "safe_print", side_effect=buffer.write):
            check_files._print_row(
                self._row(status=check_files.STATUS_OK, deferred=True), json_mode=False
            )
        self.assertIn("[待生成]", buffer.getvalue())

    def test_json_mode_prints_nothing(self):
        buffer = io.StringIO()
        with mock.patch.object(check_files, "safe_print", side_effect=buffer.write):
            check_files._print_row(self._row(), json_mode=True)
        self.assertEqual(buffer.getvalue(), "")


class RunRulesTest(unittest.TestCase):
    def test_error_and_success_rows_keep_rule_order(self):
        rules = [_rule(name="first"), _rule(name="second")]
        collected = {
            0: ([], "目录不可达: /x", "local", "20261123"),
            1: (["a.log"], None, "local", "20261123"),
        }
        printed = []
        with (
            mock.patch.object(check_files, "_collect_results", return_value=collected),
            mock.patch.object(
                check_files, "_print_row", side_effect=lambda row, _json: printed.append(row)
            ),
        ):
            rows = check_files._run_rules(rules, NOW, "t", json_mode=True)
        self.assertEqual([row["name"] for row in rows], ["first", "second"])
        self.assertEqual(rows[0]["status"], check_files.STATUS_ENV_FAIL)
        self.assertIn("目录不可达", rows[0]["message"])
        self.assertEqual(rows[1]["status"], check_files.STATUS_OK)
        self.assertEqual(len(printed), 2)


class _FakeFormatter:
    """最小 formatter 桩：记录数据/错误并返回预设退出码。"""

    def __init__(self, code=0):
        self.code = code
        self.data = None
        self.errors = []

    def set_data(self, data):
        self.data = data

    def add_error(self, message):
        self.errors.append(message)

    def output_result(self):
        return self.code


class FinalizeResultsTest(unittest.TestCase):
    def test_abnormal_rows_exit_one_and_add_error(self):
        fmt = _FakeFormatter(code=0)
        rows = [
            {"status": check_files.STATUS_OK},
            {"status": check_files.STATUS_BIZ_FAIL},
            {"status": check_files.STATUS_ENV_FAIL},
        ]
        with self.assertRaises(SystemExit) as ctx:
            check_files._finalize_results(fmt, rows, "/out.txt", json_mode=True)
        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(fmt.data["total"], 3)
        self.assertEqual(fmt.data["abnormal"], 2)
        self.assertEqual(fmt.data["output_file"], "/out.txt")
        self.assertEqual(fmt.errors, ["存在 2 项异常"])

    def test_clean_rows_use_formatter_exit_code(self):
        fmt = _FakeFormatter(code=0)
        with self.assertRaises(SystemExit) as ctx:
            check_files._finalize_results(
                fmt, [{"status": check_files.STATUS_OK}], "/out.txt", json_mode=True
            )
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(fmt.errors, [])

    def test_text_mode_prints_summary_with_abnormal_count(self):
        fmt = _FakeFormatter(code=0)
        buffer = io.StringIO()
        with mock.patch.object(check_files, "safe_print", side_effect=buffer.write):
            with self.assertRaises(SystemExit):
                check_files._finalize_results(
                    fmt, [{"status": check_files.STATUS_BIZ_FAIL}], "/o.txt", json_mode=False
                )
        self.assertIn("监控完成 (存在 1 项异常)", buffer.getvalue())

    def test_text_mode_clean_summary(self):
        fmt = _FakeFormatter(code=0)
        buffer = io.StringIO()
        with mock.patch.object(check_files, "safe_print", side_effect=buffer.write):
            with self.assertRaises(SystemExit):
                check_files._finalize_results(
                    fmt, [{"status": check_files.STATUS_OK}], "/o.txt", json_mode=False
                )
        self.assertIn("[+] 监控完成", buffer.getvalue())


# ============================================================
# main 入口集成（本地规则、真实落盘、退出码）
# ============================================================


class MainIntegrationTest(_TempDirMixin, unittest.TestCase):
    def setUp(self):
        self.output_dir = self.make_tempdir(prefix="xhm_test_fc_out_")
        self.config_dir = self.make_tempdir(prefix="xhm_test_fc_cfg_")
        patcher = mock.patch(
            "modules.monitor.file_check_monitor.config.OUTPUT_DIR",
            self.output_dir,
            create=True,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        retention = mock.patch(
            "modules.monitor.file_check_monitor.config.OUTPUT_RETENTION_DAYS",
            7,
            create=True,
        )
        retention.start()
        self.addCleanup(retention.stop)
        encoding = mock.patch.dict(os.environ, {"XHM_OUTPUT_ENCODING": "utf-8"})
        encoding.start()
        self.addCleanup(encoding.stop)

    def _write_config(self, rules):
        path = os.path.join(self.config_dir, "config.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(rules, handle, ensure_ascii=False)
        return path

    def _run(self, config_path, *extra):
        argv = ["check_files.py", config_path, *list(extra)]
        stdout = io.StringIO()
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(stdout):
            with self.assertRaises(SystemExit) as ctx:
                check_files.main()
        return ctx.exception.code, stdout.getvalue()

    def _output_rows(self):
        names = [n for n in os.listdir(self.output_dir) if n.startswith("file_check_")]
        self.assertEqual(len(names), 1, names)
        with open(os.path.join(self.output_dir, names[0]), encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_local_rule_success_writes_result_and_exits_zero(self):
        source = self.make_tempdir()
        _touch(os.path.join(source, "a.log"))
        config = self._write_config(
            [_rule(check_dir=source, pattern="*.log", expected=1, name="本地巡检")]
        )

        code, output = self._run(config, "--json")

        # --json 下 fmt.add_error 只在有异常时调用；这里异常为 0
        self.assertEqual(code, 0)
        rows = self._output_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "本地巡检")
        self.assertEqual(rows[0]["status"], check_files.STATUS_OK)
        self.assertEqual(rows[0]["file_count"], 1)
        self.assertEqual(rows[0]["actual_files"], ["a.log"])
        self.assertEqual(rows[0]["module"], "file_check_monitor")
        payload = json.loads(output)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["data"]["total"], 1)
        self.assertEqual(payload["data"]["abnormal"], 0)

    def test_business_failure_exits_one_and_reports_json_error(self):
        source = self.make_tempdir()
        config = self._write_config(
            [_rule(check_dir=source, pattern="*.log", expected=2, name="缺文件")]
        )

        code, output = self._run(config, "--json")

        self.assertEqual(code, 1)
        payload = json.loads(output)
        self.assertFalse(payload["success"])
        self.assertEqual(payload["data"]["abnormal"], 1)
        self.assertIn("存在 1 项异常", payload["errors"])
        rows = self._output_rows()
        self.assertEqual(rows[0]["status"], check_files.STATUS_BIZ_FAIL)
        self.assertEqual(rows[0]["message"], "文件数 0 == 期望 2")
        self.assertEqual(rows[0]["actual_files_preview"], "(无)")

    def test_text_mode_prints_rows_and_summary(self):
        source = self.make_tempdir()
        _touch(os.path.join(source, "a.log"))
        config = self._write_config(
            [_rule(check_dir=source, pattern="*.log", expected=1, name="文本巡检")]
        )

        code, output = self._run(config)

        self.assertEqual(code, 0)
        self.assertIn("文件存在性监控开始", output)
        self.assertIn("[正常] 文本巡检: 文件数=1 期望=1 正常", output)
        self.assertIn("[+] 监控完成", output)
        self.assertIn("结果已写入", output)

    def test_unreachable_dir_is_environment_failure(self):
        missing = os.path.join(self.make_tempdir(), "nope")
        config = self._write_config(
            [_rule(check_dir=missing, pattern="*.log", expected=1, name="目录缺失")]
        )
        code, _output = self._run(config, "--json")
        self.assertEqual(code, 1)
        rows = self._output_rows()
        self.assertEqual(rows[0]["status"], check_files.STATUS_ENV_FAIL)
        self.assertIn("目录不可达", rows[0]["message"])

    def test_missing_config_file_exits_two_with_business_error(self):
        missing = os.path.join(self.config_dir, "nope.json")
        stdout = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["check_files.py", missing]),
            contextlib.redirect_stdout(stdout),
        ):
            with self.assertRaises(SystemExit) as ctx:
                check_files.main()
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("业务错误", stdout.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
