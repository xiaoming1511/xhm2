# -*- coding: utf-8 -*-
"""task_scheduler 批量状态写入与 execute_sql 收集逻辑回归测试。"""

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

    def _state(self):
        path = task_scheduler._get_state_path(self.config)
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)

    def test_batch_writes_all_keys_once(self):
        with mock.patch.object(
            task_scheduler, "_save_state", wraps=task_scheduler._save_state
        ) as saver:
            task_scheduler.mark_tasks_run(self.config, ["a", "b", "c"])
        saver.assert_called_once()

        state = self._state()
        self.assertEqual(set(state), {"a", "b", "c"})
        self.assertEqual(
            {entry["last_run"] for entry in state.values()},
            {state["a"]["last_run"]},
        )

    def test_mark_task_run_delegates_to_batch(self):
        with mock.patch.object(task_scheduler, "mark_tasks_run") as batch:
            task_scheduler.mark_task_run(self.config, "single")
        batch.assert_called_once_with(self.config, ["single"])

    def test_empty_batch_is_noop(self):
        with mock.patch.object(task_scheduler, "_save_state") as saver:
            task_scheduler.mark_tasks_run(self.config, [])
            task_scheduler.mark_tasks_run(self.config, ["", None])
        saver.assert_not_called()


class ExecuteSqlCollectsSuccessTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_exec_collect_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.config = os.path.join(self.work, "tasks.json")

    def _entry(self):
        import modules.sql.execute_sql.execute_sql as entry

        return entry

    def test_parallel_marks_only_successful_keys_once(self):
        entry = self._entry()
        tasks = [{"_comment": "ok1"}, {"_comment": "bad"}, {"_comment": "ok2"}]

        def fake_process(index, task, *args, **kwargs):
            return _result(ok=task["_comment"] != "bad", task_key=task["_comment"])

        with mock.patch.object(entry, "_process_task", side_effect=fake_process), mock.patch.object(
            entry, "mark_tasks_run"
        ) as mark, mock.patch.object(entry, "safe_print"):
            results, failed = entry._run_parallel_tasks(tasks, {}, False, None, 2, self.config)

        self.assertEqual(failed, [2])
        self.assertEqual([item["task"] for item in results], [1, 2, 3])
        mark.assert_called_once()
        self.assertEqual(sorted(mark.call_args.args[1]), ["ok1", "ok2"])

    def test_parallel_skipped_and_failed_not_written(self):
        entry = self._entry()
        tasks = [{"_comment": "skip"}, {"_comment": "fail"}]
        result_map = {
            "skip": _result(ok=True, skipped=True, task_key="skip"),
            "fail": _result(ok=False, task_key="fail"),
        }

        with mock.patch.object(
            entry, "_process_task", side_effect=lambda i, t, *a, **k: result_map[t["_comment"]]
        ), mock.patch.object(entry, "mark_tasks_run") as mark, mock.patch.object(
            entry, "safe_print"
        ):
            entry._run_parallel_tasks(tasks, {}, False, None, 2, self.config)

        mark.assert_not_called()

    def test_single_task_marks_success(self):
        entry = self._entry()
        with mock.patch.object(
            entry, "_process_task", return_value=_result(task_key="solo")
        ), mock.patch.object(entry, "mark_tasks_run") as mark:
            results, failed = entry._run_single_task(
                {"sql": "SELECT 1"}, {}, False, None, self.config
            )

        self.assertEqual(failed, [])
        self.assertEqual(results[0]["status"], "completed")
        mark.assert_called_once_with(self.config, ["solo"])

    def test_single_skipped_not_marked(self):
        entry = self._entry()
        with mock.patch.object(
            entry, "_process_task", return_value=_result(skipped=True, task_key="solo")
        ), mock.patch.object(entry, "mark_tasks_run") as mark:
            entry._run_single_task({"sql": "SELECT 1"}, {}, False, None, self.config)

        mark.assert_not_called()


if __name__ == "__main__":
    unittest.main()
