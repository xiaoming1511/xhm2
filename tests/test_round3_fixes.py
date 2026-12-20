#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第三轮修复的回归用例（评审 P0-① / P1-②③ / P2-④⑤⑥ / P3-⑦⑧⑨⑫⑬）。

这些用例锁定的是「安全与数据可恢复性边界」，不依赖真实网络/ansible：

- MD5 探测三态：SSH 失败不能被当成「文件不存在」；
- 清理参数校验：shell 元字符与 log 目标必须被拒；
- 单次 SSH 批量探测：解析进程/端口分段输出；
- 元数据缓存：两条查询全失败时不写缓存；
- 原子写：覆盖写不产生半截文件；
- 配置数值：非法值回退默认并给出字段名。
"""

import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class RemoteMd5StatusTest(unittest.TestCase):
    """P1-②：三态探测。"""

    def setUp(self):
        import common.checksum as checksum

        self.checksum = checksum
        self._orig = checksum.run_remote_command

    def tearDown(self):
        self.checksum.run_remote_command = self._orig

    def _status(self, result):
        self.checksum.run_remote_command = lambda *a, **k: result
        return self.checksum.compute_remote_md5_status("h", "/x", "u")

    def test_ok(self):
        status, md5 = self._status((True, "a" * 32 + "  /x.jar"))
        self.assertEqual(status, self.checksum.MD5_OK)
        self.assertEqual(md5, "a" * 32)

    def test_missing(self):
        status, md5 = self._status((True, "@@XHM_NOFILE@@"))
        self.assertEqual(status, self.checksum.MD5_MISSING)
        self.assertIsNone(md5)

    def test_ssh_failure_is_error_not_missing(self):
        self.assertEqual(self._status((False, ""))[0], self.checksum.MD5_ERROR)
        self.assertEqual(self._status((True, ""))[0], self.checksum.MD5_ERROR)
        self.assertEqual(
            self._status((True, "md5sum: Permission denied"))[0], self.checksum.MD5_ERROR
        )


class CleanArgsTest(unittest.TestCase):
    """P1-③ / P2-④：清理参数与确认策略。"""

    def setUp(self):
        from common.ansible_ops import validate_clean_args

        self.validate = validate_clean_args

    def test_injection_rejected(self):
        for payload in (
            "/tmp/x; touch /tmp/pwned",
            "/tmp/$(id)",
            "/tmp/a|b",
            "/tmp/`id`",
            "/tmp/x\ny",
        ):
            self.assertIsNotNone(self.validate(payload), payload)

    def test_normal_glob_allowed(self):
        self.assertIsNone(self.validate("/data/app/*.tmp"))
        self.assertIsNone(self.validate("/data/app", pattern="*.tmp"))

    def test_log_target_rejected(self):
        self.assertIsNotNone(self.validate("/data/logs"))
        self.assertIsNotNone(self.validate("/data/app", pattern="*.log"))

    def test_confirm_flag(self):
        import xhm.remote_cmd as remote_cmd

        # 目标改用清单中可解析的组名：解析不出的 target 现在 fail-closed 拒绝
        # （见 test_remote_guard_bypass.UnknownTokenFailClosedTest）。
        extra = {"target": "jar_a", "clean_path": "/tmp/*.tmp"}
        # 非交互环境不再自动确认，必须显式 --yes（见 test_security_fixes）
        self.assertIsNone(
            remote_cmd._apply_clean_guard(extra, ["clean", "jar_a", "/tmp/*.tmp", "--yes"])
        )
        self.assertEqual(extra["confirm"], "true")


class BatchProbeTest(unittest.TestCase):
    """P2-⑥：一次 SSH 解析多服务进程与监听端口。"""

    OUTPUT = (
        "@@XHM_PROC@@\n"
        "E\tnode-exporter\t111,222,\n"
        "F\torder-service\t333,\n"
        "F\tgateway\t\n"
        "@@XHM_PORT@@\n"
        "LISTEN 0 128 0.0.0.0:7010 0.0.0.0:*\n"
        "LISTEN 0 128 [::]:7011 [::]:*\n"
    )

    def setUp(self):
        import common.inventory_monitoring as monitoring
        import common.utils as utils

        self.utils = utils
        self.monitoring = monitoring
        self._orig = utils.run_remote_command

    def tearDown(self):
        self.utils.run_remote_command = self._orig

    def test_parse(self):
        calls = []

        def fake(host, cmd, user=None, **kwargs):
            calls.append(cmd)
            return True, self.OUTPUT

        self.utils.run_remote_command = fake
        result = self.monitoring.batch_probe_host(
            "10.0.0.9",
            exact_names=["node-exporter"],
            fuzzy_names=["order-service", "gateway"],
            ports=[7010, 7011],
        )
        self.assertEqual(len(calls), 1, "同一主机只应有一次 SSH")
        self.assertEqual(
            result["processes"],
            {"node-exporter": ["111", "222"], "order-service": ["333"], "gateway": []},
        )
        self.assertEqual(result["listening"], {7010, 7011})

    def test_ssh_failure(self):
        self.utils.run_remote_command = lambda *a, **k: (False, "")
        result = self.monitoring.batch_probe_host("h", fuzzy_names=["a"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["processes"], {})

    def test_probe_names_dedupe_and_later_wins(self):
        """同名进程只保留在最后指定的策略桶里（matches 优先于 fuzzy）。"""
        probes = self.monitoring._collect_probe_names(["a", "b"], ["b", "c"], {"c": "exact"})
        self.assertEqual(probes, {"exact": ["a", "c"], "cmdline": ["b"]})


class HintCacheTest(unittest.TestCase):
    """P3-⑦：查询全失败不写缓存。"""

    def setUp(self):
        import modules.sql.execute_sql.hint_analyzer as analyzer

        self.analyzer = analyzer
        self._orig = analyzer.run_mysql_query
        analyzer.clear_metadata_cache()

    def tearDown(self):
        self.analyzer.run_mysql_query = self._orig
        self.analyzer.clear_metadata_cache()

    def test_failure_not_cached(self):
        state = {"fail": True}

        def fake(task, sql, timeout=60):
            if state["fail"]:
                return False, "", "timeout"
            if "information_schema.TABLES" in sql:
                return True, "hsh\tt\t1200", ""
            if "STATISTICS" in sql:
                return True, "hsh\tt\tid\tPRIMARY", ""
            return True, "CREATE TABLE t (...)", ""

        self.analyzer.run_mysql_query = fake
        table = self.analyzer.TableInfo("t", "t")
        table.join_column = "id"
        self.analyzer.query_table_metadata({"database": "hsh"}, [table])
        self.assertEqual(self.analyzer._METADATA_CACHE, {})

        state["fail"] = False
        retry = self.analyzer.TableInfo("t", "t")
        retry.join_column = "id"
        self.analyzer.query_table_metadata({"database": "hsh"}, [retry])
        self.assertEqual(retry.rows, 1200)
        self.assertTrue(retry.has_join_index)


class AtomicWriteTest(unittest.TestCase):
    """P3-⑨：原子写。"""

    def test_replace_keeps_content_whole(self):
        from common.utils import atomic_write_lines

        workdir = tempfile.mkdtemp(prefix="xhm_test_atomic_")
        self.addCleanup(shutil.rmtree, workdir, ignore_errors=True)
        target = os.path.join(workdir, "out.txt")
        atomic_write_lines(target, ["a\n", "b\n"])
        with open(target, encoding="gbk") as handle:
            self.assertEqual(handle.read(), "a\nb\n")

        atomic_write_lines(target, ["c\n"])
        with open(target, encoding="gbk") as handle:
            self.assertEqual(handle.read(), "c\n")
        leftovers = [n for n in os.listdir(workdir) if n.startswith(".tmp_atomic_")]
        self.assertEqual(leftovers, [])

        nested = os.path.join(workdir, "x", "y.txt")
        atomic_write_lines(nested, ["z\n"])
        self.assertTrue(os.path.isfile(nested))


class IntSettingTest(unittest.TestCase):
    """P3-⑫：配置数值容错。"""

    def test_values(self):
        from modules.sql.execute_sql.task_preparer import to_int_setting

        self.assertEqual(to_int_setting(10, 5, "timeout", "t"), 10)
        self.assertEqual(to_int_setting("30", 5, "timeout", "t"), 30)
        self.assertEqual(to_int_setting("", 5, "timeout", "t"), 5)
        self.assertEqual(to_int_setting(None, 5, "timeout", "t"), 5)
        for bad in ("abc", [], {}):
            self.assertEqual(to_int_setting(bad, 5, "timeout", "t"), 5)


class ExitCodeTest(unittest.TestCase):
    """P3-⑬：退出码常量。"""

    def test_constants(self):
        from common.exit_codes import (
            EXIT_CONFIG,
            EXIT_INTERRUPTED,
            EXIT_OK,
            EXIT_RUNTIME,
        )

        self.assertEqual((EXIT_OK, EXIT_RUNTIME, EXIT_CONFIG, EXIT_INTERRUPTED), (0, 1, 2, 130))


class RedisCmdTest(unittest.TestCase):
    """rediscli 是交互式入口：命令必须喂给 stdin，且不带连接参数。"""

    def test_feed_via_stdin_without_credentials(self):
        from modules.tools.del_redis import _build_feed_line

        line = _build_feed_line("rediscli", [], ["DEL", "HSH:SYSTEMPARAM:K"])
        self.assertIn("printf '%s\\n'", line)
        self.assertIn("DEL HSH:SYSTEMPARAM:K", line)
        self.assertIn("bash -lc", line)
        # 不再拼连接参数与口令
        self.assertNotIn(" -a ", line)
        self.assertNotIn(" -h ", line)
        self.assertNotIn(" -p ", line)
        self.assertNotIn("REDISCLI_AUTH", line)

    def test_with_auth_uses_env(self):
        from modules.tools.del_redis import _build_feed_line, _masked_cmd

        line = _build_feed_line("rediscli", [], ["GET", "k"], "s3cret")
        self.assertIn("REDISCLI_AUTH=", line)
        self.assertNotIn(" -a ", line)
        self.assertNotIn("s3cret", _masked_cmd(line, "s3cret"))
        self.assertIn("****", _masked_cmd(line, "s3cret"))


class RemoteExecCompatTest(unittest.TestCase):
    """生产混装：旧版 ssh_utils 无 stdin_data 形参时不能直接崩。"""

    def test_old_signature_degrades_to_heredoc(self):
        from modules.tools import del_redis

        seen = {}

        def _old_remote(host, command, user=None, timeout=60):
            seen.update(host=host, command=command, user=user)
            return True, "PONG"

        with mock.patch.object(del_redis, "run_remote_command", _old_remote):
            ok, out = del_redis._remote_exec(
                "10.0.0.2",
                "sh -s",
                user="wasadmin",
                timeout=30,
                stdin_data="REDISCLI_AUTH='p' cli PING\n",
            )
        self.assertTrue(ok)
        self.assertEqual(out, "PONG")
        self.assertTrue(seen["command"].startswith("sh -s <<'__XHM_EOF__'"))
        self.assertIn("REDISCLI_AUTH='p' cli PING", seen["command"])
        self.assertTrue(seen["command"].rstrip().endswith("__XHM_EOF__"))

    def test_new_signature_passes_stdin(self):
        from modules.tools import del_redis

        seen = {}

        def _new_remote(host, command, user=None, timeout=60, stdin_data=None):
            seen.update(command=command, stdin_data=stdin_data)
            return True, "PONG"

        with mock.patch.object(del_redis, "run_remote_command", _new_remote):
            del_redis._remote_exec("10.0.0.2", "sh -s", stdin_data="X\n")
        self.assertEqual(seen["command"], "sh -s")
        self.assertEqual(seen["stdin_data"], "X\n")


class LocalMd5Test(unittest.TestCase):
    """P1-②：本地 MD5 仍按分块计算。"""

    def test_local(self):
        from common.checksum import compute_md5

        workdir = tempfile.mkdtemp(prefix="xhm_test_md5_")
        self.addCleanup(shutil.rmtree, workdir, ignore_errors=True)
        path = os.path.join(workdir, "a.bin")
        with open(path, "wb") as handle:
            handle.write(b"hello")
        self.assertEqual(compute_md5(path), hashlib.md5(b"hello").hexdigest())
        self.assertIsNone(compute_md5(path + ".missing"))


if __name__ == "__main__":
    unittest.main()
