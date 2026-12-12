# -*- coding: utf-8 -*-
"""task_scheduler 关键路径补充测试：journal 持久化、损坏降级与并发。

覆盖点：
- 状态文件 / journal 的损坏、半截写入与非对象 JSON 降级；
- journal 追加 + flush/fsync 的成功即持久化语义；
- 读取时把 journal 合并进 JSON 并压缩清理；
- 定时选择（cron<=0、刚好到期、未到期、未来时间戳、非法时间戳）；
- 原子写失败保留 journal、journal 写失败降级 JSON；
- 并发标记不丢记录。
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime as _real_datetime
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.sql.execute_sql import task_scheduler as ts


class _FixedDateTime:
    """把 ``datetime.now()`` 固定到某一时刻，其余方法透传真实实现。"""

    fixed = _real_datetime(2026, 1, 1, 12, 0, 0)

    @classmethod
    def now(cls):
        return cls.fixed

    @classmethod
    def strptime(cls, value, fmt):
        return _real_datetime.strptime(value, fmt)


class _SchedulerTestBase(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_sched_paths_")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.config = os.path.join(self.work, "tasks.json")

    def _state_path(self):
        return ts._get_state_path(self.config)

    def _journal_path(self):
        return ts._get_journal_path(self.config)

    def _write_state(self, mapping):
        with open(self._state_path(), "w", encoding="utf-8") as handle:
            json.dump(mapping, handle)

    def _write_raw_state(self, text):
        with open(self._state_path(), "w", encoding="utf-8") as handle:
            handle.write(text)

    def _write_journal(self, text):
        with open(self._journal_path(), "w", encoding="utf-8") as handle:
            handle.write(text)

    def _read_json_state(self):
        with open(self._state_path(), encoding="utf-8") as handle:
            return json.load(handle)

    def _journal_lines(self):
        if not os.path.exists(self._journal_path()):
            return []
        with open(self._journal_path(), encoding="utf-8") as handle:
            return [line for line in handle.read().splitlines() if line.strip()]


class ReadStateFileTest(_SchedulerTestBase):
    """状态文件损坏时一律降级为空 dict，而不是抛异常。"""

    def test_missing_file_returns_empty(self):
        self.assertEqual(ts._read_state_file(self.config), {})

    def test_valid_object_returned(self):
        self._write_state({"a": {"last_run": "2026-01-01 00:00:00"}})
        self.assertEqual(
            ts._read_state_file(self.config),
            {"a": {"last_run": "2026-01-01 00:00:00"}},
        )

    def test_corrupt_json_returns_empty(self):
        self._write_raw_state("{not valid json")
        self.assertEqual(ts._read_state_file(self.config), {})

    def test_non_object_json_returns_empty(self):
        for text in ("[]", '"text"', "123", "null", "true"):
            self._write_raw_state(text)
            self.assertEqual(ts._read_state_file(self.config), {}, text)

    def test_io_error_returns_empty(self):
        self._write_state({"a": {"last_run": "x"}})
        with mock.patch("builtins.open", side_effect=OSError("permission denied")):
            self.assertEqual(ts._read_state_file(self.config), {})


class ReadJournalTest(_SchedulerTestBase):
    """journal 逐行解析：坏行跳过、同任务后者覆盖、IO 错误降级。"""

    def test_missing_journal_returns_empty(self):
        self.assertEqual(ts._read_journal(self.config), {})

    def test_skips_blank_bad_and_incomplete_lines(self):
        self._write_journal(
            "\n"
            + json.dumps({"task": "a", "last_run": "2026-01-01 00:00:00"})
            + "\n"
            + "not-a-dict\n"
            + json.dumps(["also", "not", "dict"])
            + "\n"
            + json.dumps({"task": "", "last_run": "x"})
            + "\n"
            + json.dumps({"task": "b"})
            + "\n"
            + json.dumps({"task": "c", "last_run": ""})
            + "\n"
            + "{half json\n"
            + json.dumps({"task": "a", "last_run": "2026-01-02 00:00:00"})
            + "\n"
        )
        self.assertEqual(ts._read_journal(self.config), {"a": "2026-01-02 00:00:00"})

    def test_io_error_returns_empty(self):
        self._write_journal(json.dumps({"task": "a", "last_run": "x"}) + "\n")
        with mock.patch("builtins.open", side_effect=OSError("permission denied")):
            self.assertEqual(ts._read_journal(self.config), {})


class SaveStateTest(_SchedulerTestBase):
    """原子写：成功落盘 0600、失败返回 False 且清理临时文件。"""

    def test_writes_utf8_json_and_no_temp_leftover(self):
        state = {"任务一": {"last_run": "2026-01-01 00:00:00"}}
        self.assertTrue(ts._save_state(self.config, state))
        self.assertEqual(self._read_json_state(), state)
        mode = os.stat(self._state_path()).st_mode & 0o777
        self.assertEqual(mode, 0o600)
        leftovers = [name for name in os.listdir(self.work) if name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_replace_failure_returns_false_and_cleans_temp(self):
        with (
            mock.patch.object(ts.os, "replace", side_effect=OSError("disk full")),
            mock.patch.object(ts, "safe_print") as printed,
        ):
            self.assertFalse(ts._save_state(self.config, {"a": {"last_run": "x"}}))
        printed.assert_called_once()
        leftovers = [name for name in os.listdir(self.work) if name.endswith(".tmp")]
        self.assertEqual(leftovers, [])


class AppendJournalFallbackTest(_SchedulerTestBase):
    """journal 写失败时降级为读-改-写 JSON，本次状态不能丢。"""

    def test_journal_io_error_falls_back_to_json(self):
        journal_path = self._journal_path()
        real_open = open

        def fake_open(path, mode="r", *args, **kwargs):
            if os.path.abspath(path) == journal_path and "a" in mode:
                raise OSError("read-only filesystem")
            return real_open(path, mode, *args, **kwargs)

        with (
            mock.patch("builtins.open", side_effect=fake_open),
            mock.patch.object(ts, "safe_print") as printed,
        ):
            ts.mark_task_run(self.config, "fallback")

        printed.assert_called_once()
        self.assertEqual(set(self._read_json_state()), {"fallback"})
        self.assertFalse(os.path.exists(journal_path))


class JournalDurabilityTest(_SchedulerTestBase):
    """成功即持久化：追加 journal + fsync，读取时合并压缩。"""

    def test_mark_appends_and_fsyncs_immediately(self):
        with mock.patch.object(ts.os, "fsync") as fsync:
            ts.mark_task_run(self.config, "solo")
        fsync.assert_called_once()
        # 标记阶段只写 journal，不做 JSON 读改写
        self.assertFalse(os.path.exists(self._state_path()))
        lines = self._journal_lines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(record["task"], "solo")
        self.assertRegex(record["last_run"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_load_state_merges_journal_and_compacts(self):
        ts.mark_tasks_run(self.config, ["a", "b"])
        self.assertEqual(len(self._journal_lines()), 2)
        self.assertFalse(os.path.exists(self._state_path()))

        state = ts._load_state(self.config)
        self.assertEqual(set(state), {"a", "b"})
        self.assertEqual(
            {entry["last_run"] for entry in state.values()},
            {state["a"]["last_run"]},
        )
        # 合并后 journal 被压缩掉，JSON 里能看到全部任务
        self.assertFalse(os.path.exists(self._journal_path()))
        self.assertEqual(set(self._read_json_state()), {"a", "b"})

    def test_completed_task_survives_crash_before_next_task(self):
        ts.mark_task_run(self.config, "task1")
        # 模拟进程被 SIGKILL：task2 未执行、未标记
        state = ts._load_state(self.config)
        self.assertIn("task1", state)
        self.assertNotIn("task2", state)
        self.assertFalse(ts.should_run_task(self.config, "task1", 5))
        self.assertTrue(ts.should_run_task(self.config, "task2", 5))

    def test_partial_journal_tail_is_tolerated(self):
        ts.mark_task_run(self.config, "good")
        with open(self._journal_path(), "a", encoding="utf-8") as handle:
            handle.write('{"task": "half", "last_run": "2026-')
        state = ts._load_state(self.config)
        self.assertEqual(set(state), {"good"})


class ShouldRunTaskTest(_SchedulerTestBase):
    """任务选择：cron 边界、未来/非法时间戳与非 dict 旧条目。"""

    def test_cron_zero_or_negative_always_runs_without_reading(self):
        for cron in (0, None, -5):
            with mock.patch.object(ts, "_load_state") as load:
                self.assertTrue(ts.should_run_task(self.config, "k", cron))
            load.assert_not_called()

    def test_never_run_runs(self):
        self.assertTrue(ts.should_run_task(self.config, "k", 5))

    def test_elapsed_equal_to_cron_runs(self):
        self._write_state({"k": {"last_run": "2026-01-01 11:55:00"}})
        with mock.patch.object(ts, "datetime", _FixedDateTime):
            self.assertTrue(ts.should_run_task(self.config, "k", 5))

    def test_elapsed_less_than_cron_skips(self):
        self._write_state({"k": {"last_run": "2026-01-01 11:56:00"}})
        with mock.patch.object(ts, "datetime", _FixedDateTime):
            self.assertFalse(ts.should_run_task(self.config, "k", 5))

    def test_future_timestamp_runs(self):
        self._write_state({"k": {"last_run": "2026-01-01 12:05:00"}})
        with mock.patch.object(ts, "datetime", _FixedDateTime):
            self.assertTrue(ts.should_run_task(self.config, "k", 5))

    def test_invalid_timestamp_runs(self):
        self._write_state({"k": {"last_run": "not-a-date"}})
        with mock.patch.object(ts, "datetime", _FixedDateTime):
            self.assertTrue(ts.should_run_task(self.config, "k", 5))

    def test_legacy_non_dict_entry_runs(self):
        self._write_state({"k": "2026-01-01 00:00:00"})
        with mock.patch.object(ts, "datetime", _FixedDateTime):
            self.assertTrue(ts.should_run_task(self.config, "k", 5))

    def test_corrupt_state_file_runs(self):
        self._write_raw_state("{broken")
        with mock.patch.object(ts, "datetime", _FixedDateTime):
            self.assertTrue(ts.should_run_task(self.config, "k", 5))


class MarkTasksRunTest(_SchedulerTestBase):
    """批量标记：过滤空键、一次追加、时间戳一致。"""

    def test_filters_empty_keys_and_stringifies(self):
        ts.mark_tasks_run(self.config, ["", None, "   ", 7, "ok"])
        records = ts._read_journal(self.config)
        self.assertEqual(set(records), {"7", "ok"})

    def test_empty_batch_is_noop(self):
        with mock.patch.object(ts, "_append_journal") as appender:
            ts.mark_tasks_run(self.config, [])
            ts.mark_tasks_run(self.config, [None, " "])
        appender.assert_not_called()

    def test_batch_shares_one_timestamp(self):
        ts.mark_tasks_run(self.config, ["a", "b", "c"])
        lines = self._journal_lines()
        self.assertEqual(len(lines), 3)
        stamps = {json.loads(line)["last_run"] for line in lines}
        self.assertEqual(len(stamps), 1)


class ConcurrencyTest(_SchedulerTestBase):
    """并发标记不丢更新，最终 JSON 完整。"""

    def test_concurrent_marks_all_persisted(self):
        keys = ["t{:02d}".format(i) for i in range(32)]
        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(lambda key: ts.mark_task_run(self.config, key), keys))
        ts._load_state(self.config)
        self.assertEqual(set(self._read_json_state()), set(keys))
        self.assertFalse(os.path.exists(self._journal_path()))

    def test_concurrent_queries_and_marks(self):
        def work(key):
            if ts.should_run_task(self.config, key, 5):
                ts.mark_task_run(self.config, key)

        keys = ["c{:02d}".format(i) for i in range(16)]
        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(work, keys))
        ts._load_state(self.config)
        self.assertEqual(set(self._read_json_state()), set(keys))


if __name__ == "__main__":
    unittest.main()
