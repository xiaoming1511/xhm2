#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""覆盖率收尾：modules 侧错误/边界/回退分支补测。

只补既有用例未覆盖的分支，全部用 ``unittest.mock`` 构造确定性输入，不连接
集群/网络、不依赖 root、不向真实进程发信号：

- ``del_redis``：远端执行适配层（签名探测失败、TypeError 降级 heredoc）、
  自检脚本读取失败、wrapper 二进制/空内容、PING 无输出、调试结论分支；
- ``process_monitor``：logger handler 清理、自有线程池分支、console
  空行、未匹配分组、空 temp、handler 关闭异常、无 --cluster 解析；
- ``task_preparer`` / ``execute_sql``：动态导入失败、延迟 hint_analyzer、
  running.txt 读取、timeout=0、二次安全校验拒绝、导出入口默认值；
- ``hint_analyzer``：旧式逗号连接的空段/无法解析段/关键字别名、空 pairs、
  未知行数、两表都被过滤的驱动选择；
- ``gonghao``：空行跳过；
- ``beifen``：目录读取失败、非 JSON 失败提示、退出码、回滚解析/抢锁失败；
- ``check_nacos``：http 客户端惰性创建、httpx 异常回退 curl、口令读取；
- ``dpzs`` / ``dpzs_collect``：非法字段序号、空分隔符以外的空行/列数不足、
  无数据行、collect handler、共享层导入回退；
