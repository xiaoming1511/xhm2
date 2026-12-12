# -*- coding: utf-8 -*-
"""dml_safety 关键路径：文件完整性、风险判定矩阵、可执行注释与 EXPLAIN 校验。

所有外部边界（EXPLAIN 执行器、模块导入）都在用例内 mock；用例只断言
返回值与中文错误文案这些用户可见行为，不连数据库、不依赖终端。
"""

import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.sql.sql_dml import dml_safety


class ValidateFileIntegrityTest(unittest.TestCase):
    """完整性校验的四种拒绝原因与通过路径。"""

    def test_bom_rejected(self):
        ok, reason = dml_safety.validate_file_integrity("﻿SELECT 1;", "a.sql")
        self.assertFalse(ok)
        self.assertEqual(reason, "文件包含 UTF-8 BOM")

    def test_only_comments_and_whitespace_rejected(self):
        content = "-- 行注释\n# 井号注释\n/* 块注释 */\n   \n"
        ok, reason = dml_safety.validate_file_integrity(content, "a.sql")
        self.assertFalse(ok)
        self.assertEqual(reason, "文件内容为空（仅含注释或空白）")

    def test_missing_terminator_rejected(self):
        ok, reason = dml_safety.validate_file_integrity("SELECT 1", "a.sql")
        self.assertFalse(ok)
        self.assertEqual(reason, "未找到语句终止符 ';'")

    def test_valid_statement_passes(self):
        ok, reason = dml_safety.validate_file_integrity("SELECT 1;", "a.sql")
        self.assertTrue(ok)
        self.assertEqual(reason, "OK")

    def test_comments_around_statement_passes(self):
        content = "-- 前导注释\n/* 中间 */\nSELECT 1;\n# 尾部"
        ok, reason = dml_safety.validate_file_integrity(content, "a.sql")
        self.assertTrue(ok, reason)

    def test_double_dash_without_space_is_not_comment(self):
        """MySQL 里 ``a--1`` 是减法；不能用它把后面的分号吃掉。"""
        ok, reason = dml_safety.validate_file_integrity("SELECT 1--1;", "a.sql")
        self.assertTrue(ok, reason)


class RiskMatrixTest(unittest.TestCase):
    """被拒语句 / 绕过写法 / 大小写与注释变体的判定矩阵。"""

    CASES = [
        # 大小写与前后空白
        ("  drop table t;", "HIGH"),
        ("DeLeTe FrOm t;", "HIGH"),
        ("\n\tUPDATE t SET a=1;", "HIGH"),
        # 注释包裹
        ("-- 说明\nDROP TABLE t;", "HIGH"),
        ("/* 前缀 */ TRUNCATE TABLE t;", "HIGH"),
        ("# 井号\nalter table t add c int;", "HIGH"),
        # 多语句：危险语句不在第一条
        ("INSERT INTO t VALUES (1); DELETE FROM t;", "HIGH"),
        ("SELECT 1; UPDATE t SET a=1;", "HIGH"),
        # 权限 / 账号语句（提权面）
        ("GRANT ALL ON *.* TO u;", "HIGH"),
        ("revoke all on *.* from u;", "HIGH"),
        ("CREATE USER u IDENTIFIED BY 'x';", "HIGH"),
        ("ALTER USER u IDENTIFIED BY 'x';", "HIGH"),
        ("SET PASSWORD FOR u = 'x';", "HIGH"),
        ("DROP USER u;", "HIGH"),
        # CALL 内部不可见 -> 中风险
        ("CALL cleanup();", "MEDIUM"),
        # DDL（非高风险类）
        ("CREATE TEMPORARY TABLE t (id int);", "MEDIUM"),
        ("CREATE OR REPLACE VIEW v AS SELECT 1;", "MEDIUM"),
        ("CREATE UNIQUE INDEX i ON t(c);", "MEDIUM"),
        ("CREATE DATABASE db2;", "MEDIUM"),
        ("DROP INDEX i ON t;", "HIGH"),
        ("RENAME TABLE a TO b;", "MEDIUM"),
        # 安全 DML
        ("DELETE FROM t WHERE id = 1;", "LOW"),
        ("UPDATE t SET a=1 WHERE(id=1 OR id=2);", "LOW"),
        # 字符串字面量里的危险关键字不参与匹配
        ("INSERT INTO t VALUES ('DROP TABLE x');", "LOW"),
        ('INSERT INTO t VALUES ("TRUNCATE t");', "LOW"),
    ]

    def test_matrix(self):
        for sql, expected in self.CASES:
            with self.subTest(sql=sql):
                risk, hits = dml_safety.classify_risk(sql)
                self.assertEqual(risk, expected)
                if expected == "HIGH":
                    self.assertTrue(hits, "高风险必须给出命中描述")
                if expected == "LOW":
                    self.assertEqual(hits, [])

    def test_high_hit_text_is_user_visible(self):
        _risk, hits = dml_safety.classify_risk("DELETE FROM t;")
        self.assertIn("DELETE 无 WHERE", hits)

        _risk, hits = dml_safety.classify_risk("GRANT ALL ON *.* TO u;")
        self.assertIn("权限/账号语句: GRANT", hits)

        _risk, hits = dml_safety.classify_risk("CALL p();")
        self.assertIn("CALL 存储过程（内部语句不可见）", hits)

    def test_no_where_boundaries(self):
        # WHERE_id 是标识符，不算已限定
        self.assertEqual(dml_safety.classify_risk("DELETE FROM t WHERE_id=1;")[0], "HIGH")
        # 子查询里的 WHERE 不算最外层限定
        self.assertEqual(
            dml_safety.classify_risk("DELETE FROM t WHERE id IN (SELECT id FROM x WHERE a=1);")[0],
            "LOW",
        )
        self.assertEqual(
            dml_safety.classify_risk("UPDATE t SET a=(SELECT 1 FROM x WHERE id=1);")[0], "HIGH"
        )

    def test_where_inside_string_does_not_mask(self):
        self.assertEqual(dml_safety.classify_risk("UPDATE t SET a = 'where';")[0], "HIGH")

    def test_executable_comment_still_scanned(self):
        """``/*!50000 DROP TABLE t */`` 是 MySQL 真正执行的语句，不能隐形。"""
        sql = "/*!50000 DROP TABLE t */;"
        self.assertEqual(dml_safety.classify_risk(sql)[0], "HIGH")
        self.assertTrue(dml_safety.contains_ddl(sql))

        sql = "/*!40101 SET autocommit=1 */; DELETE FROM t;"
        self.assertTrue(dml_safety.has_implicit_commit(sql))


