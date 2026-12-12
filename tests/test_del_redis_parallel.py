# -*- coding: utf-8 -*-
"""del_redis 节点并行执行、进度输出与输出缓冲回归测试。"""

import os
import sys
import threading
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.tools import del_redis


class ProcessNodesTest(unittest.TestCase):
    def test_all_nodes_run_parallel_and_output_in_order(self):
        # Barrier 证明三个节点确实同时进入 worker；若退化为串行，
        # barrier 超时抛 BrokenBarrierError，测试即失败（不依赖 sleep 竞态）。
        barrier = threading.Barrier(3)
        seen = []
        lock = threading.Lock()

        def fake_node(ip_num, idx, total, cache_key, cli, extra_args, password="", output=None):
            barrier.wait(timeout=5)
            with lock:
                seen.append(ip_num)
            output.append("node-{0}".format(ip_num))
            return True

        with (
            mock.patch.object(del_redis, "_process_single_node", side_effect=fake_node),
            mock.patch.object(del_redis, "_parallel_node_workers", return_value=3),
            mock.patch.object(del_redis, "_resolve_host", side_effect=lambda host: host),
            mock.patch.object(del_redis, "safe_print") as printer,
        ):
            results = del_redis._process_nodes(["3", "1", "2"], "cache", "cli", [], want_auth=False)

        self.assertEqual(results, [True, True, True])
        self.assertEqual(sorted(seen), ["1", "2", "3"])
        # 完成顺序由线程调度决定，但打印必须按 ip_num_list 顺序。
        printed = [call.args[0] for call in printer.call_args_list]
        detail = [line for line in printed if line.startswith("node-")]
        self.assertEqual(detail, ["node-3", "node-1", "node-2"])

    def test_start_lines_printed_before_any_detail_block(self):
        """并行时先打印各节点开始信息，最终明细仍按 ip_num_list 顺序。"""

        def fake_node(ip_num, idx, total, cache_key, cli, extra_args, password="", output=None):
            output.append("node-{0}".format(ip_num))
            return True

        with (
            mock.patch.object(del_redis, "_process_single_node", side_effect=fake_node),
            mock.patch.object(del_redis, "_parallel_node_workers", return_value=2),
            mock.patch.object(del_redis, "get_password", return_value="pw"),
            mock.patch.object(del_redis, "_resolve_host", side_effect=lambda host: host),
            mock.patch.object(del_redis, "safe_print") as printer,
        ):
            del_redis._process_nodes(["2", "1"], "cache", "cli", [], want_auth=True)

        printed = [call.args[0] for call in printer.call_args_list]
        starts = [line for line in printed if "开始处理" in line]
        self.assertEqual(len(starts), 2)
        # 开始行按 ip_num_list 顺序，且都出现在任何完成块之前
        first_detail = next(pos for pos, line in enumerate(printed) if line.startswith("node-"))
        self.assertTrue(all(printed.index(line) < first_detail for line in starts))
        self.assertIn("Redis节点2", starts[0])
        self.assertIn("Redis节点1", starts[1])
        self.assertIn("认证=注入 REDISCLI_AUTH", starts[0])
        # 最终明细仍按 ip_num_list 顺序
        detail = [line for line in printed if line.startswith("node-")]
        self.assertEqual(detail, ["node-2", "node-1"])

    def test_false_result_preserved_in_node_order(self):
        def fake_node(ip_num, *args, **kwargs):
            kwargs["output"].append("node-" + ip_num)
            return ip_num != "1"

        with (
            mock.patch.object(del_redis, "_process_single_node", side_effect=fake_node),
            mock.patch.object(del_redis, "_parallel_node_workers", return_value=2),
            mock.patch.object(del_redis, "_resolve_host", side_effect=lambda host: host),
            mock.patch.object(del_redis, "safe_print"),
        ):
            results = del_redis._process_nodes(["1", "2", "3"], "cache", "cli", [], want_auth=False)

        self.assertEqual(results, [False, True, True])

    def test_worker_exception_marks_node_failed(self):
        def fake_node(ip_num, *args, **kwargs):
            if ip_num == "2":
                raise RuntimeError("boom")
            return True

        with (
            mock.patch.object(del_redis, "_process_single_node", side_effect=fake_node),
            mock.patch.object(del_redis, "_parallel_node_workers", return_value=2),
            mock.patch.object(del_redis, "_resolve_host", side_effect=lambda host: host),
            mock.patch.object(del_redis, "safe_print") as printer,
        ):
            results = del_redis._process_nodes(["1", "2"], "cache", "cli", [], want_auth=False)

        self.assertEqual(results, [True, False])
        printed = "\n".join(call.args[0] for call in printer.call_args_list)
        self.assertIn("节点 2 执行异常", printed)


