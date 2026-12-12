# -*- coding: utf-8 -*-
"""task_scheduler 状态持久化与 execute_sql 逐任务标记回归测试。"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.sql.execute_sql import task_scheduler


def _result(ok=True, skipped=False, task_key="key"):
    """构造 _process_task 返回结构的最小结果。"""
    return {
        "ok": ok,
        "skipped": skipped,
        "task_key": task_key,
        "label": task_key,
        "rows": 0,
        "elapsed": 0,
        "start": "",
        "end": "",
        "output_path": "",
        "stderr": "" if ok else "boom",
    }


class MarkTasksRunTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_sched_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.config = os.path.join(self.work, "tasks.json")

    def _state_path(self):
        return task_scheduler._get_state_path(self.config)

    def _journal_path(self):
        return task_scheduler._get_journal_path(self.config)

    def _json_state(self):
        with open(self._state_path(), encoding="utf-8") as handle:
            return json.load(handle)

    def _journal_lines(self):
        with open(self._journal_path(), encoding="utf-8") as handle:
            return [line for line in handle.read().splitlines() if line.strip()]

    def test_batch_appends_journal_once_and_compacts_on_load(self):
        with mock.patch.object(
            task_scheduler, "_append_journal", wraps=task_scheduler._append_journal
        ) as appender:
            task_scheduler.mark_tasks_run(self.config, ["a", "b", "c"])
        appender.assert_called_once()

        # 标记阶段只追加 journal，不做 JSON 读改写
        self.assertTrue(os.path.exists(self._journal_path()))
        self.assertFalse(os.path.exists(self._state_path()))
        self.assertEqual(len(self._journal_lines()), 3)

        state = task_scheduler._load_state(self.config)
        self.assertEqual(set(state), {"a", "b", "c"})
        self.assertEqual(
            {entry["last_run"] for entry in state.values()},
            {state["a"]["last_run"]},
        )
        # 合并成功后 journal 被压缩掉，JSON 里能看到全部任务
        self.assertFalse(os.path.exists(self._journal_path()))
        self.assertEqual(set(self._json_state()), {"a", "b", "c"})

    def test_mark_task_run_delegates_to_batch(self):
        with mock.patch.object(task_scheduler, "mark_tasks_run") as batch:
            task_scheduler.mark_task_run(self.config, "single")
        batch.assert_called_once_with(self.config, ["single"])

    def test_empty_batch_is_noop(self):
        with mock.patch.object(task_scheduler, "_append_journal") as appender:
            task_scheduler.mark_tasks_run(self.config, [])
            task_scheduler.mark_tasks_run(self.config, ["", None])
        appender.assert_not_called()

    def test_successful_task_survives_crash_before_later_task(self):
        """任务 1 成功后进程退出（任务 2 未标记）——任务 1 的 last_run 仍生效。"""
        task_scheduler.mark_task_run(self.config, "task1")
        self.assertTrue(os.path.exists(self._journal_path()))
        # 模拟进程被杀：不执行任务 2。重新读取（新进程启动）时合并 journal。
        state = task_scheduler._load_state(self.config)
        self.assertIn("task1", state)
        self.assertIn("last_run", state["task1"])
        self.assertNotIn("task2", state)
        # 下一次调度据此跳过已成功的任务 1
        self.assertFalse(task_scheduler.should_run_task(self.config, "task1", 5))
        self.assertTrue(task_scheduler.should_run_task(self.config, "task2", 5))

    def test_corrupt_journal_tail_is_ignored(self):
        task_scheduler.mark_task_run(self.config, "good")
        with open(self._journal_path(), "a", encoding="utf-8") as handle:
            handle.write('{"task": "half", "last_run": "2026-')  # 半截写入
        state = task_scheduler._load_state(self.config)
        self.assertEqual(set(state), {"good"})

    def test_state_file_failure_keeps_journal(self):
        task_scheduler.mark_task_run(self.config, "keep")
        with mock.patch.object(task_scheduler, "_save_state", return_value=False):
            state = task_scheduler._load_state(self.config)
        self.assertIn("keep", state)
        # 压缩失败不能删除 journal，否则记录丢失
        self.assertTrue(os.path.exists(self._journal_path()))


class ExecuteSqlPerTaskMarkTest(unittest.TestCase):
    """_process_task 在成功当下标记；失败/异常不写。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_exec_mark_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.config = os.path.join(self.work, "tasks.json")

    def _entry(self):
        import modules.sql.execute_sql.execute_sql as entry

        return entry

    def _process(self, entry, task, execute_side_effect):
        prepared = {"output_path": os.path.join(self.work, "out.txt"), "sql_masked": "SELECT 1"}
        with (
            mock.patch.object(entry, "_build_task_label", return_value="label"),
            mock.patch.object(entry, "_to_int_setting", return_value=0),
            mock.patch.object(entry, "_check_cron_skip", return_value=None),
            mock.patch.object(entry, "_prepare_task", return_value=prepared),
            mock.patch.object(entry, "_execute_task_by_type", side_effect=execute_side_effect),
            mock.patch.object(entry, "_report_task_result"),
            mock.patch.object(entry, "_log_task_to_file"),
        ):
            return entry._process_task(0, task, {}, config_path=self.config)

    def test_success_marks_immediately(self):
        entry = self._entry()
        self._process(entry, {"_comment": "solo"}, lambda *a, **k: (True, 3, ""))
        state = task_scheduler._load_state(self.config)
        self.assertIn("solo", state)
        self.assertFalse(task_scheduler.should_run_task(self.config, "solo", 5))

    def test_task1_success_then_task2_raises_keeps_task1(self):
        entry = self._entry()

        def execute(*args, **kwargs):
            if args[1].get("_comment") == "task2":
                raise RuntimeError("boom")
            return True, 1, ""

        self._process(entry, {"_comment": "task1"}, execute)
        with self.assertRaises(RuntimeError):
            self._process(entry, {"_comment": "task2"}, execute)

        state = task_scheduler._load_state(self.config)
        self.assertIn("task1", state)
        self.assertNotIn("task2", state)

    def test_failure_does_not_mark(self):
        entry = self._entry()
        self._process(entry, {"_comment": "bad"}, lambda *a, **k: (False, 0, "err"))
        self.assertNotIn("bad", task_scheduler._load_state(self.config))


