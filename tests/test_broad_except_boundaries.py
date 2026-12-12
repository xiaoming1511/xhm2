#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""保留宽捕获的边界回归测试（二次审计）。

第二批审计确认：剩余的 ``except Exception`` 全部位于「单点失败不能中断
整体 / 清理不能掩盖原异常 / 交互不能退出 / 第三方回调 / 顶层 CLI」边界，
收窄会改变继续-中止语义，因此保留宽捕获。这里为每个边界补一个回归用例，
断言其用户可见行为：单点异常被记录后整体继续（或清理/上抛符合预期）。
"""

import io
import os
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import ansible_ops, importer, log_search, push, utils
from common import mysql_client as mc
from modules.alert.sendsms import alert
from modules.monitor.file_check_monitor import check_files, remote_batch
from modules.monitor.gonghao import gonghao
from modules.tools import del_redis
from xhm import remote_cmd


class RedactionFallbackTest(unittest.TestCase):
    """ansible_ops._display_cmd：脱敏失败也不能泄露原始 extra vars。"""

    def test_redact_failure_still_masks_extra_vars(self):
        with mock.patch("common.framework_config.redact_config", side_effect=RuntimeError("boom")):
            rendered = ansible_ops._display_cmd(
                ["ansible-playbook", "site.yml", "-e", "{}"], {"password": "s3cr3t"}
            )
        self.assertIn("-e ***", rendered)
        self.assertNotIn("s3cr3t", rendered)


class ImporterCleanupTest(unittest.TestCase):
    """importer._import_with_dir：模块执行失败要清掉半初始化的缓存并上抛。"""

    def test_failed_module_is_removed_and_exception_propagates(self):
        name = "xhm_bad_module_for_test"
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, name + ".py"), "w", encoding="utf-8") as handle:
                handle.write("raise RuntimeError('boom-import')\n")
            with self.assertRaises(RuntimeError):
                importer._import_with_dir(name, tmpdir)
        self.assertNotIn(name, sys.modules)


class ParallelSearchBoundaryTest(unittest.TestCase):
    """log_search.search_logs_parallel：单主机异常不中断整轮。"""

    def test_single_host_exception_is_recorded_and_others_continue(self):
        def fake_search(host, *args, **kwargs):
            if host == "bad":
                raise RuntimeError("boom-search")
            return True, "line"

        with (
            mock.patch.object(log_search, "search_logs", side_effect=fake_search),
            mock.patch.object(log_search, "safe_print"),
        ):
            results = log_search.search_logs_parallel(["bad", "good"], "kw")
        self.assertEqual(results["bad"], (False, "boom-search"))
        self.assertEqual(results["good"], (True, "line"))


class StreamReaderBoundaryTest(unittest.TestCase):
    """mysql_client 后台读线程与清理：读失败降级为空，清理不掩盖原异常。"""

    def test_stream_read_failure_degrades_to_empty_bytes(self):
        class BadStream:
            def __init__(self):
                self.closed = False

            def read(self):
                raise OSError("read boom")

            def close(self):
                self.closed = True

        stream = BadStream()
        buffer = {}
        mc._read_stream_to_bytes(stream, buffer, "data")
        self.assertEqual(buffer["data"], b"")
        self.assertTrue(stream.closed)

    def test_cleanup_terminate_failure_still_kills_process(self):
        proc = mock.Mock()
        proc.poll.return_value = None
        proc.terminate.side_effect = OSError("terminate boom")
        mc._cleanup_on_exception(proc, "")
        proc.kill.assert_called_once()


class PushChannelBoundaryTest(unittest.TestCase):
    """push.PushManager：单渠道异常只影响该渠道。"""

    def test_channel_exception_does_not_stop_other_channels(self):
        class BoomChannel(push.PushChannel):
            @property
            def name(self):
                return "boom"

            def push(self, local_path, file_mode=None):
                raise RuntimeError("kaput")

        class OkChannel(push.PushChannel):
            @property
            def name(self):
                return "ok"

            def push(self, local_path, file_mode=None):
                return push.PushResult(True, "ok", "done")

        manager = push.PushManager([BoomChannel(), OkChannel()])
        with mock.patch.object(push, "safe_print"):
            results = manager.push_all("/tmp/x")
        self.assertEqual([r.channel for r in results], ["boom", "ok"])
        self.assertFalse(results[0].success)
        self.assertIn("kaput", results[0].message)
        self.assertTrue(results[1].success)


class SafeMainBoundaryTest(unittest.TestCase):
    """utils.safe_main：顶层未知异常转退出码，不能把 traceback 抛给用户。"""

    def test_unknown_exception_maps_to_runtime_exit_code(self):
        @utils.safe_main
        def main():
            raise RuntimeError("kaboom")

        with mock.patch.object(utils, "safe_print") as printer:
            with self.assertRaises(SystemExit) as ctx:
                main()
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("未知异常", printer.call_args.args[0])


class CleanupProcessesBoundaryTest(unittest.TestCase):
    """utils.cleanup_active_procs：单个子进程清理失败不阻断其余进程。"""

    def test_one_terminate_failure_does_not_skip_remaining_processes(self):
        bad = mock.Mock()
        bad.poll.return_value = None
        bad.terminate.side_effect = OSError("no terminate")
        good = mock.Mock()
        good.poll.return_value = None

        with (
            mock.patch.object(utils, "_active_procs", {bad, good}),
            mock.patch.object(utils, "safe_print") as printer,
        ):
            utils.cleanup_active_procs()

        good.terminate.assert_called_once()
        self.assertIn("子进程清理失败", printer.call_args.args[0])


class AlertRuleBoundaryTest(unittest.TestCase):
    """alert._send_triggered_alert：单条规则异常记入失败清单后继续。"""

    def test_send_exception_is_recorded_not_raised(self):
        with (
            mock.patch.object(alert, "call_send_sms", side_effect=RuntimeError("sms down")),
            mock.patch.object(alert, "_record_send_failure") as record,
            mock.patch.object(alert, "safe_print"),
        ):
            alert._send_triggered_alert({}, "msg", {}, "rule", "dedup-key", "id", 1)
        record.assert_called_once()
        self.assertIn("执行异常", record.call_args.args[1])


class GonghaoFetchBoundaryTest(unittest.TestCase):
    """gonghao._fetch_all_parallel：单台主机采集异常返回空串，不影响其他主机。"""

    def test_single_host_exception_yields_empty_chunk(self):
        def fake_fetch(host, start_ts, end_ts):
            if host == "bad":
                raise RuntimeError("collect boom")
            return "log-ok"

        with (
            mock.patch.object(gonghao, "fetch_remote_logs", side_effect=fake_fetch),
            mock.patch.object(gonghao, "safe_print"),
        ):
            chunks = gonghao._fetch_all_parallel(["bad", "good"], "0", "1")
        self.assertEqual(chunks, ["", "log-ok"])


class CheckFilesRemoteBoundaryTest(unittest.TestCase):
    """check_files._collect_remote：单台主机异常只影响该主机的结果行。"""

    def _context(self):
        return {"check_dir": "/tmp", "label": "l", "check_date": "d"}

    def test_worker_exception_and_bad_batch_are_isolated_per_host(self):
        collected = {}
        groups = {
            "raises": [(0, self._context())],
            "bad_return": [(1, self._context())],
            "ok": [(2, self._context())],
        }

        def fake_batch(target, items, quiet=False):
            if target == "raises":
                raise RuntimeError("boom-worker")
            if target == "bad_return":
                return None
            return {2: (["f"], None)}

        with (
            mock.patch.object(remote_batch, "check_remote_batch", side_effect=fake_batch),
            mock.patch("common.utils.get_dynamic_parallel_count", return_value=3),
            mock.patch.object(check_files, "safe_print"),
        ):
            check_files._collect_remote(groups, collected, json_mode=True)

        self.assertIn("boom-worker", collected[0][1])
        self.assertIn("执行异常", collected[1][1])
        self.assertEqual(collected[2][0], ["f"])
        self.assertIsNone(collected[2][1])


class DelRedisSequentialBoundaryTest(unittest.TestCase):
    """del_redis._process_nodes：串行分支下单节点异常也不能中断其余节点。"""

    def test_sequential_worker_exception_marks_only_that_node(self):
        def fake_node(ip_num, *args, **kwargs):
            if ip_num == "1":
                raise RuntimeError("boom-node")
            return True

        with (
            mock.patch.object(del_redis, "_process_single_node", side_effect=fake_node),
            mock.patch.object(del_redis, "_parallel_node_workers", return_value=1),
            mock.patch.object(del_redis, "_resolve_host", side_effect=lambda host: host),
            mock.patch.object(del_redis, "safe_print") as printer,
        ):
            results = del_redis._process_nodes(["1", "2"], "cache", "cli", [], want_auth=False)

        self.assertEqual(results, [False, True])
        printed = "\n".join(call.args[0] for call in printer.call_args_list)
        self.assertIn("节点 1 执行异常", printed)


class RemoteAuditBoundaryTest(unittest.TestCase):
    """remote_cmd._audit_remote：审计写入失败不能阻塞已执行的主流程。"""

    def test_audit_failure_is_reported_but_not_raised(self):
        buffer = io.StringIO()
        with (
            mock.patch("common.audit.log_audit", side_effect=OSError("disk full")),
            mock.patch.object(sys, "stderr", buffer),
        ):
            remote_cmd._audit_remote("clean", {"target": "host1"}, 0)
        self.assertIn("审计写入失败", buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
