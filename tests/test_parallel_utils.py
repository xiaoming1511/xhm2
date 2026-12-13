#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""common/parallel_utils.py 单测：分批、线程池、rsync 命令与分发汇总。

所有 SSH/rsync/子进程调用均被 mock 或替换为本地只读命令，不触网。
"""

import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common import parallel_utils as pu


class ConfigHelpersTest(unittest.TestCase):
    def test_rsync_timeout_from_config(self):
        with mock.patch.object(pu, "get_config", return_value="120"):
            self.assertEqual(pu._get_rsync_timeout(), 120)

    def test_rsync_timeout_invalid_falls_back(self):
        with mock.patch.object(pu, "get_config", return_value="abc"):
            self.assertEqual(pu._get_rsync_timeout(default=77), 77)

    def test_rsync_timeout_none_falls_back(self):
        with mock.patch.object(pu, "get_config", return_value=None):
            self.assertEqual(pu._get_rsync_timeout(default=88), 88)

    def test_sync_tmp_base_uses_configured_prefix(self):
        with (
            mock.patch.object(pu, "get_config", return_value="/tmp/sync/"),
            mock.patch.object(pu, "format_timestamp", return_value="010203"),
            mock.patch.object(pu.os, "getpid", return_value=99),
        ):
            base = pu._make_sync_tmp_base()
        self.assertEqual(base, "/tmp/sync/sync_010203_99")

    def test_sync_tmp_base_default_prefix(self):
        with (
            mock.patch.object(pu, "get_config", return_value=""),
            mock.patch.object(pu, "format_timestamp", return_value="000000"),
            mock.patch.object(pu.os, "getpid", return_value=1),
        ):
            base = pu._make_sync_tmp_base()
        self.assertEqual(base, "/app/sync_tmp_/sync_000000_1")


class CancelEventTest(unittest.TestCase):
    def tearDown(self):
        pu.reset_cancel()

    def test_cancel_and_reset(self):
        self.assertFalse(pu._cancel_event.is_set())
        pu.cancel_all()
        self.assertTrue(pu._cancel_event.is_set())
        pu.reset_cancel()
        self.assertFalse(pu._cancel_event.is_set())


class CreateBatchesTest(unittest.TestCase):
    def test_splits_evenly_and_remainder(self):
        self.assertEqual(pu._create_batches([1, 2, 3, 4, 5], 2), [[1, 2], [3, 4], [5]])

    def test_empty_items(self):
        self.assertEqual(pu._create_batches([], 3), [])

    def test_batch_larger_than_items(self):
        self.assertEqual(pu._create_batches([1], 10), [[1]])

    def test_invalid_batch_size(self):
        for bad in (0, -1):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                pu._create_batches([1, 2], bad)


class ProcessFutureTest(unittest.TestCase):
    def _future(self, result=None, exc=None):
        future = Future()
        if exc is not None:
            future.set_exception(exc)
        else:
            future.set_result(result)
        return future

    def test_none_result_is_dropped(self):
        results, errors = [], []
        pu._process_future(self._future(None), results, errors)
        self.assertEqual(results, [])
        self.assertEqual(errors, [])

    def test_falsy_results_are_kept(self):
        results, errors = [], []
        for value in (0, False, "", [], {}):
            pu._process_future(self._future(value), results, errors)
        self.assertEqual(results, [0, False, "", [], {}])
        self.assertEqual(errors, [])

    def test_exception_is_collected_and_reported(self):
        results, errors = [], []
        with mock.patch.object(pu, "safe_print") as printer:
            pu._process_future(self._future(exc=RuntimeError("boom")), results, errors)
        self.assertEqual(results, [])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], RuntimeError)
        self.assertIn("并行批次执行异常", printer.call_args.args[0])


class ParallelBatchExecuteTest(unittest.TestCase):
    def test_collects_all_results(self):
        def worker(batch):
            return sum(batch)

        results, errors = pu.parallel_batch_execute(list(range(5)), worker, batch_size=2)
        self.assertEqual(sorted(results), [1, 4, 5])
        self.assertEqual(errors, [])

    def test_collects_errors_without_aborting(self):
        def worker(batch):
            if 3 in batch:
                raise ValueError("bad batch")
            return sum(batch)

        with mock.patch.object(pu, "safe_print"):
            results, errors = pu.parallel_batch_execute([1, 2, 3, 4], worker, batch_size=1)
        self.assertEqual(sorted(results), [1, 2, 4])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)

    def test_progress_callback_counts(self):
        seen = []

        def worker(batch):
            return len(batch)

        pu.parallel_batch_execute(
            [1, 2, 3, 4, 5],
            worker,
            batch_size=2,
            progress_callback=lambda done, total: seen.append((done, total)),
        )
        self.assertEqual(seen, [(1, 3), (2, 3), (3, 3)])

    def test_pre_set_cancel_event_skips_processing(self):
        event = threading.Event()
        event.set()
        with mock.patch.object(pu, "safe_print"):
            results, errors = pu.parallel_batch_execute(
                [1, 2, 3], lambda batch: batch, batch_size=1, cancel_event=event
            )
        self.assertEqual(results, [])
        self.assertEqual(errors, [])


class RsyncCommandTest(unittest.TestCase):
    def test_rsync_cmd_contains_shared_options(self):
        with mock.patch.object(pu, "build_rsync_ssh_e_option", return_value="ssh -o X"):
            cmd = pu._rsync_cmd("src", "host:dest")
        self.assertEqual(cmd, ["rsync", "-avz", "-e", "ssh -o X", "src", "host:dest"])

    def test_pull_from_source_success(self):
        with (
            mock.patch.object(pu, "build_rsync_ssh_e_option", return_value="ssh"),
            mock.patch.object(pu, "run_command", return_value=(True, "", "")) as run,
        ):
            self.assertTrue(pu._pull_from_source("relay", "/data/a b.jar", "/tmp/x"))
        self.assertTrue(run.call_args.args[0][-2].startswith("relay:"))
        self.assertIn("a b.jar", run.call_args.args[0][-2])

    def test_pull_from_source_failure_logs(self):
        with (
            mock.patch.object(pu, "build_rsync_ssh_e_option", return_value="ssh"),
            mock.patch.object(pu, "run_command", return_value=(False, "", "denied")),
            mock.patch.object(pu, "_debug") as debug,
        ):
            self.assertFalse(pu._pull_from_source("relay", "/data/a", "/tmp/x"))
        self.assertIn("拉取失败", debug.call_args.args[0])


class RsyncTargetValidationTest(unittest.TestCase):
    """rsync 远端目标参数校验：拒绝选项形态/控制字符，不误伤合法形态。

    rsync 会把以 ``-`` 开头的 argv 元素当自身选项解析（``-e`` 可指定远端
    shell），因此 host/user 与 PR #95 的 ssh/scp 一样必须在拼 argv 前拦截。
    """

    INVALID_HOSTS = (
        "-oProxyCommand=sh -c id",
        "-e",
        "-",
        "  ",
        "host\nname",
        "host name",
        "@",
    )
    INVALID_REMOTES = (
        # user 部分非法
        "-oProxyCommand=sh@host",
        "u h@host",
        "u:h@host",
        "u/h@host",
        # host 部分非法（用户前缀会掩盖开头的 '-'）
        "user@-host",
        "user@-oProxyCommand=sh",
        # 第二个 '@' 落进 host
        "u@v@host",
    )
    LEGAL_REMOTES = (
        "relay",
        "deploy.user-1@relay",
        "10.0.0.1",
        "web-01.prod.example.com",
        # IPv6：方括号是 rsync 远端 shell 的规范写法，裸地址也不能误伤
        "[2001:db8::1]",
        "::1",
        "2001:db8::1",
        "应用服务器_1",
        # rsync daemon 语法：host 部分在 '::' 之前
        "relay::module",
        "deploy.user-1@relay::module",
    )

    def test_pull_rejects_illegal_host_and_never_runs_rsync(self):
        for remote in self.INVALID_HOSTS:
            with self.subTest(remote=remote):
                with (
                    mock.patch.object(pu, "build_rsync_ssh_e_option", return_value="ssh"),
                    mock.patch.object(pu, "_rsync_cmd") as rsync_cmd,
                    mock.patch.object(pu, "run_command") as run,
                    mock.patch.object(pu, "_debug") as debug,
                ):
                    self.assertFalse(pu._pull_from_source(remote, "/data/a", "/tmp/x"))
                rsync_cmd.assert_not_called()
                run.assert_not_called()
                self.assertIn("源主机非法", debug.call_args.args[0])

    def test_pull_rejects_illegal_user_or_host_in_remote_spec(self):
        for remote in self.INVALID_REMOTES:
            with self.subTest(remote=remote):
                with (
                    mock.patch.object(pu, "build_rsync_ssh_e_option", return_value="ssh"),
                    mock.patch.object(pu, "_rsync_cmd") as rsync_cmd,
                    mock.patch.object(pu, "run_command") as run,
                    mock.patch.object(pu, "_debug") as debug,
                ):
                    self.assertFalse(pu._pull_from_source(remote, "/data/a", "/tmp/x"))
                rsync_cmd.assert_not_called()
                run.assert_not_called()
                self.assertIn("源主机非法", debug.call_args.args[0])

    def test_pull_accepts_legal_remote_specs(self):
        for remote in self.LEGAL_REMOTES:
            with self.subTest(remote=remote):
                with (
                    mock.patch.object(pu, "build_rsync_ssh_e_option", return_value="ssh"),
                    mock.patch.object(pu, "run_command", return_value=(True, "", "")) as run,
                ):
                    self.assertTrue(pu._pull_from_source(remote, "/data/a", "/tmp/x"))
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0][-2], "{}:/data/a".format(remote))

    def test_split_rsync_remote_keeps_bracketed_and_bare_ipv6(self):
        self.assertEqual(pu._split_rsync_remote("[2001:db8::1]"), ("", "[2001:db8::1]"))
        self.assertEqual(pu._split_rsync_remote("::1"), ("", "::1"))
        self.assertEqual(pu._split_rsync_remote("2001:db8::1"), ("", "2001:db8::1"))
        self.assertEqual(pu._split_rsync_remote("u@[::1]::module"), ("u", "[::1]"))
        self.assertEqual(pu._split_rsync_remote("u@host::module"), ("u", "host"))


class ReportSyncResultTest(unittest.TestCase):
    def test_success(self):
        with (
            mock.patch.object(pu, "_debug") as debug,
            mock.patch.object(pu.time, "time", return_value=102.5),
        ):
            code = pu._report_sync_result(3, [], 3, 100.0)
        self.assertEqual(code, 0)
        self.assertIn("全部 3 台同步成功", debug.call_args.args[0])
        self.assertIn("2.50", debug.call_args.args[0])

    def test_failure_dedupes_hosts(self):
        failed = [("1.1.1.1", "a"), ("1.1.1.1", "b"), ("2.2.2.2", "c")]
        with (
            mock.patch.object(pu, "_debug") as debug,
            mock.patch.object(pu.time, "time", return_value=101.0),
        ):
            code = pu._report_sync_result(2, failed, 5, 100.0)
        self.assertEqual(code, 1)
        first = debug.call_args_list[0].args[0]
        self.assertIn("2/5 台同步失败", first)
        self.assertIn("1.1.1.1, 2.2.2.2", first)


class ParallelSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="xhm_sync_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmpdir, ignore_errors=True))

    def test_success_flow_and_cleanup(self):
        open(os.path.join(self.tmpdir, "a.jar"), "w").close()
        with (
            mock.patch.object(pu, "_make_sync_tmp_base", return_value=self.tmpdir),
            mock.patch.object(pu, "ensure_dir"),
            mock.patch.object(pu, "_pull_from_source", return_value=True),
            mock.patch("common.inventory_utils.parse_ips", return_value=["1.1.1.1"]),
            mock.patch.object(pu, "dispatch_files", return_value=(1, [])) as dispatch,
            mock.patch.object(pu, "run_command") as run,
            mock.patch.object(pu, "_debug"),
            mock.patch.object(pu, "_report_sync_result", return_value=0),
        ):
            code = pu.parallel_sync("relay", "/data/a.jar", "1.1.1.1", "/app")
        self.assertEqual(code, 0)
        dispatch.assert_called_once()
        self.assertEqual(dispatch.call_args.args[0], [os.path.join(self.tmpdir, "a.jar")])
        run.assert_called_once_with(["rm", "-rf", self.tmpdir])

    def test_pull_failure_returns_one(self):
        with (
            mock.patch.object(pu, "_make_sync_tmp_base", return_value=self.tmpdir),
            mock.patch.object(pu, "ensure_dir"),
            mock.patch.object(pu, "_pull_from_source", return_value=False),
            mock.patch.object(pu, "_debug"),
            mock.patch.object(pu, "run_command") as run,
        ):
            code = pu.parallel_sync("relay", "/data/a", "host", "/app")
        self.assertEqual(code, 1)
        self.assertEqual(run.call_args.args[0], ["rm", "-rf", self.tmpdir])

    def test_no_targets_resolved(self):
        with (
            mock.patch.object(pu, "_make_sync_tmp_base", return_value=self.tmpdir),
            mock.patch.object(pu, "ensure_dir"),
            mock.patch.object(pu, "_pull_from_source", return_value=True),
            mock.patch("common.inventory_utils.parse_ips", return_value=[]),
            mock.patch.object(pu, "_debug") as debug,
            mock.patch.object(pu, "run_command"),
        ):
            code = pu.parallel_sync("relay", "/data/a", "nohost", "/app")
        self.assertEqual(code, 1)
        self.assertIn("未解析到目标主机", debug.call_args.args[0])

    def test_no_files_pulled(self):
        with (
            mock.patch.object(pu, "_make_sync_tmp_base", return_value=self.tmpdir),
            mock.patch.object(pu, "ensure_dir"),
            mock.patch.object(pu, "_pull_from_source", return_value=True),
            mock.patch("common.inventory_utils.parse_ips", return_value=["1.1.1.1"]),
            mock.patch.object(pu.os, "listdir", return_value=[]),
            mock.patch.object(pu, "_debug") as debug,
            mock.patch.object(pu, "run_command"),
        ):
            code = pu.parallel_sync("relay", "/data/a", "1.1.1.1", "/app")
        self.assertEqual(code, 1)
        self.assertIn("未匹配到任何文件", debug.call_args.args[0])


class RunWithCleanupTest(unittest.TestCase):
    def test_success_captures_stdout(self):
        code = pu._run_with_cleanup([sys.executable, "-c", "print('hi')"], 10)
        self.assertEqual(code, (True, "hi", ""))

    def test_nonzero_captures_stderr(self):
        code = pu._run_with_cleanup(
            [sys.executable, "-c", "import sys; sys.stderr.write('bad'); sys.exit(3)"], 10
        )
        self.assertEqual(code, (False, "", "bad"))

    def test_timeout_kills_process(self):
        start = time.time()
        code = pu._run_with_cleanup([sys.executable, "-c", "import time; time.sleep(10)"], 0.2)
        self.assertLess(time.time() - start, 8)
        self.assertFalse(code[0])
        self.assertEqual(code[2], "执行超时（0.2s）")

    def test_zero_timeout_means_no_timeout(self):
        code = pu._run_with_cleanup([sys.executable, "-c", "print('x')"], 0)
        self.assertEqual(code, (True, "x", ""))

    def test_process_registered_and_unregistered(self):
        with (
            mock.patch.object(pu, "register_proc") as register,
            mock.patch.object(pu, "unregister_proc") as unregister,
        ):
            pu._run_with_cleanup([sys.executable, "-c", "pass"], 5)
        register.assert_called_once()
        unregister.assert_called_once()


class SyncOneTest(unittest.TestCase):
    def setUp(self):
        self.ssh = mock.patch.object(pu, "build_ssh_command", return_value=["ssh", "cmd"])
        self.ssh.start()
        self.addCleanup(self.ssh.stop)
        self.rsync = mock.patch.object(pu, "_rsync_cmd", return_value=["rsync", "x"])
        self.rsync.start()
        self.addCleanup(self.rsync.stop)

    def test_backup_failure(self):
        with mock.patch.object(pu, "_run_with_cleanup", return_value=(False, "", "denied")):
            result = pu._sync_one("1.1.1.1", "/tmp/a.jar", "/app", "20260101", 30)
        self.assertEqual(result, ("1.1.1.1", "备份失败: denied"))

    def test_backup_failure_without_stderr(self):
        with mock.patch.object(pu, "_run_with_cleanup", return_value=(False, "", "")):
            result = pu._sync_one("1.1.1.1", "/tmp/a.jar", "/app", "20260101", 30)
        self.assertEqual(result, ("1.1.1.1", "备份失败: 未知错误"))

    def test_rsync_failure(self):
        with mock.patch.object(
            pu, "_run_with_cleanup", side_effect=[(True, "", ""), (False, "", "rsync err")]
        ):
            result = pu._sync_one("1.1.1.1", "/tmp/a.jar", "/app/", "20260101", 30)
        self.assertEqual(result, ("1.1.1.1", "rsync 失败: rsync err"))

    def test_rejects_illegal_ip_without_executing_anything(self):
        for ip in ("-oProxyCommand=sh -c id", "-e", "-", "host name", "host\nname", "u@host"):
            with self.subTest(ip=ip):
                with (
                    mock.patch.object(pu, "_run_with_cleanup") as run,
                    mock.patch.object(pu, "build_ssh_command") as build,
                    mock.patch.object(pu, "_rsync_cmd") as rsync_cmd,
                ):
                    result = pu._sync_one(ip, "/tmp/a.jar", "/app", "20260101", 30)
                self.assertEqual(result[0], ip)
                self.assertIn("目标主机非法", result[1])
                run.assert_not_called()
                build.assert_not_called()
                rsync_cmd.assert_not_called()

    def test_rejects_illegal_user_without_executing_anything(self):
        for user in ("-oProxyCommand=sh", "u@h", "u:h", "u/h", "u h"):
            with self.subTest(user=user):
                with (
                    mock.patch.object(pu, "DEFAULT_USER", user),
                    mock.patch.object(pu, "_run_with_cleanup") as run,
                    mock.patch.object(pu, "_rsync_cmd") as rsync_cmd,
                ):
                    result = pu._sync_one("1.1.1.1", "/tmp/a.jar", "/app", "20260101", 30)
                self.assertEqual(result[0], "1.1.1.1")
                self.assertIn("目标主机非法", result[1])
                run.assert_not_called()
                rsync_cmd.assert_not_called()

    def test_success(self):
        with mock.patch.object(pu, "_run_with_cleanup", return_value=(True, "", "")) as run:
            result = pu._sync_one("1.1.1.1", "/tmp/a.jar", "/app/", "20260101", 30)
        self.assertIsNone(result)
        self.assertEqual(run.call_count, 2)
        # 备份命令必须把 cp 失败转成非 0 退出（评审 P1-4）
        backup_cmd = pu.build_ssh_command.call_args_list[0].args[1]
        self.assertIn("@@XHM_BAK_FAIL@@", backup_cmd)
        self.assertIn("/app/a.jar_20260101", backup_cmd)


class CollectDispatchResultsTest(unittest.TestCase):
    def test_mixed_results(self):
        ok = Future()
        ok.set_result(None)
        failed_future = Future()
        failed_future.set_result(("2.2.2.2", "boom"))
        raised = Future()
        raised.set_exception(RuntimeError("kaboom"))
        futures = {
            ok: ("/tmp/a.jar", "1.1.1.1"),
            failed_future: ("/tmp/a.jar", "2.2.2.2"),
            raised: ("/tmp/b.jar", "3.3.3.3"),
        }
        failed = []
        with mock.patch.object(pu, "_debug") as debug:
            pu._collect_dispatch_results(futures, failed)
        self.assertIn(("2.2.2.2", "boom"), failed)
        self.assertEqual(len(failed), 2)
        joined = "\n".join(call.args[0] for call in debug.call_args_list)
        self.assertIn("[OK]", joined)
        self.assertIn("执行异常: kaboom", joined)


class DispatchFilesTest(unittest.TestCase):
    def test_empty_file_list_returns_failure_marker(self):
        with mock.patch.object(pu, "_debug") as debug:
            success, failed = pu.dispatch_files([], ["1.1.1.1"], "/app")
        self.assertEqual(success, 0)
        self.assertEqual(failed, [("all", "源文件列表为空，未分发任何文件")])
        self.assertIn("不执行任何传输", debug.call_args.args[0])

    def test_empty_host_list_counts_as_no_tasks(self):
        success, failed = pu.dispatch_files(["/tmp/a.jar"], [], "/app")
        self.assertEqual(success, 0)
        self.assertEqual(failed, [("all", "源文件列表为空，未分发任何文件")])

    def test_partial_failures_counted_by_host(self):
        def fake_sync(ip, local_src, dest_path, bak_suffix, timeout):
            if ip == "2.2.2.2":
                return ip, "boom"
            return None

        with (
            mock.patch.object(pu, "get_dynamic_parallel_count", return_value=2),
            mock.patch.object(pu, "_sync_one", side_effect=fake_sync),
            mock.patch.object(pu, "_debug"),
        ):
            success, failed = pu.dispatch_files(
                ["/tmp/a.jar", "/tmp/b.jar"], ["1.1.1.1", "2.2.2.2"], "/app", timeout=5
            )
        self.assertEqual(success, 1)
        self.assertEqual(len(failed), 2)
        self.assertEqual({ip for ip, _ in failed}, {"2.2.2.2"})

    def test_all_success(self):
        with (
            mock.patch.object(pu, "get_dynamic_parallel_count", return_value=2),
            mock.patch.object(pu, "_sync_one", return_value=None),
            mock.patch.object(pu, "_debug"),
        ):
            success, failed = pu.dispatch_files(["/tmp/a.jar"], ["1.1.1.1"], "/app")
        self.assertEqual(success, 1)
        self.assertEqual(failed, [])


class SplitRsyncRemoteTypeGuardTest(unittest.TestCase):
    """非 str 远端目标按 ``SSHConnectionError`` 失败（与 ssh_utils 同一契约）。"""

    def test_non_str_remote_raises_connection_error(self):
        from common.exceptions import SSHConnectionError

        for bad in (None, 123, b"host", 3.5):
            with self.subTest(remote=bad):
                with self.assertRaises(SSHConnectionError) as ctx:
                    pu._split_rsync_remote(bad)
                message = str(ctx.exception)
                self.assertIn(repr(bad), message)
                self.assertIn(type(bad).__name__, message)

    def test_pull_from_source_non_str_remote_returns_false(self):
        # _pull_from_source 只捕获 SSHConnectionError，应保持 (bool) 契约且不跑 rsync
        with (
            mock.patch.object(pu, "_rsync_cmd") as rsync_cmd,
            mock.patch.object(pu, "run_command") as run,
            mock.patch.object(pu, "_debug") as debug,
        ):
            self.assertFalse(pu._pull_from_source(None, "/data/a", "/tmp/x"))
        rsync_cmd.assert_not_called()
        run.assert_not_called()
        self.assertIn("源主机非法", debug.call_args.args[0])

    def test_legal_str_remotes_are_unchanged(self):
        self.assertEqual(pu._split_rsync_remote("u@[::1]::module"), ("u", "[::1]"))
        self.assertEqual(pu._split_rsync_remote("u@host::module"), ("u", "host"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
