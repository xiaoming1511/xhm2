#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第五轮评审修复的回归用例（P1-1 / P2-2 / P2-3 / P2-4 / P2-5 / P3-7 / P3-8 / P3-10/11 / P3-12 / P3-16）。

锁定的是「故障发生时才会暴露」的行为边界，全部不依赖真实网络：

- P1-1 告警去重键必须带对象身份：批量故障不能被合并成 1 条短信；
- P2-2 SQL 占位符渲染：合法花括号不能让整批任务抛异常；
- P2-3 监控临时文件原子写：读者永远看到完整 JSON 行；
- P2-4 状态文件合并写：并发进程不得互相回滚 / 写出损坏 JSON；
- P2-5 scp 与 ssh 共用 ControlPath；
- P3-7 推送权限只作用在目标副本，不改源文件；
- P3-8 告警结果通过公开 API 标失败；
- P3-10/11 工号结果文件分块开句柄、远端命令用 POSIX 语法；
- P3-12 敏感键按分词/后缀判定；
- P3-16 output_path 必须是字符串。
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class DedupIdentityTest(unittest.TestCase):
    """P1-1：同一规则下不同应用各自独立告警。"""

    def setUp(self):
        from modules.alert.sendsms import dedup_state
        from modules.alert.sendsms import alert
        self.ds = dedup_state
        self.alert = alert

    def test_identity_includes_app_and_ip(self):
        identity = self.alert._alert_identity(
            {"app_name": "order", "ip": "10.0.0.1", "status": "0"})
        self.assertEqual(identity, "order|10.0.0.1")

    def test_identity_falls_back_to_dash(self):
        self.assertEqual(self.alert._alert_identity({"status": "0"}), "-")

    def test_three_apps_three_alerts(self):
        """10 个应用同时 status=0 时，每个应用都要放行一次。"""
        state = {}
        cycle = 1000.0
        allowed = []
        for app, ip in (("order", "10.0.0.1"), ("pay", "10.0.0.2"),
                        ("gateway", "10.0.0.3")):
            identity = self.alert._alert_identity({"app_name": app, "ip": ip})
            key = "jar_fail:{}:0".format(identity)
            allowed.append(self.ds.edge_decision(state, key, 1.0, cycle)[0])
        self.assertEqual(allowed, [True, True, True])

    def test_same_app_suppressed_in_same_cycle(self):
        state = {}
        key = "jar_fail:order|10.0.0.1:0"
        self.assertTrue(self.ds.edge_decision(state, key, 1.0, 1000.0)[0])
        self.assertFalse(self.ds.edge_decision(state, key, 2.0, 1000.0)[0])
        # 周期推进后再次放行（故障心跳）
        self.assertTrue(self.ds.edge_decision(state, key, 3.0, 2000.0)[0])


class RenderPlaceholderTest(unittest.TestCase):
    """P2-2：花括号不再让渲染抛异常。"""

    def setUp(self):
        from modules.sql.execute_sql import task_preparer
        self.prep = task_preparer
        self.params = {"today": "2026-11-15", "tomorrow": "2026-11-16",
                       "now": "2026-11-15_0900", "month_first_day": "2026-11-01"}

    def _render(self, sql):
        return self.prep._render_sql_statements(
            0, {"sql": sql}, self.params)[0]

    def test_clickhouse_param_braces(self):
        sql = "SELECT * FROM t WHERE x = {p:String}"
        self.assertEqual(self._render(sql), sql)

    def test_literal_closing_brace(self):
        sql = "SELECT replaceAll(s,'}','') FROM t"
        self.assertEqual(self._render(sql), sql)

    def test_positional_style_brace(self):
        sql = "SELECT {0} FROM t"
        self.assertEqual(self._render(sql), sql)

    def test_known_placeholder_substituted(self):
        out = self._render("SELECT * FROM t WHERE d = '{today}'")
        self.assertEqual(out, "SELECT * FROM t WHERE d = '2026-11-15'")

    def test_output_path_placeholder(self):
        path = self.prep._render_output_path(
            0, {"output_path": "temp/out_{today}.csv"}, self.params)
        # 渲染后按仓库根展开，路径分隔符随平台（配置里写的是 '/'）
        self.assertTrue(
            path.replace("\\", "/").endswith("temp/out_2026-11-15.csv"), path)

    def test_sqls_list_each_rendered(self):
        out = self.prep._render_sql_statements(
            0, {"sqls": ["SELECT '{today}'", "SELECT '} '"]}, self.params)
        self.assertEqual(out, ["SELECT '2026-11-15'", "SELECT '} '"])