class SingleNodeOutputSinkTest(unittest.TestCase):
    def test_output_sink_avoids_direct_print(self):
        replies = [
            (True, "PONG"),
            (True, "old-value"),
            (True, "1"),
            (True, "new-value"),
        ]
        with (
            mock.patch.object(del_redis, "_remote_redis", side_effect=replies),
            mock.patch.object(del_redis, "_resolve_host", side_effect=lambda host: host),
            mock.patch.object(del_redis, "safe_print") as printer,
            mock.patch("modules.tools.config.RELOAD_WAIT_SEC", 0),
            mock.patch("modules.tools.config.RELOAD_MAX_RETRIES", 1),
        ):
            output = []
            ok = del_redis._process_single_node("1", 0, 1, "cache", "cli", [], "", output=output)

        self.assertTrue(ok)
        printer.assert_not_called()
        self.assertTrue(any("[GET] old-value" in line for line in output))
        self.assertTrue(any("缓存已重新加载" in line for line in output))


class SerialFallbackTest(unittest.TestCase):
    """workers==1 时退回串行循环：顺序、失败隔离与异常记录必须一致。"""

    def test_workers_one_runs_nodes_in_order_without_thread_pool(self):
        calls = []

        def fake_node(ip_num, idx, total, *args, **kwargs):
            calls.append((ip_num, idx, total))
            kwargs["output"].append("node-{0}".format(ip_num))
            return ip_num != "2"

        with (
            mock.patch.object(del_redis, "_process_single_node", side_effect=fake_node),
            mock.patch.object(del_redis, "_parallel_node_workers", return_value=1),
            mock.patch.object(
                del_redis,
                "ThreadPoolExecutor",
                side_effect=AssertionError("workers==1 不应建线程池"),
            ),
            mock.patch.object(del_redis, "_resolve_host", side_effect=lambda host: host),
            mock.patch.object(del_redis, "safe_print") as printer,
        ):
            results = del_redis._process_nodes(["3", "1", "2"], "cache", "cli", [], want_auth=False)

        # 串行回退仍按 ip_num_list 顺序逐个执行，且序号/总数正确。
        self.assertEqual(calls, [("3", 0, 3), ("1", 1, 3), ("2", 2, 3)])
        self.assertEqual(results, [True, True, False])
        detail = [
            call.args[0] for call in printer.call_args_list if call.args[0].startswith("node-")
        ]
        self.assertEqual(detail, ["node-3", "node-1", "node-2"])

    def test_workers_one_exception_is_isolated_and_later_nodes_still_run(self):
        executed = []

        def fake_node(ip_num, *args, **kwargs):
            executed.append(ip_num)
            if ip_num == "1":
                raise RuntimeError("boom")
            return True

        with (
            mock.patch.object(del_redis, "_process_single_node", side_effect=fake_node),
            mock.patch.object(del_redis, "_parallel_node_workers", return_value=1),
            mock.patch.object(del_redis, "_resolve_host", side_effect=lambda host: host),
            mock.patch.object(del_redis, "safe_print") as printer,
        ):
            results = del_redis._process_nodes(["1", "2"], "cache", "cli", [], want_auth=False)

        # 单节点异常不能中断后续节点，结果位置与串行语义一致。
        self.assertEqual(executed, ["1", "2"])
        self.assertEqual(results, [False, True])
        printed = "\n".join(call.args[0] for call in printer.call_args_list)
        self.assertIn("节点 1 执行异常", printed)