class ExecuteSqlCollectsSuccessTest(unittest.TestCase):
    """并行收集顺序/失败列表契约不变（last_run 已移入 _process_task）。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_exec_collect_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.config = os.path.join(self.work, "tasks.json")

    def _entry(self):
        import modules.sql.execute_sql.execute_sql as entry

        return entry

    def test_parallel_keeps_result_order_and_does_not_batch_mark(self):
        entry = self._entry()
        tasks = [{"_comment": "ok1"}, {"_comment": "bad"}, {"_comment": "ok2"}]

        def fake_process(index, task, *args, **kwargs):
            return _result(ok=task["_comment"] != "bad", task_key=task["_comment"])

        with (
            mock.patch.object(entry, "_process_task", side_effect=fake_process),
            mock.patch.object(entry, "mark_tasks_run") as batch_mark,
            mock.patch.object(entry, "safe_print"),
        ):
            results, failed = entry._run_parallel_tasks(tasks, {}, False, None, 2, self.config)

        self.assertEqual(failed, [2])
        self.assertEqual([item["task"] for item in results], [1, 2, 3])
        self.assertEqual([item["status"] for item in results], ["completed", "failed", "completed"])
        # 逐任务标记由 _process_task 完成，runner 不再批量写
        batch_mark.assert_not_called()

    def test_single_task_forwards_config_path(self):
        entry = self._entry()
        with mock.patch.object(
            entry, "_process_task", return_value=_result(task_key="solo")
        ) as process:
            results, failed = entry._run_single_task(
                {"sql": "SELECT 1"}, {}, False, None, self.config
            )

        self.assertEqual(failed, [])
        self.assertEqual(results[0]["status"], "completed")
        self.assertEqual(process.call_args.kwargs["config_path"], self.config)


if __name__ == "__main__":
    unittest.main()