class StateMergeTest(unittest.TestCase):
    """P2-4：状态文件合并写 + 并发安全。"""

    def setUp(self):
        from modules.alert.sendsms import dedup_state
        self.ds = dedup_state
        self.dir = tempfile.mkdtemp(prefix="xhm_test_state_")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "alert_state.json")

    def test_other_process_keys_survive(self):
        self.ds.save_state(self.path, {"old": {"ts": 1.0, "cycle": 1}})
        mine = self.ds.load_state(self.path)
        other = self.ds.load_state(self.path)
        other["from_other"] = {"ts": 2.0, "cycle": 2}
        self.ds.save_state(self.path, other, touched={"from_other"})
        mine["from_me"] = {"ts": 3.0, "cycle": 3}
        self.ds.save_state(self.path, mine, touched={"from_me"})

        final = self.ds.load_state(self.path)
        self.assertIn("from_other", final)
        self.assertIn("from_me", final)

    def test_pruned_keys_not_resurrected(self):
        self.ds.save_state(self.path, {"stale": {"ts": 1.0, "cycle": 1}})
        state = self.ds.load_state(self.path)
        before = set(state)
        self.ds.prune_state(state, now_ts=10 ** 9, max_age_sec=0)
        self.ds.save_state(self.path, state, touched=set(),
                           dropped=before - set(state))
        self.assertFalse(set(self.ds.load_state(self.path)) & before)

    def test_concurrent_writes_stay_valid_json(self):
        self.ds.save_state(self.path, {})

        def worker(index):
            state = self.ds.load_state(self.path)
            state["w{}".format(index)] = {"ts": float(index), "cycle": index}
            self.ds.save_state(self.path, state, touched={"w{}".format(index)})

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        with open(self.path, "r", encoding="utf-8") as handle:
            data = json.load(handle)          # 损坏会直接抛异常
        self.assertEqual(len(data), 16)
        leftovers = [n for n in os.listdir(self.dir) if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])


class MonitorTempWriteTest(unittest.TestCase):
    """P2-3：监控结果临时文件走原子写。"""

    def test_temp_file_written_and_no_residue(self):
        from modules.monitor.process_monitor import monitor
        out_dir = tempfile.mkdtemp(prefix="xhm_test_monitor_")
        self.addCleanup(shutil.rmtree, out_dir, True)

        monitor._cluster_temp_lines.clear()
        self.addCleanup(monitor._cluster_temp_lines.clear)
        monitor._cluster_temp_lines["jar:jar_a"] = ['{"status":"0"}', '{"status":"1"}']

        monitor._write_temp_results({
            "output_dir": out_dir, "encoding": "utf-8",
            "output_subdirs": {"jar": "jar"},
        })
        target = os.path.join(out_dir, "jar", "jar_a", "jar_temp.txt")
        with open(target, "r", encoding="utf-8") as handle:
            self.assertEqual(len(handle.read().splitlines()), 2)
        residue = [name for _root, _dirs, files in os.walk(out_dir)
                   for name in files if name.startswith(".tmp_atomic_")]
        self.assertEqual(residue, [])


class ScpControlMasterTest(unittest.TestCase):
    """P2-5：scp 与 ssh 共用 ControlPath。"""

    def test_build_ssh_command_has_control_path(self):
        from common.ssh_utils import build_ssh_command
        cmd = build_ssh_command("10.0.0.1", "echo hi")
        self.assertTrue(any("ControlPath" in item for item in cmd))

    def test_scp_command_has_control_path(self):
        from common import ssh_utils
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            return True, "", ""

        original = ssh_utils.run_command
        ssh_utils.run_command = fake_run
        try:
            ssh_utils.run_scp_command("a.txt", "/tmp/a.txt", host="10.0.0.1")
        finally:
            ssh_utils.run_command = original
        self.assertTrue(any("ControlPath" in item for item in captured["cmd"]))

    def test_scp_without_host_skips_control_path(self):
        from common import ssh_utils
        captured = {}
        original = ssh_utils.run_command
        ssh_utils.run_command = lambda cmd, **k: (captured.__setitem__("cmd", cmd)
                                                  or (True, "", ""))
        try:
            ssh_utils.run_scp_command("a.txt", "/tmp/a.txt")
        finally:
            ssh_utils.run_command = original
        self.assertFalse(any("ControlPath" in item for item in captured["cmd"]))