class ParallelWorkersDefaultTest(unittest.TestCase):
    """并行度取配置且保守钳制，缺省/异常时回落到 4。"""

    def test_reads_defaults_section_with_fallback_four(self):
        with mock.patch("common.framework_config.get", return_value=2) as getter:
            self.assertEqual(del_redis._parallel_node_workers(3), 2)
        getter.assert_called_once_with("defaults", "parallel_workers", 4)

    def test_missing_config_key_uses_hardcoded_default(self):
        # 配置缺失时 get() 返回传入的默认值，并行度应保守回落到 4。
        def fake_get(section, key, default=None):
            return default

        with mock.patch("common.framework_config.get", side_effect=fake_get):
            self.assertEqual(del_redis._parallel_node_workers(8), 4)

    def test_zero_nodes_still_returns_at_least_one(self):
        with mock.patch("common.framework_config.get", return_value=4):
            self.assertEqual(del_redis._parallel_node_workers(0), 1)


class PerNodePasswordTest(unittest.TestCase):
    """--with-auth 时口令在主线程按节点预取，再随节点任务传入工作线程。"""

    def test_passwords_fetched_in_node_order_before_workers_start(self):
        events = []
        lock = threading.Lock()

        def fake_get_password(ip_num):
            events.append("pw:" + ip_num)
            return "pw-" + ip_num

        def fake_node(ip_num, idx, total, cache_key, cli, extra_args, password="", output=None):
            with lock:
                events.append("run:" + ip_num)
            output.append("node-{0}:{1}".format(ip_num, password))
            return True

        with (
            mock.patch.object(del_redis, "_process_single_node", side_effect=fake_node),
            mock.patch.object(del_redis, "_parallel_node_workers", return_value=2),
            mock.patch.object(del_redis, "get_password", side_effect=fake_get_password),
            mock.patch.object(del_redis, "_resolve_host", side_effect=lambda host: host),
            mock.patch.object(del_redis, "safe_print") as printer,
        ):
            results = del_redis._process_nodes(["2", "1"], "cache", "cli", [], want_auth=True)

        self.assertEqual(results, [True, True])
        # 口令预取发生在任何工作线程启动之前，且按 ip_num_list 顺序。
        self.assertEqual(events[:2], ["pw:2", "pw:1"])
        self.assertTrue(all(not event.startswith("run:") for event in events[:2]))
        # 每个节点拿到自己的口令；输出仍按节点顺序整块打印。
        detail = [
            call.args[0] for call in printer.call_args_list if call.args[0].startswith("node-")
        ]
        self.assertEqual(detail, ["node-2:pw-2", "node-1:pw-1"])


class ProgressLineTest(unittest.TestCase):
    """提交任务前按节点顺序打印进度行（地址与认证方式）。"""

    def test_progress_lines_follow_node_order_and_show_resolved_address(self):
        addresses = {"redisa1": "10.108.232.189", "redisb1": "10.108.232.197"}
        with (
            mock.patch.object(del_redis, "_resolve_host", side_effect=lambda host: addresses[host]),
            mock.patch.object(del_redis, "safe_print") as printer,
        ):
            del_redis._emit_node_starts(["2", "1"], want_auth=False)

        lines = [call.args[0] for call in printer.call_args_list]
        self.assertEqual(len(lines), 2)
        self.assertIn("[→] [1/2] Redis节点2(redisb1) 开始处理: 地址=10.108.232.197", lines[0])
        self.assertIn("认证=沿用节点本机 rediscli 配置（不注入口令）", lines[0])
        self.assertIn("[→] [2/2] Redis节点1(redisa1) 开始处理: 地址=10.108.232.189", lines[1])
        self.assertIn("认证=沿用节点本机 rediscli 配置（不注入口令）", lines[1])