class ContainsDdlTest(unittest.TestCase):
    """白名单 / 黑名单两侧的 DDL 识别。"""

    DDL_CASES = [
        "CREATE TABLE t (id int);",
        "CREATE TEMPORARY TABLE t (id int);",
        "CREATE OR REPLACE VIEW v AS SELECT 1;",
        "DROP TEMPORARY TABLE t;",
        "DROP TRIGGER trg;",
        "TRUNCATE t;",
        "TRUNCATE TABLE t;",
        "ALTER DATABASE d CHARACTER SET utf8mb4;",
        "RENAME TABLE a TO b;",
        "GRANT SELECT ON *.* TO u;",
        "SET PASSWORD FOR u = 'x';",
    ]

    NON_DDL_CASES = [
        "SELECT * FROM t WHERE id=1;",
        "INSERT INTO t VALUES (1);",
        "UPDATE t SET a=1 WHERE id=1;",
        "DELETE FROM t WHERE id=1;",
        "LOCK TABLES t WRITE;",
        "ANALYZE TABLE t;",
        "INSERT INTO t VALUES ('DROP TABLE x');",
        "-- DROP TABLE t\nSELECT 1;",
    ]

    def test_ddl_detected(self):
        for sql in self.DDL_CASES:
            with self.subTest(sql=sql):
                self.assertTrue(dml_safety.contains_ddl(sql))

    def test_non_ddl_not_detected(self):
        for sql in self.NON_DDL_CASES:
            with self.subTest(sql=sql):
                self.assertFalse(dml_safety.contains_ddl(sql))


class ImplicitCommitTextTest(unittest.TestCase):
    def test_implicit_commit_cases(self):
        for sql in (
            "LOCK TABLES t WRITE; DELETE FROM t WHERE id=1;",
            "UNLOCK TABLES;",
            "SET AUTOCOMMIT=ON;",
            "FLUSH TABLES;",
            "RESET MASTER;",
            "BEGIN; DELETE FROM t;",
            "OPTIMIZE TABLE t;",
            "REPAIR TABLE t;",
        ):
            with self.subTest(sql=sql):
                self.assertTrue(dml_safety.has_implicit_commit(sql))

    def test_plain_dml_is_rollbackable(self):
        for sql in (
            "DELETE FROM t WHERE id=1;",
            "INSERT INTO t VALUES ('LOCK TABLES x');",
            "-- LOCK TABLES\nDELETE FROM t WHERE id=1;",
        ):
            with self.subTest(sql=sql):
                self.assertFalse(dml_safety.has_implicit_commit(sql))


class SplitStatementsTest(unittest.TestCase):
    def test_semicolon_inside_string_not_split(self):
        stmts = dml_safety.split_statements("UPDATE t SET a='x;y' WHERE id=1;")
        self.assertEqual(len(stmts), 1)
        self.assertIn("WHERE", stmts[0])

    def test_empty_and_comment_only_yield_empty_list(self):
        self.assertEqual(dml_safety.split_statements(" ; ; \n"), [])
        self.assertEqual(dml_safety.split_statements("-- only\n/* comment */"), [])


class InfraErrorTest(unittest.TestCase):
    """EXPLAIN 失败原因分类：基础设施异常不算 SQL 语法错误。"""

    INFRA = [
        "ERROR 2003 (HY000): Can't connect to MySQL server",
        "connection refused",
        "Lost connection to MySQL server",
        "Access denied for user 'u'@'h'",
        "Unknown MySQL server host 'db'",
        "connect timed out",
        "mysql: command not found",
        "No such file or directory",
        "ERROR 1045 (28000)",
        "ERROR 1049 (42000)",
    ]

    def test_infra_markers(self):
        for message in self.INFRA:
            with self.subTest(message=message):
                self.assertTrue(dml_safety._is_infra_error(message))

    def test_syntax_error_is_not_infra(self):
        self.assertFalse(
            dml_safety._is_infra_error("You have an error in your SQL syntax near 'SELEC'")
        )
        self.assertFalse(dml_safety._is_infra_error(""))
        self.assertFalse(dml_safety._is_infra_error(None))