class PushModeTest(unittest.TestCase):
    """P3-7：推送权限只作用在目标副本。"""

    def test_local_copy_keeps_source_mode(self):
        from common.push import LocalCopyChannel
        work = tempfile.mkdtemp(prefix="xhm_test_push_")
        self.addCleanup(shutil.rmtree, work, True)
        src = os.path.join(work, "report.txt")
        with open(src, "w", encoding="utf-8") as handle:
            handle.write("x")
        if os.name == "nt":
            self.skipTest("Windows 下 os.chmod 语义不同")
        os.chmod(src, 0o640)
        dest_dir = os.path.join(work, "out")

        result = LocalCopyChannel(dest_dir, file_mode=0o755).push(src)
        self.assertTrue(result.success, result.message)
        self.assertEqual(os.stat(src).st_mode & 0o777, 0o640)
        self.assertEqual(os.stat(os.path.join(dest_dir, "report.txt")).st_mode & 0o777,
                         0o755)


class SensitiveKeyTest(unittest.TestCase):
    """P3-12：敏感键按分词/后缀判定。"""

    def test_positives(self):
        from common.framework_config import is_sensitive_key
        for key in ("password", "default_password", "mysqlpassword",
                    "refresh_token", "api_key", "apikey", "private_key",
                    "db_pwd", "credential"):
            self.assertTrue(is_sensitive_key(key), key)

    def test_negatives(self):
        from common.framework_config import is_sensitive_key
        for key in ("tokenizer", "bypass", "ssh_user", "login_path",
                    "output_dir", "table"):
            self.assertFalse(is_sensitive_key(key), key)


class TaskValidateTest(unittest.TestCase):
    """P3-16：output_path 必须是字符串。"""

    def setUp(self):
        from modules.sql.execute_sql import task_preparer
        self.prep = task_preparer

    def test_non_string_output_path_rejected(self):
        self.assertFalse(self.prep._validate_task(0, {"output_path": ["x"],
                                                      "sql": "SELECT 1"}))

    def test_empty_output_path_rejected(self):
        self.assertFalse(self.prep._validate_task(0, {"output_path": "  ",
                                                      "sql": "SELECT 1"}))

    def test_valid_task_accepted(self):
        self.assertTrue(self.prep._validate_task(0, {"output_path": "/tmp/a.txt",
                                                     "sql": "SELECT 1"}))


class GonghaoRemoteCmdTest(unittest.TestCase):
    """P3-10/11：句柄分块 + 远端命令用 POSIX 语法。"""

    def test_chunking_bounds_open_files(self):
        from modules.monitor.gonghao import gonghao
        work = tempfile.mkdtemp(prefix="xhm_test_gonghao_")
        self.addCleanup(shutil.rmtree, work, True)
        targets = ["g%03d" % i for i in range(600)]
        lines = []
        for index, target in enumerate(targets):
            fields = ["f"] * 12
            fields[9] = target          # 第 10 列（下标 9）是工号
            fields[11] = str(index)
            lines.append("|".join(fields))
        # 该函数接收「日志内容」而不是路径（见 _iter_lines 签名）
        all_log = "\n".join(lines) + "\n"

        counts = gonghao.save_anomaly_logs_multi(
            all_log, targets, os.path.join(work, "out"), "p1")
        self.assertEqual(len(counts), 600)
        self.assertTrue(all(value == 1 for value in counts.values()),
                        {k: v for k, v in counts.items() if v != 1})
        written = os.path.join(work, "out", "logs", "p1", "g000", "item.txt")
        self.assertTrue(os.path.isfile(written))

    def test_remote_cmd_is_posix(self):
        from modules.monitor.gonghao import gonghao
        captured = {}
        original = gonghao.run_remote_command
        gonghao.run_remote_command = lambda host, cmd, **k: (
            captured.__setitem__("cmd", cmd) or (True, ""))
        try:
            gonghao._read_file_batch("h", ["/a/b.log", "/a/c.log.gz"])
        finally:
            gonghao.run_remote_command = original
        self.assertIn("case \"$f\" in", captured["cmd"])
        self.assertNotIn("[[", captured["cmd"])


class CheckFilesFormatterTest(unittest.TestCase):
    """P3-8：告警结果标失败走公开 API。"""

    def test_add_error_used(self):
        import inspect
        from modules.monitor.file_check_monitor import check_files
        source = inspect.getsource(check_files._finalize_results)
        self.assertIn("fmt.add_error", source)
        self.assertNotIn("fmt._data", source)


if __name__ == "__main__":
    unittest.main()
