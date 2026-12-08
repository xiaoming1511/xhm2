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

        with mock.patch.object(
            del_redis, "_process_single_node", side_effect=fake_node
        ), mock.patch.object(
            del_redis, "_parallel_node_workers", return_value=3
        ), mock.patch.object(
            del_redis, "_resolve_host", side_effect=lambda host: host
        ), mock.patch.object(del_redis, "safe_print") as printer:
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

        with mock.patch.object(
            del_redis, "_process_single_node", side_effect=fake_node
        ), mock.patch.object(
            del_redis, "_parallel_node_workers", return_value=2
        ), mock.patch.object(del_redis, "get_password", return_value="pw"), mock.patch.object(
            del_redis, "_resolve_host", side_effect=lambda host: host
        ), mock.patch.object(del_redis, "safe_print") as printer:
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

        with mock.patch.object(
            del_redis, "_process_single_node", side_effect=fake_node
        ), mock.patch.object(
            del_redis, "_parallel_node_workers", return_value=2
        ), mock.patch.object(
            del_redis, "_resolve_host", side_effect=lambda host: host
        ), mock.patch.object(del_redis, "safe_print"):
            results = del_redis._process_nodes(["1", "2", "3"], "cache", "cli", [], want_auth=False)

        self.assertEqual(results, [False, True, True])

    def test_worker_exception_marks_node_failed(self):
        def fake_node(ip_num, *args, **kwargs):
            if ip_num == "2":
                raise RuntimeError("boom")
            return True

        with mock.patch.object(
            del_redis, "_process_single_node", side_effect=fake_node
        ), mock.patch.object(
            del_redis, "_parallel_node_workers", return_value=2
        ), mock.patch.object(
            del_redis, "_resolve_host", side_effect=lambda host: host
        ), mock.patch.object(del_redis, "safe_print") as printer:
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
        with mock.patch.object(del_redis, "_remote_redis", side_effect=replies), mock.patch.object(
            del_redis, "_resolve_host", side_effect=lambda host: host
        ), mock.patch.object(del_redis, "safe_print") as printer, mock.patch(
            "modules.tools.config.RELOAD_WAIT_SEC", 0
        ), mock.patch("modules.tools.config.RELOAD_MAX_RETRIES", 1):
            output = []
            ok = del_redis._process_single_node("1", 0, 1, "cache", "cli", [], "", output=output)

        self.assertTrue(ok)
        printer.assert_not_called()
        self.assertTrue(any("[GET] old-value" in line for line in output))
        self.assertTrue(any("缓存已重新加载" in line for line in output))


class MainExitCodeTest(unittest.TestCase):
    def _run_main(self, node_results):
        argv = ["del_redis", "cache-key", "3"]
        with mock.patch.object(del_redis, "_assert_local_modules"), mock.patch.object(
            del_redis, "_parse_args", return_value=("cache-key", ["1", "2"])
        ), mock.patch.object(
            del_redis, "_get_redis_config", return_value=("cli", [])
        ), mock.patch.object(del_redis, "_confirm_del"), mock.patch.object(
            del_redis, "_resolve_host", side_effect=lambda host: host
        ), mock.patch.object(
            del_redis, "_process_nodes", return_value=node_results
        ), mock.patch.object(del_redis, "safe_print"), mock.patch.object(sys, "argv", argv):
            del_redis.main()

    def test_any_failure_exits_two(self):
        with self.assertRaises(SystemExit) as ctx:
            self._run_main([True, False])
        self.assertEqual(ctx.exception.code, 2)

    def test_all_success_does_not_exit(self):
        self._run_main([True, True])


if __name__ == "__main__":
    unittest.main()