- ``manage_service``：交互循环的退出/空动作/空服务分支；
- ``dedup_state``：抢锁重试与 os.replace 重试耗尽。
"""

import importlib
import os
import sys
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import common.importer as importer
from common.exceptions import ValidationError, XhmError
from modules.alert.sendsms import dedup_state
from modules.deploy.beifen import beifen
from modules.monitor.check_nacos import check_nacos
from modules.monitor.gonghao import gonghao
from modules.monitor.process_monitor import monitor
from modules.report.dpzs_data import dpzs, dpzs_collect
from modules.sql.execute_sql import execute_sql, hint_analyzer, task_preparer
from modules.tools import del_redis, manage_service


class DelRedisRemoteExecTest(unittest.TestCase):
    """del_redis 远端执行适配层的新旧签名兼容。"""

    def test_signature_probe_failure_assumes_new_interface(self):
        """函数被装饰器包裹取不到签名时，按新版签名透传 stdin_data。"""

        def fake_remote(host, command, timeout=60, stdin_data=None, user=None):
            return True, stdin_data or command

        with (
            mock.patch("inspect.signature", side_effect=TypeError("no signature")),
            mock.patch.object(del_redis, "run_remote_command", fake_remote),
        ):
            self.assertEqual(del_redis._remote_exec("h", "cmd", stdin_data="body"), (True, "body"))

    def test_typeerror_falls_back_to_heredoc(self):
        """旧版 ssh_utils 拒收 stdin_data 时必须改走 heredoc 重试一次。"""
        calls = []

        def flaky(host, command, timeout=60, stdin_data=None, user=None):
            calls.append(stdin_data)
            if len(calls) == 1:
                raise TypeError("unexpected keyword argument 'stdin_data'")
            return True, command

        with mock.patch.object(del_redis, "run_remote_command", flaky):
            ok, output = del_redis._remote_exec("h", "cmd", stdin_data="echo hi")
        self.assertTrue(ok)
        self.assertIn("__XHM_EOF__", output)
        self.assertEqual(calls, ["echo hi", None])

    def test_typeerror_without_stdin_is_reraised(self):
        """没有 stdin_data 时 TypeError 不是兼容问题，必须原样抛出。"""

        def broken(host, command, timeout=60, user=None):
            raise TypeError("real bug")

        with mock.patch.object(del_redis, "run_remote_command", broken):
            with self.assertRaises(TypeError):
                del_redis._remote_exec("h", "cmd")


class DelRedisDebugTest(unittest.TestCase):
    """--debug 只读自检的输出分支。"""

    def test_local_self_read_failure_logged(self):
        """脚本自身不可读时记录告警并继续，不能让自检整体崩掉。"""
        with (
            mock.patch.object(del_redis, "run_command", return_value=(True, "", "")),
            mock.patch.object(del_redis, "_dbg_section"),
            mock.patch.object(del_redis, "_dbg") as dbg,
            mock.patch("builtins.open", side_effect=OSError("denied")),
        ):
            del_redis._dbg_local("rediscli", [], False)
        self.assertTrue(any("读取脚本自身失败" in str(call) for call in dbg.call_args_list))

    def test_wrapper_binary_skipped(self):
        """wrapper 是二进制/不可读时只提示并跳过内容查看。"""
        with (
            mock.patch.object(del_redis, "_resolve_host", return_value="1.2.3.4"),
            mock.patch.object(del_redis, "_remote_exec", return_value=(True, "__XHM_BINARY__")),
            mock.patch.object(del_redis, "_dbg") as dbg,
        ):
            del_redis._dbg_cli_script("h", "/usr/bin/rediscli")
        self.assertTrue(any("不是 shell 脚本" in str(call) for call in dbg.call_args_list))

    def test_wrapper_empty_body_skipped(self):
        """wrapper 输出只有标记行/空行时提示无内容可读。"""
        with (
            mock.patch.object(del_redis, "_resolve_host", return_value="1.2.3.4"),
            mock.patch.object(del_redis, "_remote_exec", return_value=(True, "__XHM_SCRIPT__\n\n")),
            mock.patch.object(del_redis, "_dbg") as dbg,
        ):
            del_redis._dbg_cli_script("h", "/usr/bin/rediscli")
        self.assertTrue(any("无内容可读" in str(call) for call in dbg.call_args_list))

    def test_ping_failure_without_body_prints_placeholder(self):
        """PING 失败且远端无任何输出时补一行占位，便于判断脚本没跑完。"""
        with (
            mock.patch.object(del_redis, "_remote_redis", return_value=(False, "")),
            mock.patch.object(del_redis, "_dbg") as dbg,
        ):
            self.assertEqual(del_redis._dbg_probe_ping("h", "cli", [], ""), "CONN")
        self.assertTrue(any("无任何输出" in str(call) for call in dbg.call_args_list))

    def _run_debug(self, node_marks):
        """执行 run_debug，所有外部探测替换为指定标记序列。"""
        with (
            mock.patch.object(del_redis, "_assert_local_modules"),
            mock.patch.object(del_redis, "_debug_cache_key", return_value="k"),
            mock.patch.object(del_redis, "_get_redis_config", return_value=("cli", [])),
            mock.patch.object(
                del_redis, "_debug_targets", return_value=[("1", "10.0.0.1"), ("2", "10.0.0.2")]
            ),
            mock.patch.object(del_redis, "_dbg_local"),
            mock.patch.object(del_redis, "_dbg_env"),
            mock.patch.object(del_redis, "_dbg_section"),
            mock.patch.object(del_redis, "_dbg") as dbg,
            mock.patch.object(del_redis, "_dbg_node_probe", side_effect=node_marks),
            mock.patch.object(del_redis, "safe_print"),
        ):
            del_redis.run_debug([])
        return dbg

    def test_all_ssh_failure_conclusion(self):
        """所有节点 SSH 不通时明确指向网络/DNS，而不是 Redis。"""
        dbg = self._run_debug(["SSH", "SSH"])
        self.assertTrue(any("全部节点 SSH 不通" in str(call) for call in dbg.call_args_list))

    def test_auth_conclusion(self):
        """节点要求认证时提示加 --with-auth。"""
        dbg = self._run_debug(["AUTH", "AUTH"])
        self.assertTrue(any("要求认证" in str(call) for call in dbg.call_args_list))

    def test_conn_conclusion(self):
        """SSH 通但客户端不可用时指向 rediscli/实例。"""
        dbg = self._run_debug(["CONN", "CONN"])
        self.assertTrue(any("rediscli 不可用" in str(call) for call in dbg.call_args_list))

    def test_mixed_conclusion(self):
        """结果混合时提示逐节点查看 FAIL 行。"""
        dbg = self._run_debug(["OK", "SSH"])
        self.assertTrue(any("混合结果" in str(call) for call in dbg.call_args_list))


class ProcessMonitorTest(unittest.TestCase):
    """process_monitor 的 logger/probe/收尾边界。"""

    def tearDown(self):
        monitor._cluster_loggers.clear()
        monitor._cluster_temp_lines.clear()

    def test_setup_logger_closes_old_handlers(self):
        """同进程重复初始化 logger 时先关闭旧 handler，避免句柄泄漏。"""
        monitor.setup_cluster_logger({}, "jar", "c", True, False)
        logger = monitor.setup_cluster_logger({}, "jar", "c", False, False)
        self.assertEqual(logger.handlers, [])

    def test_probe_hosts_own_thread_pool(self):
        """未传入共享池且 worker>1 时自行建池，结果顺序与输入一致。"""
        with mock.patch.object(monitor, "_probe_workers", return_value=2):
            result = monitor._probe_hosts([("a", {}), ("b", {})], lambda ip, _item: ip, "lbl")
        self.assertEqual(result, ["a", "b"])

    def test_jar_cluster_console_header_and_blank_line(self):
        """JAR 集群在 console 模式下打印集群标题与结尾空行。"""
        logger = mock.Mock()
        with (
            mock.patch.object(monitor, "setup_cluster_logger"),
            mock.patch.dict(monitor._cluster_loggers, {"jar:c1": logger}),
            mock.patch.object(monitor, "_probe_hosts", return_value=[None]),
            mock.patch.object(monitor, "_monitor_jar_node"),
        ):
            monitor.monitor_jar_cluster(
                "c1", [{"name": "1.2.3.4"}], {}, "wasadmin", {}, True, False
            )
        logger.info.assert_any_call("JAR 集群: c1", extra={"output_type": "console"})
        logger.info.assert_any_call("", extra={"output_type": "console"})

    def test_generic_cluster_console_header_and_blank_line(self):
        """通用集群（nginx/redis/nacos）同样输出标题与结尾空行。"""
        logger = mock.Mock()
        with (
            mock.patch.object(monitor, "setup_cluster_logger"),
            mock.patch.dict(monitor._cluster_loggers, {"nginx:c2": logger}),
            mock.patch.object(monitor, "_probe_hosts", return_value=[None]),
            mock.patch.object(monitor, "_monitor_generic_node"),
        ):
            monitor.monitor_generic_cluster(
                "nginx", "c2", [{"name": "1.2.3.4"}], "wasadmin", {}, True, False
            )
        logger.info.assert_any_call("NGINX 集群: c2", extra={"output_type": "console"})
        logger.info.assert_any_call("", extra={"output_type": "console"})

    def test_all_services_skips_unmatched_groups(self):
        """--all 时清单里与 service prefix 无关的分组必须跳过。"""
        services = {"jar": {"prefix": "jar"}}
        hosts = {"other": [{"name": "x"}], "jar_c1": [{"name": "1.2.3.4"}]}
        with (
            mock.patch.object(monitor, "_build_monitor_context", return_value=object()),
            mock.patch.object(monitor, "_run_cluster_strategy") as run_strategy,
            mock.patch.object(monitor, "_service_strategy", return_value="strategy"),
        ):
            monitor._monitor_all_services(services, hosts, {}, "u", {}, True, False)
        self.assertEqual(run_strategy.call_count, 1)

    def test_write_temp_results_skips_empty_cluster(self):
        """没有结果行的集群不写空文件。"""
        monitor._cluster_temp_lines["jar:empty"] = []
        directory = tempfile.mkdtemp(prefix="xhm_monitor_")
        with mock.patch.object(monitor, "safe_print"):
            monitor._write_temp_results(
                {"output_dir": directory, "encoding": "utf-8", "output_subdirs": {}}, False
            )
        self.assertFalse(os.path.exists(os.path.join(directory, "jar", "empty")))

    def test_close_cluster_loggers_swallows_handler_errors(self):
        """handler 已失效时 flush/close 抛错不能阻止其余 handler 清理。"""
        handler = mock.Mock()
        handler.flush.side_effect = OSError("closed")
        fake_logger = SimpleNamespace(handlers=[handler], removeHandler=mock.Mock())
        with mock.patch.dict(monitor._cluster_loggers, {"m:c": fake_logger}, clear=True):
            monitor._close_cluster_loggers()
        self.assertEqual(monitor._cluster_loggers, {})
        # flush 抛错后同一 try 内跳过 close，但 handler 仍必须从 logger 摘除
        handler.flush.assert_called_once_with()
        fake_logger.removeHandler.assert_called_once_with(handler)

    def test_resolve_requested_services_without_cluster(self):
        """未指定 --cluster 时只返回显式指定的服务，不做分组匹配。"""
        args = SimpleNamespace(cluster=None)
        self.assertEqual(monitor._resolve_requested_services(args, [], {}, {}), {})


class TaskPreparerTest(unittest.TestCase):
    """task_preparer 的导入、日志与校验边界。"""

    def test_sql_safety_import_failure_is_fatal(self):
        """安全校验模块缺失必须立即失败，不能降级为不校验。"""
        try:
            with mock.patch.object(importer, "import_sibling", side_effect=ImportError("missing")):
                with self.assertRaises(ImportError):
                    importlib.reload(task_preparer)
        finally:
            importlib.reload(task_preparer)

    def test_get_hint_analyzer_lazy_load(self):
        """延迟加载返回真实 hint_analyzer 模块，避免启动期重导入。"""
        self.assertTrue(hasattr(task_preparer._get_hint_analyzer(), "parse_sql"))

    def test_log_task_to_file_reads_existing_log(self):
        """running.txt 已存在时先读尾部判断是否已写当天表头。"""
        directory = tempfile.mkdtemp(prefix="xhm_running_")
        module_file = os.path.join(directory, "task_preparer.py")
        with open(module_file, "w", encoding="utf-8"):
            pass
        log_path = os.path.join(directory, "running.txt")
        with open(log_path, "w", encoding="utf-8") as handle:
            handle.write("old line\n")
        with mock.patch.object(task_preparer, "__file__", module_file):
            task_preparer._log_task_to_file(
                "任务 #1", "10:00", "10:01", 1.5, True, 3, "SELECT 1", "/tmp/out", ""
            )
        # 日志编码由配置决定（默认 GBK），按同一口径读回校验
        with open(log_path, "rb") as handle:
            content = handle.read().decode("gbk", errors="replace")
        self.assertIn("执行日志", content)
        self.assertIn("old line", content)

    def test_clickhouse_zero_timeout_means_no_limit(self):
        """ClickHouse timeout=0 时必须提示「永不超时」并继续准备。"""
        with (
            mock.patch.object(task_preparer, "_render_sql_statements", return_value=["SELECT 1"]),
            mock.patch.object(task_preparer, "_render_output_path", return_value="/tmp/out"),
            mock.patch.object(task_preparer, "validate_sql_safety", return_value=True),
            mock.patch.object(task_preparer, "validate_ch_functions", return_value=True),
            mock.patch.object(task_preparer, "_finish_select_prepare", return_value={"ok": True}),
            mock.patch.object(task_preparer, "safe_print"),
        ):
            prepared = task_preparer._prepare_clickhouse(0, {"timeout": 0}, {}, "任务 #1")
        self.assertEqual(prepared, {"ok": True})

    def test_clickhouse_function_validation_rejects(self):
        """ClickHouse 专项函数校验失败时整体拒绝，不执行任何语句。"""
        with (
            mock.patch.object(task_preparer, "_render_sql_statements", return_value=["SELECT 1"]),
            mock.patch.object(task_preparer, "_render_output_path", return_value="/tmp/out"),
            mock.patch.object(task_preparer, "validate_sql_safety", return_value=True),
            mock.patch.object(task_preparer, "validate_ch_functions", return_value=False),
            mock.patch.object(task_preparer, "safe_print"),
        ):
            self.assertIsNone(task_preparer._prepare_clickhouse(0, {}, {}, "任务 #1"))

    def _prepare_select_with(self, safety, functions):
        """执行 _prepare_select，安全校验结果由参数注入。"""
        with (
            mock.patch.object(task_preparer, "_render_sql_statements", return_value=["SELECT 1"]),
            mock.patch.object(task_preparer, "_render_output_path", return_value="/tmp/out"),
            mock.patch.object(task_preparer, "validate_sql_safety", side_effect=safety),
            mock.patch.object(task_preparer, "validate_sql_functions", side_effect=functions),
            mock.patch.object(task_preparer, "_inject_hint", return_value="SELECT 1 /*hint*/"),
            mock.patch.object(task_preparer, "_finish_select_prepare", return_value={"ok": True}),
            mock.patch.object(task_preparer, "safe_print"),
        ):
            return task_preparer._prepare_select(0, {"timeout": 0}, {}, "任务 #1")

    def test_mysql_zero_timeout_means_no_limit(self):
        """MySQL timeout=0 时提示永不超时并继续。"""
        prepared = self._prepare_select_with([True, True], [True, True])
        self.assertTrue(prepared["ok"])
        self.assertEqual(prepared["statements"], ["SELECT 1 /*hint*/"])

    def test_hint_injection_safety_recheck_rejects(self):
        """hint 注入后的二次安全校验失败时必须拒绝。"""
        self.assertIsNone(self._prepare_select_with([True, False], [True]))

    def test_hint_injection_function_recheck_rejects(self):
        """hint 注入后的二次函数校验失败时必须拒绝。"""
        self.assertIsNone(self._prepare_select_with([True, True], [True, False]))

    def test_finish_prepare_rejection_returns_none(self):
        """公共尾处理（路径白名单等）拒绝时整体返回 None，不执行。"""
        with (
            mock.patch.object(task_preparer, "_render_sql_statements", return_value=["SELECT 1"]),
            mock.patch.object(task_preparer, "_render_output_path", return_value="/tmp/out"),
            mock.patch.object(task_preparer, "validate_sql_safety", return_value=True),
            mock.patch.object(task_preparer, "validate_sql_functions", return_value=True),
            mock.patch.object(task_preparer, "_inject_hint", return_value="SELECT 1"),
            mock.patch.object(task_preparer, "_finish_select_prepare", return_value=None),
            mock.patch.object(task_preparer, "safe_print"),
        ):
            self.assertIsNone(task_preparer._prepare_select(0, {"timeout": 0}, {}, "任务 #1"))


class ExecuteSqlBootstrapTest(unittest.TestCase):
    """execute_sql 的仓库根探测与动态导入失败分支。"""

    def test_walk_to_filesystem_root_uses_relative_fallback(self):
        """向上走到文件系统根仍找不到 common/modules 时退回固定层级。"""
        with (
            mock.patch.object(execute_sql, "__file__", os.sep),
            mock.patch.object(execute_sql.os.path, "isdir", return_value=False),
        ):
            self.assertEqual(execute_sql._bootstrap_repo_root(), os.sep)

    def test_task_preparer_import_failure_is_fatal(self):
        """任务准备模块缺失必须立即失败，不能继续跑无校验导出。"""
        try:
            with mock.patch.object(importer, "import_sibling", side_effect=ImportError("missing")):
                with self.assertRaises(ImportError):
                    importlib.reload(execute_sql)
        finally:
            importlib.reload(execute_sql)

    def test_task_scheduler_import_failure_is_fatal(self):
        """调度模块缺失必须立即失败，否则定时任务状态无法记录。"""
        fake_preparer = SimpleNamespace(
            _validate_task=mock.Mock(),
            _render_task_values=mock.Mock(),
            _build_task_label=mock.Mock(),
            _log_task_to_file=mock.Mock(),
            _check_task_enabled=mock.Mock(),
            _inject_hint=mock.Mock(),
            _report_task_result=mock.Mock(),
            _prepare_dump=mock.Mock(),
            _prepare_task=mock.Mock(),
            to_int_setting=mock.Mock(),
        )
        try:
            with mock.patch.object(
                importer,
                "import_sibling",
                side_effect=[fake_preparer, ImportError("missing")],
            ):
                with self.assertRaises(ImportError):
                    importlib.reload(execute_sql)
        finally:
            importlib.reload(execute_sql)


class ExecuteSqlExportDefaultsTest(unittest.TestCase):
    """run_mysql_export 的默认 formatter/并发数与日期提示。"""

    def _run_export(self, target_date=None, **kwargs):
        formatter = SimpleNamespace(
            success=mock.Mock(),
            add_error=mock.Mock(),
            output_result=mock.Mock(return_value=0),
        )
        tasks = [{"name": "t"}]
        time_params = {"today": "2026-01-01", "tomorrow": "2026-01-02"}
        with (
            mock.patch.object(execute_sql, "create_formatter", return_value=formatter),
            mock.patch("common.config.PARALLEL_WORKERS", 4),
            mock.patch.object(execute_sql, "acquire_lock", return_value="lock"),
            mock.patch.object(
                execute_sql,
                "_guard_export_run",
                return_value=(tasks, time_params, mock.Mock()),
            ),
            mock.patch.object(execute_sql, "_run_single_task", return_value=([], [])),
            mock.patch.object(execute_sql, "safe_print") as safe_print,
        ):
            execute_sql.run_mysql_export("/cfg.json", target_date=target_date, **kwargs)
        return formatter, safe_print

    def test_default_formatter_and_worker_count(self):
        """fmt/max_workers 缺省时自动创建并读取配置并发数。"""
        formatter, _ = self._run_export()
        formatter.success.assert_called_once()

    def test_target_date_prints_range(self):
        """指定 --date 时输出实际查询时间范围，便于核对。"""
        _, safe_print = self._run_export(target_date="2026-01-01")
        self.assertTrue(any("查询日期" in str(call) for call in safe_print.call_args_list))


class HintAnalyzerEdgeTest(unittest.TestCase):
    """hint_analyzer 解析与决策的边界分支。"""

    def test_empty_comma_segment_skipped(self):
        """FROM t1, , t2 中的空段不能产生空表名。"""
        tables = []
        hint_analyzer._parse_from_clause("from t1, , t2", tables)
        self.assertEqual([table.name for table in tables], ["t1", "t2"])

    def test_unparsable_segment_skipped(self):
        """多余词导致整段无法解析时跳过，不能猜错表名。"""
        tables = []
        hint_analyzer._parse_from_clause("from t1 t2 t3", tables)
        self.assertEqual(tables, [])

    def test_keyword_alias_is_dropped(self):
        """别名位置出现关键字（order/where 等）时回退表名末段。"""
        tables = []
        hint_analyzer._parse_from_clause("from t1 order", tables)
        self.assertEqual(tables[0].alias, "t1")

    def test_empty_pairs_returns_success(self):
        """没有待查表时批量索引查询直接成功返回空结果。"""
        self.assertEqual(hint_analyzer._query_index_batch({}, []), (True, {}))

    def test_unknown_row_count_returns_zero_estimate(self):
        """行数未知（<=0）时不估算 JOIN 结果集，避免误触发规则。"""
        table = hint_analyzer.TableInfo("t", "t")
        table.rows = -1
        self.assertEqual(hint_analyzer._estimate_join_resultset(table), 0)

    def test_both_tables_filtered_picks_smaller_driver(self):
        """两表都被 WHERE 过滤时选行数少的做驱动表。"""
        first = hint_analyzer.TableInfo("a", "a")
        second = hint_analyzer.TableInfo("b", "b")
        first.rows = 10
        second.rows = 5
        first.in_where = second.in_where = True
        driver, driven = hint_analyzer._determine_driver_driven(first, second)
        self.assertIs(driver, second)
        self.assertIs(driven, first)


class GonghaoWindowTest(unittest.TestCase):
    """gonghao 10 分钟窗口统计的输入容错。"""

    def test_blank_line_skipped(self):
        """日志中的空行不能参与计数或触发索引越界。"""
        fields = ["v"] * 12
        fields[5] = "iface"
        fields[9] = "g1"
        fields[11] = "20261111120300"
        result = gonghao.parse_and_count_by_window("\n" + "|".join(fields), 0)
        self.assertEqual(result, [(1, "iface", "g1", "202611111200")])


class BeifenBoundaryTest(unittest.TestCase):
    """beifen 部署/回滚的错误与退出码分支。"""

    def test_update_dir_listing_failure_raises_xhm_error(self):
        """目录存在但不可读时转成 XhmError，交给统一收尾。"""
        directory = tempfile.mkdtemp(prefix="xhm_beifen_")
        with mock.patch.object(beifen.os, "listdir", side_effect=OSError("denied")):
            with self.assertRaises(XhmError):
                beifen._validate_update_dir(directory)

    def test_output_deploy_result_prints_text_failure(self):
        """非 JSON 模式下失败项除记录错误外还要补一行人类可读提示。"""
        formatter = SimpleNamespace(
            json_mode=False,
            success=mock.Mock(),
            add_error=mock.Mock(),
            output_result=mock.Mock(return_value=0),
        )
        stdout = mock.Mock()
        with mock.patch.object(beifen.sys, "stdout", stdout):
            beifen._output_deploy_result(formatter, (1, 0, 2), datetime.now(), {})
        stdout.write.assert_called_once()
        formatter.add_error.assert_called_once()

    def test_main_deploy_exits_with_formatter_code(self):
        """部署失败时退出码必须取 formatter 的结果，不能恒为 0。"""
        formatter = SimpleNamespace(
            info=mock.Mock(),
            error=mock.Mock(),
            success=mock.Mock(),
            add_error=mock.Mock(),
            output_result=mock.Mock(return_value=3),
        )
        with (
            mock.patch.object(beifen, "create_formatter", return_value=formatter),
            mock.patch.object(
                beifen, "get_raw_inventory", return_value={"group_vars": {"jar": {"x": 1}}}
            ),
            mock.patch.object(beifen, "_validate_update_dir", side_effect=XhmError("bad dir")),
        ):
            with self.assertRaises(SystemExit) as raised:
                beifen._main_deploy("/tmp/update", "all", False, False)
        self.assertEqual(raised.exception.code, 3)

    def test_rollback_target_resolution_failure_is_reported(self):
        """回滚目标解析失败要记录错误并走统一收尾。"""
        formatter = SimpleNamespace(
            info=mock.Mock(),
            error=mock.Mock(),
            success=mock.Mock(),
            add_error=mock.Mock(),
            output_result=mock.Mock(return_value=0),
        )
        with (
            mock.patch.object(beifen, "create_formatter", return_value=formatter),
            mock.patch.object(
                beifen, "get_raw_inventory", return_value={"group_vars": {"jar": {"x": 1}}}
            ),
            mock.patch.object(beifen, "_resolve_target_ips", side_effect=ValueError("bad target")),
        ):
            beifen._main_rollback("bad", False, False, None)
        self.assertTrue(any("目标解析失败" in str(call) for call in formatter.error.call_args_list))

    def test_rollback_lock_failure_is_reported(self):
        """抢不到进程锁时明确报错，避免与部署并发写备份。"""
        formatter = SimpleNamespace(
            info=mock.Mock(),
            error=mock.Mock(),
            success=mock.Mock(),
            add_error=mock.Mock(),
            output_result=mock.Mock(return_value=0),
        )
        with (
            mock.patch.object(beifen, "create_formatter", return_value=formatter),
            mock.patch.object(
                beifen, "get_raw_inventory", return_value={"group_vars": {"jar": {"x": 1}}}
            ),
            mock.patch.object(beifen, "_resolve_target_ips", return_value=["1.2.3.4"]),
            mock.patch.object(beifen, "acquire_lock", return_value=None),
        ):
            beifen._main_rollback("all", False, False, None)
        self.assertTrue(
            any("无法获取进程锁" in str(call) for call in formatter.error.call_args_list)
        )


class CheckNacosHttpTest(unittest.TestCase):
    """check_nacos 的 HTTP 客户端惰性创建与回退。"""

    def tearDown(self):
        check_nacos.close_http_client()

    def test_get_http_client_is_lazy_and_reused(self):
        """首次调用才创建共享 Client，后续复用同一实例。"""
        client = mock.Mock()
        fake_httpx = SimpleNamespace(Client=mock.Mock(return_value=client))
        with (
            mock.patch.object(check_nacos, "_http_client", None),
            mock.patch.object(check_nacos, "_httpx", fake_httpx),
        ):
            self.assertIs(check_nacos._get_http_client(), client)
            self.assertIs(check_nacos._get_http_client(), client)
        fake_httpx.Client.assert_called_once_with(timeout=30.0, follow_redirects=True)

    def test_httpx_error_falls_back_to_curl(self):
        """httpx 证书/网络异常时自动回退 curl，不能直接失败。"""

        class FakeHTTPError(Exception):
            pass

        class FakeInvalidURLError(Exception):
            pass

        client = mock.Mock()
        client.get.side_effect = FakeHTTPError("boom")
        fake_httpx = SimpleNamespace(HTTPError=FakeHTTPError, InvalidURL=FakeInvalidURLError)
        with (
            mock.patch.object(check_nacos, "_httpx", fake_httpx),
            mock.patch.object(check_nacos, "_get_http_client", return_value=client),
            mock.patch.object(check_nacos, "_curl_get_json", return_value=(True, "from-curl")),
            mock.patch.object(check_nacos, "safe_print"),
        ):
            self.assertEqual(
                check_nacos._http_get_json("http://nacos", "token"), (True, "from-curl")
            )

    def test_nacos_password_reads_environment(self):
        """口令每次实时读环境变量，import 后修改 env 也能生效。"""
        with mock.patch.dict(os.environ, {"NACOS_PASS": "secret"}, clear=False):
            self.assertEqual(check_nacos._nacos_pass(), "secret")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(check_nacos._nacos_pass())


class DpzsCollectBoundaryTest(unittest.TestCase):
    """dpzs_collect 的字段规格与行解析边界。"""

    def test_non_numeric_field_index_returns_none(self):
        """列序号非数字时规格非法，返回 None 由调用方告警跳过。"""
        self.assertIsNone(dpzs_collect._parse_field_spec("x:name"))

    def test_blank_line_skipped(self):
        """源文件空行不参与采集。"""
        opts = {
            "separator": ",",
            "prefix": "",
            "key_field": 1,
            "time_field": 1,
            "strict_value": False,
        }
        self.assertEqual(dpzs_collect._build_collect_rows("\n", opts, [(1, "a", "raw")]), ([], []))

    def test_short_row_reports_missing_key_field(self):
        """列数不足时必须报错并指出缺的是哪个字段。"""
        opts = {
            "separator": ",",
            "prefix": "",
            "key_field": 3,
            "time_field": 3,
            "strict_value": False,
        }
        with self.assertRaises(ValidationError) as raised:
            dpzs_collect._build_collect_rows("onlyone\n", opts, [(1, "a", "raw")])
        self.assertIn("key_field", str(raised.exception))

    def test_job_without_rows_does_not_write_file(self):
        """源文件为空时不生成空文件（避免下游误判任务成功）。"""
        directory = tempfile.mkdtemp(prefix="xhm_dpzs_")
        source = os.path.join(directory, "empty.txt")
        with open(source, "w", encoding="utf-8"):
            pass
        job = {"fields": "1:a", "file": source, "key_field": 1, "time_field": 1}
        with mock.patch.object(dpzs_collect, "safe_print"):
            self.assertEqual(
                dpzs_collect._collect_one_job(
                    "t", job, {}, {}, "h", "1.2.3.4", "202601010000", "", {}
                ),
                (0, None),
            )


class DpzsImportFallbackTest(unittest.TestCase):
    """dpzs 共享层缺失/导入回退。"""

    def test_missing_sibling_raises_explicit_import_error(self):
        """dpzs_common.py 漏部署时必须点名缺失文件，而不是模糊的 ModuleNotFound。"""
        try:
            with mock.patch.object(dpzs.os.path, "isfile", return_value=False):
                with self.assertRaises(ImportError) as raised:
                    importlib.reload(dpzs)
            self.assertIn("dpzs 共享层缺失", str(raised.exception))
        finally:
            importlib.reload(dpzs)

    def test_sibling_import_error_falls_back_to_package_path(self):
        """脚本模式导入失败时回退到包内完整路径。"""
        try:
            with mock.patch.object(importer, "import_sibling", side_effect=ImportError("packaged")):
                reloaded = importlib.reload(dpzs)
            self.assertTrue(hasattr(reloaded, "main"))
        finally:
            importlib.reload(dpzs)

    def test_collect_handler_dispatches(self):
        """collect 模式适配器必须调用采集子系统的入口。"""
        with mock.patch.object(dpzs_collect, "process_data_by_collect") as process:
            dpzs._handler_collect(object(), "/cfg/collect.ini")
        process.assert_called_once()


class ManageServiceInteractiveTest(unittest.TestCase):
    """manage_service 交互循环的退出/空输入分支。"""

    def test_none_action_breaks_loop(self):
        """选择退出（None）时结束循环。"""
        with mock.patch.object(manage_service, "_get_user_choice", return_value=None):
            manage_service._run_interactive_mode({})

    def test_empty_action_continues(self):
        """空动作（EOF 等）只重试，不退出整个会话。"""
        with mock.patch.object(manage_service, "_get_user_choice", side_effect=["", None]):
            manage_service._run_interactive_mode({})

    def test_empty_service_continues(self):
        """服务留空时重新提示，不执行空操作。"""
        with (
            mock.patch.object(manage_service, "_get_user_choice", side_effect=["start", None]),
            mock.patch.object(manage_service, "_get_service_input", return_value=""),
        ):
            manage_service._run_interactive_mode({})


class DedupStateBoundaryTest(unittest.TestCase):
    """dedup_state 的抢锁与原子替换重试。"""

    def test_lock_retries_then_succeeds(self):
        """flock 短暂失败时必须重试而不是立刻放弃。"""
        path = os.path.join(tempfile.mkdtemp(prefix="xhm_dedup_"), "state.json")
        fake_fcntl = SimpleNamespace(
            LOCK_EX=1,
            LOCK_NB=2,
            LOCK_UN=4,
            flock=mock.Mock(side_effect=[OSError("busy"), None, None]),
        )
        with (
            mock.patch.object(dedup_state, "fcntl", fake_fcntl),
            mock.patch.object(dedup_state.time, "sleep"),
            mock.patch.object(dedup_state.time, "monotonic", side_effect=[0.0, 0.0]),
        ):
            with dedup_state._StateLock(path):
                pass
        self.assertGreaterEqual(fake_fcntl.flock.call_count, 3)

    def test_replace_permission_error_retries_then_raises(self):
        """Windows 上 os.replace 短暂 PermissionError 重试耗尽后抛错。"""
        with (
            mock.patch.object(dedup_state.os, "replace", side_effect=PermissionError("busy")),
            mock.patch.object(dedup_state.time, "sleep"),
        ):
            with self.assertRaises(PermissionError):
                dedup_state._replace_with_retry("src", "dst", attempts=1)

    def test_replace_zero_attempts_raises_os_error(self):
        """attempts=0 时没有 last 异常可用，必须抛出明确的 OSError。"""
        with self.assertRaises(OSError) as raised:
            dedup_state._replace_with_retry("src", "dst", attempts=0)
        self.assertNotIsInstance(raised.exception, PermissionError)


if __name__ == "__main__":
    unittest.main()
