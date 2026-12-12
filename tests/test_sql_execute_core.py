#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""execute_sql 入口关键路径：配置加载、单/多任务执行、失败汇总与退出码。

所有外部边界（锁、mysql 子进程、调度状态、格式化器）都在用例内 mock，
不连数据库、不写仓库目录，断言集中在用户可见的结果条目 / 输出 / 退出码。
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from common.exceptions import FileOperationError, ValidationError
from modules.sql.execute_sql import execute_sql as entry


def _run_stdout(callable_obj, *args, **kwargs):
    """执行 callable 并返回 (返回值, stdout 文本)。"""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        result = callable_obj(*args, **kwargs)
    return result, buffer.getvalue()


class DynamicParamsTest(unittest.TestCase):
    """时间占位符：默认今天、显式 --date、非法日期回退。"""

    def test_defaults_are_today(self):
        params = entry.get_dynamic_params()
        self.assertRegex(params["today"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertRegex(params["tomorrow"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertTrue(params["month_first_day"].endswith("-01"))
        self.assertRegex(params["now"], r"^\d{4}-\d{2}-\d{2}_\d{4}$")

    def test_target_date_used(self):
        params = entry.get_dynamic_params("2026-03-05")
        self.assertEqual(params["today"], "2026-03-05")
        self.assertEqual(params["tomorrow"], "2026-03-06")
        self.assertEqual(params["month_first_day"], "2026-03-01")

    def test_invalid_date_warns_and_falls_back(self):
        params, out = _run_stdout(entry.get_dynamic_params, "not-a-date")
        self.assertIn("日期格式错误", out)
        self.assertRegex(params["today"], r"^\d{4}-\d{2}-\d{2}$")


class LoadTasksTest(unittest.TestCase):
    """任务配置加载：单对象、数组、非法 JSON、根节点类型错误。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_load_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def _write(self, name, text):
        path = os.path.join(self.work, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_missing_file_raises(self):
        with self.assertRaises(FileOperationError) as ctx:
            entry._load_tasks(os.path.join(self.work, "nope.json"))
        self.assertIn("找不到指定的文件", str(ctx.exception))

    def test_single_object_is_wrapped(self):
        path = self._write("one.json", json.dumps({"sql": "SELECT 1", "output_path": "/tmp/a.txt"}))
        tasks, out = _run_stdout(entry._load_tasks, path)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["sql"], "SELECT 1")
        self.assertIn("单个对象配置", out)

    def test_list_returned_as_is(self):
        payload = [{"sql": "SELECT 1"}, {"sql": "SELECT 2"}]
        tasks = entry._load_tasks(self._write("list.json", json.dumps(payload)))
        self.assertEqual(len(tasks), 2)

    def test_invalid_json_returns_empty_with_guide(self):
        path = self._write("bad.json", "{not json")
        tasks, out = _run_stdout(entry._load_tasks, path)
        self.assertEqual(tasks, [])
        self.assertIn("解析失败", out)
        self.assertIn("当前可用任务类型", out)

    def test_scalar_root_raises(self):
        path = self._write("scalar.json", "123")
        with self.assertRaises(FileOperationError) as ctx:
            entry._load_tasks(path)
        self.assertIn("根节点必须是对象或列表", str(ctx.exception))

    def test_decode_failure_raises(self):
        path = self._write("enc.json", "{}")
        with mock.patch.object(entry, "read_text_auto", side_effect=UnicodeError("bad")):
            with self.assertRaises(FileOperationError) as ctx:
                entry._load_tasks(path)
        self.assertIn("无法识别文件编码", str(ctx.exception))


class UsageGuideTest(unittest.TestCase):
    def test_lists_registered_task_types(self):
        _, out = _run_stdout(entry.print_usage_guide)
        self.assertIn("配置校验失败", out)
        self.assertIn("select", out)
        self.assertIn("dump", out)
        self.assertIn("clickhouse", out)


class ResolveConfigPathTest(unittest.TestCase):
    def test_delegates_and_returns_path(self):
        with mock.patch.object(
            entry, "resolve_config_path_shared", return_value="/abs/tasks.json"
        ) as shared:
            self.assertEqual(entry.resolve_config_path("tasks.json"), "/abs/tasks.json")
        self.assertEqual(shared.call_args.kwargs["label"], "任务配置文件")
        self.assertTrue(shared.call_args.kwargs["required"])

    def test_missing_argument_raises(self):
        with self.assertRaises(ValidationError):
            entry.resolve_config_path(None)


class CheckCronSkipTest(unittest.TestCase):
    def test_skip_when_not_due(self):
        with mock.patch.object(entry, "should_run_task", return_value=False):
            result, out = _run_stdout(entry._check_cron_skip, "/c.json", "key", 5, "任务 #1")
        self.assertTrue(result["skipped"])
        self.assertTrue(result["ok"])
        self.assertIn("未到执行间隔", out)

    def test_none_when_due(self):
        with mock.patch.object(entry, "should_run_task", return_value=True):
            self.assertIsNone(entry._check_cron_skip("/c.json", "key", 5, "任务 #1"))

    def test_empty_config_path_never_checks(self):
        with mock.patch.object(entry, "should_run_task") as should:
            self.assertIsNone(entry._check_cron_skip("", "key", 5, "任务 #1"))
        should.assert_not_called()


class BuildResultEntryTest(unittest.TestCase):
    def test_completed_with_output(self):
        result = {"ok": True, "label": "L", "start": "s", "end": "e", "elapsed": 1.234}
        result.update({"rows": 7, "output_path": "/tmp/out.txt"})
        entry_dict = entry._build_result_entry(3, result)
        self.assertEqual(entry_dict["task"], 3)
        self.assertEqual(entry_dict["status"], "completed")
        self.assertEqual(entry_dict["rows"], 7)
        self.assertEqual(entry_dict["elapsed_sec"], 1.23)
        self.assertEqual(entry_dict["output_path"], "/tmp/out.txt")
        self.assertNotIn("error", entry_dict)

    def test_failed_includes_error(self):
        result = {"ok": False, "label": "L", "stderr": "boom"}
        entry_dict = entry._build_result_entry(1, result)
        self.assertEqual(entry_dict["status"], "failed")
        self.assertEqual(entry_dict["error"], "boom")
        self.assertNotIn("output_path", entry_dict)

    def test_skipped_wins_over_ok(self):
        entry_dict = entry._build_result_entry(1, {"ok": True, "skipped": True})
        self.assertEqual(entry_dict["status"], "skipped")


class SingleTaskTest(unittest.TestCase):
    def test_success_has_no_failed_index(self):
        with mock.patch.object(
            entry, "_process_task", return_value={"ok": True, "rows": 1, "label": "L"}
        ):
            results, failed = entry._run_single_task({"sql": "SELECT 1"}, {}, False, None, "")
        self.assertEqual(failed, [])
        self.assertEqual(results[0]["task"], 1)
        self.assertEqual(results[0]["status"], "completed")

    def test_failure_marks_first_index(self):
        with mock.patch.object(
            entry, "_process_task", return_value={"ok": False, "stderr": "x", "label": "L"}
        ):
            results, failed = entry._run_single_task({"sql": "SELECT 1"}, {}, False, None, "")
        self.assertEqual(failed, [1])
        self.assertEqual(results[0]["status"], "failed")


_UNSET = object()


class ProcessTaskTest(unittest.TestCase):
    """_process_task 的跳过 / 校验失败 / 成功 / 失败四条路径。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_process_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.out = os.path.join(self.work, "out.txt")
        self.prepared = {
            "output_path": self.out,
            "sql_masked": "SELECT 1",
            "statements": ["SELECT 1"],
        }

    def _process(self, task, prepared=_UNSET, execute=(True, 3, ""), config_path="/c.json"):
        prepared_value = self.prepared if prepared is _UNSET else prepared
        with (
            mock.patch.object(entry, "_check_cron_skip", return_value=None),
            mock.patch.object(entry, "_prepare_task", return_value=prepared_value),
            mock.patch.object(entry, "_execute_task_by_type", return_value=execute) as execute_mock,
            mock.patch.object(entry, "_report_task_result") as report_mock,
            mock.patch.object(entry, "_log_task_to_file") as log_mock,
            mock.patch.object(entry, "mark_task_run") as mark_mock,
        ):
            result = entry._process_task(0, task, {}, config_path=config_path)
        return result, execute_mock, report_mock, log_mock, mark_mock

    def test_cron_skip_returns_early(self):
        with mock.patch.object(
            entry, "_check_cron_skip", return_value={"ok": True, "skipped": True}
        ):
            result = entry._process_task(0, {}, {})
        self.assertTrue(result["skipped"])

    def test_validation_failure(self):
        result, execute_mock, _, _, mark_mock = self._process({"sql": "SELECT 1"}, prepared=None)
        # prepared=None 时 _prepare_task 返回 None
        self.assertFalse(result["ok"])
        self.assertEqual(result["stderr"], "校验失败")
        execute_mock.assert_not_called()
        mark_mock.assert_not_called()

    def test_disabled_task_skipped(self):
        result, _, _, _, mark_mock = self._process({"sql": "SELECT 1"}, prepared={"skipped": True})
        self.assertTrue(result["ok"])
        self.assertTrue(result["skipped"])
        mark_mock.assert_not_called()

    def test_success_reports_logs_and_marks(self):
        result, _execute_mock, report_mock, log_mock, mark_mock = self._process(
            {"_comment": "nightly", "sql": "SELECT 1"}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["rows"], 3)
        self.assertEqual(result["label"], "任务 #1 (nightly)")
        self.assertTrue(result["start"])
        self.assertTrue(result["end"])
        report_mock.assert_called_once()
        self.assertTrue(report_mock.call_args.args[0])
        log_mock.assert_called_once()
        self.assertEqual(log_mock.call_args.args[6], "SELECT 1")
        mark_mock.assert_called_once_with("/c.json", "nightly")

    def test_failure_does_not_mark(self):
        result, _, report_mock, _, mark_mock = self._process(
            {"sql": "SELECT 1"}, execute=(False, 0, "boom")
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["stderr"], "boom")
        self.assertFalse(report_mock.call_args.args[0])
        mark_mock.assert_not_called()

    def test_task_key_falls_back_when_comment_not_string(self):
        result, _, _, _, mark_mock = self._process({"_comment": 0, "sql": "SELECT 1"})
        self.assertEqual(result["task_key"], "task_1")
        mark_mock.assert_called_once_with("/c.json", "task_1")


class ExecuteByTypeTest(unittest.TestCase):
    def test_semaphore_used_as_context_manager(self):
        sem = mock.MagicMock()
        with mock.patch.object(entry, "_execute_sqls", return_value=(True, 1, "")):
            result = entry._execute_task_by_type("select", {}, {"statements": []}, "L", sem)
        self.assertEqual(result, (True, 1, ""))
        sem.__enter__.assert_called_once()
        sem.__exit__.assert_called_once()

    def test_single_statement_routes_to_streaming(self):
        prepared = {
            "statements": ["SELECT 1"],
            "final_sql": "SELECT 1",
            "output_path": "/tmp/o",
            "separator": "|",
            "timeout": 5,
        }
        with mock.patch.object(entry, "run_mysql_streaming", return_value=(True, 2, "")) as one:
            self.assertEqual(entry._execute_sqls({}, prepared, "L"), (True, 2, ""))
        one.assert_called_once()

    def test_multi_statement_routes_to_multi(self):
        prepared = {
            "statements": ["SELECT 1", "SELECT 2"],
            "final_sql": "SELECT 1",
            "output_path": "/tmp/o",
            "separator": "|",
            "timeout": 5,
        }
        with mock.patch.object(
            entry, "run_mysql_streaming_multi", return_value=(True, 9, "")
        ) as multi:
            self.assertEqual(entry._execute_sqls({}, prepared, "L"), (True, 9, ""))
        multi.assert_called_once()

    def test_dump_and_clickhouse_dispatch(self):
        prepared = {"output_path": "/tmp/o", "timeout": 5, "final_sql": "S", "separator": "|"}
        with mock.patch.object(entry, "run_mysqldump", return_value=(True, 1, "")) as dump:
            self.assertEqual(entry._execute_dump({}, prepared, "L"), (True, 1, ""))
        dump.assert_called_once()
        with mock.patch.object(entry, "run_ch_streaming", return_value=(True, 1, "")) as ch:
            self.assertEqual(entry._execute_clickhouse({}, prepared, "L"), (True, 1, ""))
        ch.assert_called_once()


class GuardExportRunTest(unittest.TestCase):
    def test_missing_lock_raises(self):
        with self.assertRaises(ValidationError) as ctx:
            entry._guard_export_run(None, "/tmp/x.json", 2, None)
        self.assertIn("无法获取锁", str(ctx.exception))

    def test_empty_tasks_raises(self):
        with mock.patch.object(entry, "_load_tasks", return_value=[]):
            with self.assertRaises(ValidationError) as ctx:
                entry._guard_export_run("lock", "/tmp/x.json", 2, None)
        self.assertIn("任务配置为空", str(ctx.exception))

    def test_too_many_tasks_raises(self):
        with (
            mock.patch.object(entry, "_load_tasks", return_value=[{}, {}, {}]),
            mock.patch("modules.sql.execute_sql.config.MAX_TASKS", 2),
        ):
            with self.assertRaises(ValidationError) as ctx:
                entry._guard_export_run("lock", "/tmp/x.json", 2, None)
        self.assertIn("超过上限", str(ctx.exception))

    def test_returns_tasks_params_and_semaphore(self):
        with (
            mock.patch.object(entry, "_load_tasks", return_value=[{"sql": "SELECT 1"}]),
            mock.patch("modules.sql.execute_sql.config.MAX_TASKS", 10),
            mock.patch.object(entry, "get_db_semaphore", return_value="SEM"),
        ):
            tasks, params, semaphore = entry._guard_export_run(
                "lock", "/tmp/x.json", 2, "2026-01-02"
            )
        self.assertEqual(len(tasks), 1)
        self.assertEqual(params["today"], "2026-01-02")
        self.assertEqual(semaphore, "SEM")


class RunMysqlExportTest(unittest.TestCase):
    """run_mysql_export：成功 / 失败汇总 / 退出码。"""

    def setUp(self):
        self.fmt = mock.MagicMock()
        self.entry_result = {"task": 1, "status": "completed"}

    def _run(self, tasks, single=(None, None), parallel=(None, None), auto_hint=False):
        with (
            mock.patch.object(entry, "acquire_lock", return_value="lock"),
            mock.patch.object(
                entry,
                "_guard_export_run",
                return_value=(tasks, {"today": "t", "tomorrow": "m"}, "sem"),
            ),
            mock.patch.object(entry, "_run_single_task", return_value=single) as single_mock,
            mock.patch.object(entry, "_run_parallel_tasks", return_value=parallel) as parallel_mock,
        ):
            entry.run_mysql_export(
                "/tmp/tasks.json", fmt=self.fmt, max_workers=2, auto_hint=auto_hint
            )
        return single_mock, parallel_mock

    def test_single_success(self):
        single_mock, parallel_mock = self._run([{"sql": "SELECT 1"}], ([self.entry_result], []))
        self.fmt.success.assert_called_once()
        self.fmt.add_error.assert_not_called()
        self.fmt.output_result.assert_called_once()
        single_mock.assert_called_once()
        parallel_mock.assert_not_called()

    def test_single_failure_exits_two(self):
        with self.assertRaises(SystemExit) as ctx:
            self._run([{"sql": "SELECT 1"}], ([{"task": 1, "status": "failed"}], [1]))
        self.assertEqual(ctx.exception.code, 2)
        self.fmt.add_error.assert_called_once()
        self.assertEqual(self.fmt.add_error.call_args.kwargs["code"], 2)

    def test_multiple_tasks_use_parallel(self):
        single_mock, parallel_mock = self._run(
            [{"sql": "SELECT 1"}, {"sql": "SELECT 2"}], parallel=([{"task": 1}], [])
        )
        parallel_mock.assert_called_once()
        single_mock.assert_not_called()

    def test_auto_hint_and_date_messages(self):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self._run([{"sql": "SELECT 1"}], ([self.entry_result], []), auto_hint=True)
        self.assertIn("自动优化模式已启用", buffer.getvalue())


class MainArgTest(unittest.TestCase):
    """main() 的命令行解析：未知参数 / --date 缺值 / 正常流程。"""

    def _main(self, argv):
        with (
            mock.patch.object(entry.sys, "argv", argv),
            mock.patch.object(entry, "install_signal_handlers"),
            mock.patch.object(entry, "create_formatter", return_value="FMT"),
            mock.patch.object(
                entry, "resolve_config_path", return_value="/abs/tasks.json"
            ) as resolve_mock,
            mock.patch.object(entry, "run_mysql_export") as run_mock,
        ):
            entry.main()
        return resolve_mock, run_mock

    def test_unknown_flag_is_config_error(self):
        with self.assertRaises(SystemExit) as ctx:
            self._main(["execute_sql.py", "--jsno", "tasks.json"])
        self.assertEqual(ctx.exception.code, 2)

    def test_date_without_value_is_config_error(self):
        with self.assertRaises(SystemExit) as ctx:
            self._main(["execute_sql.py", "tasks.json", "--date"])
        self.assertEqual(ctx.exception.code, 2)

    def test_normal_flow_forwards_flags(self):
        resolve_mock, run_mock = self._main(
            ["execute_sql.py", "tasks.json", "--json", "--auto-hint", "--date", "2026-01-02"]
        )
        resolve_mock.assert_called_once_with("tasks.json")
        run_mock.assert_called_once_with(
            "/abs/tasks.json", "FMT", auto_hint=True, target_date="2026-01-02"
        )

    def test_no_config_argument_is_config_error(self):
        with (
            mock.patch.object(entry.sys, "argv", ["execute_sql.py"]),
            mock.patch.object(entry, "install_signal_handlers"),
            mock.patch.object(
                entry, "resolve_config_path", side_effect=ValidationError("未指定配置文件")
            ),
        ):
            with self.assertRaises(SystemExit) as ctx:
                entry.main()
        self.assertEqual(ctx.exception.code, 2)


class ParallelExceptionTest(unittest.TestCase):
    """单个任务抛异常时按失败条目收集，不中断其它任务。"""

    def test_exception_becomes_failed_entry(self):
        def fake_process(index, task, *args, **kwargs):
            if index == 1:
                raise RuntimeError("worker boom")
            return {"ok": True, "label": task.get("_comment", ""), "rows": 1, "elapsed": 0}

        tasks = [{"_comment": "ok"}, {"_comment": "bad"}]
        with (
            mock.patch.object(entry, "_process_task", side_effect=fake_process),
            mock.patch.object(entry, "safe_print"),
        ):
            results, failed = entry._run_parallel_tasks(tasks, {}, False, None, 2, "/c.json")
        self.assertEqual(failed, [2])
        self.assertEqual([item["task"] for item in results], [1, 2])
        self.assertEqual(results[1]["status"], "failed")
        self.assertIn("worker boom", results[1]["error"])


if __name__ == "__main__":
    unittest.main()