class ParallelSpeedupBenchmarkTest(unittest.TestCase):
    """确定性基准：用屏障波次模拟每节点延迟，不依赖真实 sleep。

    8 个模拟节点、并发 4：串行需 8 个「tick」（每节点一次），并行只需
    ceil(8/4)=2 个「tick」。Barrier 的 generation 计数证明工作线程确实
    同时会合，而不是仅靠调度巧合；据此换算的耗时对比可复现、无竞态。
    """

    NODES = 8
    WORKERS = 4
    #: 单个 tick 对应一次重载轮询等待（framework.yaml reload_wait_sec）。
    TICK_MS = 3000

    def test_parallel_needs_two_waves_serial_needs_eight(self):
        nodes = [str(i) for i in range(1, self.NODES + 1)]

        # 串行基线：workers==1，每个节点独占一个 tick。
        serial_steps = []

        def serial_node(ip_num, idx, total, *args, **kwargs):
            serial_steps.append(ip_num)
            kwargs["output"].append("node-" + ip_num)
            return True

        with (
            mock.patch.object(del_redis, "_process_single_node", side_effect=serial_node),
            mock.patch.object(del_redis, "_parallel_node_workers", return_value=1),
            mock.patch.object(del_redis, "safe_print"),
        ):
            self.assertTrue(del_redis._process_nodes(nodes, "cache", "cli", [], want_auth=False))
        self.assertEqual(serial_steps, nodes)

        # 并行：4 个工作线程每波在 Barrier 会合一次，共 2 波。
        waves = [0]
        barrier = threading.Barrier(
            self.WORKERS,
            timeout=5,
            action=lambda: waves.__setitem__(0, waves[0] + 1),
        )

        def parallel_node(ip_num, idx, total, *args, **kwargs):
            barrier.wait(timeout=5)
            kwargs["output"].append("node-" + ip_num)
            return True

        with (
            mock.patch.object(del_redis, "_process_single_node", side_effect=parallel_node),
            mock.patch.object(del_redis, "_parallel_node_workers", return_value=self.WORKERS),
            mock.patch.object(del_redis, "safe_print"),
        ):
            self.assertTrue(del_redis._process_nodes(nodes, "cache", "cli", [], want_auth=False))

        self.assertEqual(waves[0], self.NODES // self.WORKERS)
        serial_ms = len(serial_steps) * self.TICK_MS
        parallel_ms = waves[0] * self.TICK_MS
        self.assertEqual((serial_ms, parallel_ms), (24000, 6000))
        self.assertEqual(serial_ms / parallel_ms, self.WORKERS)


class MainExitCodeTest(unittest.TestCase):
    def _run_main(self, node_results):
        argv = ["del_redis", "cache-key", "3"]
        with (
            mock.patch.object(del_redis, "_assert_local_modules"),
            mock.patch.object(del_redis, "_parse_args", return_value=("cache-key", ["1", "2"])),
            mock.patch.object(del_redis, "_get_redis_config", return_value=("cli", [])),
            mock.patch.object(del_redis, "_confirm_del"),
            mock.patch.object(del_redis, "_resolve_host", side_effect=lambda host: host),
            mock.patch.object(del_redis, "_process_nodes", return_value=node_results),
            mock.patch.object(del_redis, "safe_print"),
            mock.patch.object(sys, "argv", argv),
        ):
            del_redis.main()

    def test_any_failure_exits_two(self):
        with self.assertRaises(SystemExit) as ctx:
            self._run_main([True, False])
        self.assertEqual(ctx.exception.code, 2)

    def test_all_success_does_not_exit(self):
        self._run_main([True, True])


if __name__ == "__main__":
    unittest.main()