class _FakeExecutor:
    """最小 EXPLAIN 执行器替身，记录收到的 SQL。"""

    def __init__(self, result=(True, "", "")):
        self.result = result
        self.calls = []
        self.raise_exc = None

    def run_mysql_query(self, task, sql, timeout=60):
        self.calls.append((task, sql, timeout))
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.result


class _FakeRunnerModule:
    def __init__(self, executor):
        self._executor = executor

    def _import_executor(self):
        return self._executor, None


class ValidateSyntaxTest(unittest.TestCase):
    """EXPLAIN 校验的跳过、放行、阻断与异常路径。"""

    def _patch_runner(self, executor):
        module = _FakeRunnerModule(executor)
        return mock.patch.object(dml_safety, "import_sibling", return_value=module)

    def test_no_statement(self):
        ok, msg = dml_safety.validate_syntax({}, " -- 注释\n")
        self.assertFalse(ok)
        self.assertEqual(msg, "无可执行语句")

    def test_ddl_skips_explain(self):
        with mock.patch.object(dml_safety, "import_sibling") as importer:
            ok, msg = dml_safety.validate_syntax({}, "CREATE TABLE t (id int);")
        self.assertTrue(ok)
        self.assertIn("DDL", msg)
        importer.assert_not_called()

    def test_non_dml_skips_explain(self):
        with mock.patch.object(dml_safety, "import_sibling") as importer:
            ok, msg = dml_safety.validate_syntax({}, "SHOW TABLES;")
        self.assertTrue(ok)
        self.assertIn("非 DML", msg)
        importer.assert_not_called()

    def test_cte_and_parenthesized_dml_are_explained(self):
        executor = _FakeExecutor()
        for sql in ("WITH cte AS (SELECT 1) DELETE FROM t;", "(SELECT 1);"):
            executor.calls.clear()
            with self._patch_runner(executor), mock.patch.object(dml_safety, "safe_print"):
                ok, msg = dml_safety.validate_syntax({}, sql, timeout=7)
            self.assertTrue(ok, msg)
            self.assertEqual(msg, "OK")
            self.assertEqual(len(executor.calls), 1)
            self.assertTrue(executor.calls[0][1].startswith("EXPLAIN "))
            self.assertEqual(executor.calls[0][2], 7)

    def test_executor_missing_skips(self):
        module = _FakeRunnerModule(None)
        with (
            mock.patch.object(dml_safety, "import_sibling", return_value=module),
            mock.patch.object(dml_safety, "safe_print") as printer,
        ):
            ok, msg = dml_safety.validate_syntax({}, "DELETE FROM t WHERE id=1;")
        self.assertTrue(ok)
        self.assertEqual(msg, "SKIP")
        self.assertIn("未集成 execute_sql", printer.call_args.args[0])

    def test_import_error_skips(self):
        with (
            mock.patch.object(dml_safety, "import_sibling", side_effect=ImportError("missing")),
            mock.patch.object(dml_safety, "safe_print"),
        ):
            ok, msg = dml_safety.validate_syntax({}, "DELETE FROM t WHERE id=1;")
        self.assertTrue(ok)
        self.assertEqual(msg, "SKIP")

    def test_explain_success(self):
        executor = _FakeExecutor((True, "", ""))
        with self._patch_runner(executor):
            ok, msg = dml_safety.validate_syntax({}, "DELETE FROM t WHERE id=1;")
        self.assertTrue(ok)
        self.assertEqual(msg, "OK")

    def test_syntax_error_blocks(self):
        executor = _FakeExecutor((False, "", "You have an error in your SQL syntax"))
        with self._patch_runner(executor):
            ok, msg = dml_safety.validate_syntax({}, "DELETE FROM t WHERE id=1;")
        self.assertFalse(ok)
        self.assertIn("syntax", msg)

    def test_infra_error_passes_with_note(self):
        executor = _FakeExecutor((False, "", "ERROR 2003: Can't connect to MySQL server"))
        with self._patch_runner(executor), mock.patch.object(dml_safety, "safe_print") as printer:
            ok, msg = dml_safety.validate_syntax({}, "DELETE FROM t WHERE id=1;")
        self.assertTrue(ok)
        self.assertIn("无法校验（连接/环境异常）", msg)
        self.assertIn("基础设施异常", printer.call_args.args[0])

    def test_execution_exception_blocks(self):
        executor = _FakeExecutor()
        executor.raise_exc = OSError("boom")
        with self._patch_runner(executor):
            ok, msg = dml_safety.validate_syntax({}, "DELETE FROM t WHERE id=1;")
        self.assertFalse(ok)
        self.assertEqual(msg, "校验异常: boom")


if __name__ == "__main__":
    unittest.main()
