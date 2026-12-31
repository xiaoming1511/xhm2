#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DML 高风险确认与 DDL 拦截的回归用例。

sql_dml 是唯一会**删改生产数据**的入口，它的两道闸门都在这里锁住：
1. 高风险语句必须交互确认（且非交互环境默认拒绝）；
2. 含 DDL 的语句没有 --allow-ddl 一律不执行。
此前这两个模块的测试覆盖为 0。
"""

import argparse
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from modules.sql.sql_dml import __main__ as cli
from modules.sql.sql_dml import dml_ui


class ConfirmHighRiskTest(unittest.TestCase):
    """confirm_high_risk 的四种结局：JSON 拒绝 / EOF 拒绝 / 非 YES 拒绝 / YES 通过。"""

    @mock.patch.object(dml_ui, "safe_print")
    def test_json_mode_always_rejects(self, _p):
        # JSON 模式通常用于自动化，不能因为「没人看屏幕」就默认放过
        self.assertFalse(dml_ui.confirm_high_risk("a.sql", ["DROP"], "DROP TABLE t", True))

    @mock.patch.object(dml_ui, "safe_print")
    @mock.patch("builtins.input", side_effect=EOFError)
    def test_non_tty_rejects(self, _i, _p):
        self.assertFalse(dml_ui.confirm_high_risk("a.sql", ["DROP"], "DROP TABLE t", False))

    @mock.patch.object(dml_ui, "safe_print")
    @mock.patch.object(dml_ui.time, "sleep")
    def test_non_yes_rejects(self, sleep, _p):
        # 注意：实现里对输入做了 .strip()，所以 "YES " / " YES" 会被接受 ——
        # 这是有意的（容忍复制粘贴多出的空白），不算缺陷。这里只锁「大小写
        # 与缩写的宽松匹配」这种真正危险的情况。
        for answer in ("", "yes", "Yes", "y", "Y", "n", "YES!", "YES NO"):
            with mock.patch("builtins.input", return_value=answer):
                self.assertFalse(
                    dml_ui.confirm_high_risk("a.sql", ["DROP"], "DROP TABLE t", False),
                    "输入 {!r} 不该被视为确认".format(answer),
                )
        sleep.assert_not_called()

    @mock.patch.object(dml_ui, "safe_print")
    @mock.patch.object(dml_ui.time, "sleep")
    def test_trailing_whitespace_tolerated(self, sleep, _p):
        """首尾空白被 strip 掉：这是设计意图，锁住以免被「收紧」成误伤。"""
        for answer in ("YES", "YES ", "  YES  "):
            with mock.patch("builtins.input", return_value=answer):
                self.assertTrue(
                    dml_ui.confirm_high_risk("a.sql", ["DROP"], "DROP TABLE t", False), repr(answer)
                )
        self.assertEqual(sleep.call_count, 3)

    @mock.patch.object(dml_ui, "safe_print")
    @mock.patch.object(dml_ui.time, "sleep")
    def test_exact_yes_passes_after_delay(self, sleep, _p):
        with mock.patch("builtins.input", return_value="YES"):
            self.assertTrue(dml_ui.confirm_high_risk("a.sql", ["DROP"], "DROP TABLE t", False))
        sleep.assert_called_once_with(5)  # 强制延迟，防误操作


class DdlGateTest(unittest.TestCase):
    """没有 --allow-ddl 时，含 DDL 的文件必须直接拒绝且不执行。"""

    def _args(self, allow_ddl=False, dry_run=False):
        return argparse.Namespace(
            allow_ddl=allow_ddl,
            dry_run=dry_run,
            no_transaction=False,
            verbose=False,
            timeout=30,
            json=False,
        )

    def _run(self, content, allow_ddl=False, dry_run=False):
        """返回 (结果, execute 是否被调用)。

        _validate_sql_syntax 会真的调 mysql 客户端做语法检查（需要连库），
        这里 mock 成通过：本用例只关心「闸门是否拦住」，不测语法校验本身。
        """
        args = self._args(allow_ddl, dry_run)
        task = {"login_path": "p", "database": "d", "charset": "utf8mb4"}
        with (
            mock.patch.object(cli, "write_audit_log") as audit,
            mock.patch.object(cli, "print_step"),
            mock.patch.object(cli, "print_result"),
            mock.patch.object(cli, "_validate_sql_syntax", return_value=True),
            mock.patch.object(cli, "confirm_high_risk", return_value=True),
            mock.patch.object(cli, "execute_sql_file") as execute,
        ):
            execute.return_value = (True, 1, 1, "", False)
            result = cli._execute_sql_content(
                content, "a.sql", task, args, "batch", "/tmp/x.log", 1, 1
            )
        return result, execute, audit

    # F3：这些 DDL 在扩展正则之前 contains_ddl=False，会直接绕过 --allow-ddl
    NEW_DDL_STATEMENTS = (
        "CREATE PROCEDURE p() SELECT 1;",
        "CREATE TRIGGER tr BEFORE INSERT ON t FOR EACH ROW SET @x=1;",
        "CREATE FUNCTION f() RETURNS INT RETURN 1;",
        "CREATE EVENT e ON SCHEDULE EVERY 1 DAY DO SELECT 1;",
        "CREATE DEFINER = 'root'@'localhost' PROCEDURE p() SELECT 1;",
        "CREATE OR REPLACE DEFINER=CURRENT_USER() VIEW v AS SELECT 1;",
        "ALTER VIEW v AS SELECT 1;",
        "ALTER DEFINER=`root`@`localhost` SQL SECURITY DEFINER VIEW v AS SELECT 1;",
        "ALTER EVENT e DISABLE;",
        "ALTER PROCEDURE p COMMENT 'x';",
        "ALTER FUNCTION f COMMENT 'x';",
        "CREATE SERVER s FOREIGN DATA WRAPPER mysql OPTIONS ();",
        "CREATE TABLESPACE ts ADD DATAFILE 'x.ibd';",
        "CREATE RESOURCE GROUP rg TYPE = SYSTEM;",
        "CREATE SPATIAL REFERENCE SYSTEM 4120 NAME 'wgs84';",
        "DROP SERVER s;",
        "DROP TABLESPACE ts;",
        "INSTALL PLUGIN p SONAME 'p.so';",
        "UNINSTALL PLUGIN p;",
    )

    def test_ddl_blocked_without_flag(self):
        for content in (
            "DROP TABLE t;",
            "TRUNCATE TABLE t;",
            "ALTER TABLE t ADD COLUMN c INT;",
            "CREATE TABLE x (id INT);",
            *self.NEW_DDL_STATEMENTS,
        ):
            with self.subTest(content=content):
                result, execute, audit = self._run(content)
                execute.assert_not_called()  # 关键：一行都没执行
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["error"], "DDL 未授权: 需要 --allow-ddl")
                audit.assert_called_once()

    def test_ddl_allowed_with_flag(self):
        for content in ("DROP TABLE t;", *self.NEW_DDL_STATEMENTS):
            with self.subTest(content=content):
                _result, execute, _audit = self._run(content, allow_ddl=True)
                execute.assert_called_once()

    def test_dml_not_blocked(self):
        for content in ("UPDATE t SET a=1 WHERE id=1;", "DELETE FROM t WHERE id=1;"):
            _result, execute, _audit = self._run(content)
            execute.assert_called_once()

    def test_dry_run_skips_execution(self):
        result, execute, audit = self._run("DELETE FROM t WHERE id=1;", dry_run=True)
        execute.assert_not_called()
        self.assertEqual(result["status"], "skipped")
        audit.assert_called_once()

    def test_dry_run_does_not_bypass_ddl_gate(self):
        """--dry-run 也不能解锁 DDL：闸门在 dry-run 判定之前，且直接判失败。"""
        for content in self.NEW_DDL_STATEMENTS:
            with self.subTest(content=content):
                result, execute, audit = self._run(content, dry_run=True)
                execute.assert_not_called()
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["error"], "DDL 未授权: 需要 --allow-ddl")
                audit.assert_called_once()
        # 显式 --allow-ddl + --dry-run 才走到 dry-run 跳过路径
        result, execute, _audit = self._run("CREATE PROCEDURE p() SELECT 1;", True, True)
        execute.assert_not_called()
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["error"], "dry-run")

    def test_process_one_file_blocks_new_ddl_without_flag(self):
        """端到端走 __main__ 的 process_one_file 链路：读文件→校验→DDL 闸门。"""
        work = tempfile.mkdtemp(prefix="xhm_ddl_gate_")
        self.addCleanup(shutil.rmtree, work, True)
        task = {"login_path": "p", "database": "d", "charset": "utf8mb4"}
        for idx, content in enumerate(self.NEW_DDL_STATEMENTS):
            path = os.path.join(work, "case{}.sql".format(idx))
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(content)
            with (
                mock.patch.object(cli, "print_file_start"),
                mock.patch.object(cli, "print_step"),
                mock.patch.object(cli, "print_result"),
                mock.patch.object(cli, "write_audit_log"),
                mock.patch.object(cli, "_validate_sql_syntax", return_value=True),
                mock.patch.object(cli, "confirm_high_risk", return_value=True),
                mock.patch.object(cli, "execute_sql_file") as execute,
            ):
                result = cli.process_one_file(
                    1, 1, path, self._args(), task, "batch", os.path.join(work, "x.log")
                )
            with self.subTest(content=content):
                execute.assert_not_called()
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["error"], "DDL 未授权: 需要 --allow-ddl")


class RollbackClaimTest(unittest.TestCase):
    """失败时的 rolled_back 必须是诚实的：不能对隐式提交的脚本说「已回滚」。"""

    def _run(self, sql, use_transaction=True, ok=False):
        from modules.sql.sql_dml import dml_runner as runner

        with (
            mock.patch.object(
                runner, "_prepare_sql_and_cmd", return_value=((None, ["mysql"], sql, "utf-8"), None)
            ),
            mock.patch.object(runner, "_run_mysql_subprocess", return_value=(ok, "", "boom", 0.1)),
            mock.patch.object(runner, "safe_print"),
        ):
            return runner.execute_sql_file({}, sql, "a.sql", 30, use_transaction)

    def test_plain_dml_failure_reports_rolled_back(self):
        _ok, _n, _rows, _err, rolled_back = self._run("DELETE FROM t WHERE id=1;")
        self.assertFalse(_ok)
        self.assertTrue(rolled_back, "纯 DML 在事务模式下失败应能整体回滚")

    def test_lock_tables_failure_does_not_claim_rollback(self):
        # 原实现只认 DDL，LOCK TABLES 会被包进事务，失败后谎报我已回滚
        _ok, _n, _rows, _err, rolled_back = self._run(
            "LOCK TABLES t WRITE; DELETE FROM t WHERE id=1;"
        )
        self.assertFalse(_ok)
        self.assertFalse(rolled_back, "含隐式提交语句时不能承诺回滚")

    def test_autocommit_failure_does_not_claim_rollback(self):
        _ok, _n, _rows, _err, rolled_back = self._run("SET autocommit=1; DELETE FROM t;")
        self.assertFalse(rolled_back)

    def test_new_ddl_failure_does_not_claim_rollback(self):
        # F3：这些 DDL 原先 has_implicit_commit=False，失败时会谎报 rolled_back=True
        statements = (
            "CREATE PROCEDURE p() SELECT 1;",
            "CREATE TRIGGER tr BEFORE INSERT ON t FOR EACH ROW SET @x=1;",
            "CREATE FUNCTION f() RETURNS INT RETURN 1;",
            "CREATE EVENT e ON SCHEDULE EVERY 1 DAY DO SELECT 1;",
            "CREATE DEFINER = 'root'@'localhost' PROCEDURE p() SELECT 1;",
            "ALTER VIEW v AS SELECT 1;",
            "ALTER EVENT e DISABLE;",
            "ALTER PROCEDURE p COMMENT 'x';",
            "ALTER FUNCTION f COMMENT 'x';",
            "CREATE SERVER s FOREIGN DATA WRAPPER mysql OPTIONS ();",
            "CREATE TABLESPACE ts ADD DATAFILE 'x.ibd';",
            "DROP SERVER s;",
            "DROP TABLESPACE ts;",
            "INSTALL PLUGIN p SONAME 'p.so';",
        )
        for sql in statements:
            with self.subTest(sql=sql):
                _ok, _n, _rows, _err, rolled_back = self._run(sql)
                self.assertFalse(rolled_back, "含 DDL 时不能承诺回滚")

    def test_success_never_rolled_back(self):
        _ok, _n, _rows, _err, rolled_back = self._run("DELETE FROM t WHERE id=1;", ok=True)
        self.assertTrue(_ok)
        self.assertFalse(rolled_back)


class ImplicitCommitDetectionTest(unittest.TestCase):
    """哪些语句会让事务提前提交（决定能否承诺回滚）。"""

    CASES = [
        ("DELETE FROM t WHERE id=1;", False),
        ("UPDATE t SET a=1 WHERE id=1;", False),
        ("INSERT INTO t VALUES (1);", False),
        ("LOCK TABLES t WRITE; DELETE FROM t WHERE id=1;", True),
        ("UNLOCK TABLES;", True),
        ("SET autocommit = 1; DELETE FROM t;", True),
        ("SET AUTOCOMMIT=ON;", True),
        ("ANALYZE TABLE t;", True),
        ("OPTIMIZE TABLE t;", True),
        ("REPAIR TABLE t;", True),
        ("FLUSH TABLES;", True),
        ("RESET MASTER;", True),
        ("START TRANSACTION; DELETE FROM t;", True),
        ("BEGIN; DELETE FROM t;", True),
        ("DROP TABLE t;", True),
        ("TRUNCATE TABLE t;", True),
        ("GRANT ALL ON *.* TO u;", True),
        # F3：新增识别的 DDL 同样必须放弃回滚承诺
        ("CREATE PROCEDURE p() SELECT 1;", True),
        ("CREATE TRIGGER tr BEFORE INSERT ON t FOR EACH ROW SET @x=1;", True),
        ("CREATE FUNCTION f() RETURNS INT RETURN 1;", True),
        ("CREATE EVENT e ON SCHEDULE EVERY 1 DAY DO SELECT 1;", True),
        (
            "CREATE DEFINER = CURRENT_USER TRIGGER tr BEFORE INSERT ON t FOR EACH ROW SET @x=1;",
            True,
        ),
        ("ALTER VIEW v AS SELECT 1;", True),
        ("ALTER EVENT e DISABLE;", True),
        ("CREATE SERVER s FOREIGN DATA WRAPPER mysql OPTIONS ();", True),
        ("CREATE TABLESPACE ts ADD DATAFILE 'x.ibd';", True),
        ("ALTER INSTANCE ROTATE INNODB MASTER KEY;", True),
        ("INSTALL PLUGIN p SONAME 'p.so';", True),
        # 手册隐式提交清单里补齐的表维护 / 索引缓存语句
        ("CHECK TABLE t;", True),
        ("CACHE INDEX t IN k;", True),
        ("LOAD INDEX INTO CACHE t;", True),
        # 字符串字面量 / 注释里的关键字不能误判（否则正常 DML 会被无谓降级）
        ("INSERT INTO t VALUES ('LOCK TABLES x');", False),
        ("UPDATE t SET note='BEGIN' WHERE id=1;", False),
        ("-- LOCK TABLES 写在注释里\nDELETE FROM t WHERE id=1;", False),
        ("SELECT 'CREATE PROCEDURE p() SELECT 1;';", False),
        ("SELECT 'ALTER VIEW v AS SELECT 1';", False),
        ("/* CREATE TRIGGER tr BEFORE INSERT ON t FOR EACH ROW SET @x=1 */ SELECT 1;", False),
        # LOAD DATA 仅对 NDB 表隐式提交（手册明确限定），InnoDB 下不纳入
        ("LOAD DATA LOCAL INFILE 'x.csv' INTO TABLE t;", False),
    ]

    def test_matrix(self):
        from modules.sql.sql_dml import dml_safety as safety

        for sql, expected in self.CASES:
            self.assertEqual(
                safety.has_implicit_commit(sql),
                expected,
                "SQL {!r} 应判为 {}".format(sql, expected),
            )

    def test_ddl_is_subset(self):
        """contains_ddl 仍只用于「必须 --allow-ddl」的硬拦截，不应被放宽。"""
        from modules.sql.sql_dml import dml_safety as safety

        # LOCK TABLES 不该被 DDL 闸门拦（它不改表结构）
        self.assertFalse(safety.contains_ddl("LOCK TABLES t WRITE;"))
        self.assertTrue(safety.has_implicit_commit("LOCK TABLES t WRITE;"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
