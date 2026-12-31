# -*- coding: utf-8 -*-
"""SQL DML 风险识别回归测试（DDL 隐式提交 / 无 WHERE 判定）。"""

import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.sql.sql_dml import dml_safety


class ClassifyRiskTest(unittest.TestCase):
    """(SQL, 期望风险级别, 是否含 DDL)。"""

    CASES = [
        ("TRUNCATE t;", "HIGH", True),
        ("TRUNCATE TABLE t;", "HIGH", True),
        ("DROP TRIGGER trg;", "HIGH", True),
        ("DROP PROCEDURE p;", "HIGH", True),
        ("ALTER TABLE t ADD COLUMN c int;", "HIGH", True),
        ("DELETE FROM t;", "HIGH", False),
        ("DELETE FROM db.t", "HIGH", False),
        ("UPDATE t SET a = 1;", "HIGH", False),
        ("UPDATE t SET a = 1", "HIGH", False),
        # 子查询里的 WHERE 不能算"已限定范围"
        ("UPDATE t SET a = (SELECT c FROM x WHERE id = 1);", "HIGH", False),
        ("UPDATE t SET name = 'where';", "HIGH", False),
        ("DELETE FROM t WHERE id = 1;", "LOW", False),
        ("UPDATE t SET a = 1 WHERE id = 2;", "LOW", False),
        ("INSERT INTO t VALUES (1);", "LOW", False),
        # 字符串字面量里的 DDL 关键字不应误判
        ("select * from t where a = 'drop table y';", "LOW", False),
        ("CREATE INDEX i ON t(c);", "MEDIUM", True),
    ]

    def test_cases(self):
        for sql, expected_risk, expected_ddl in self.CASES:
            with self.subTest(sql=sql):
                risk, _hits = dml_safety.classify_risk(sql)
                self.assertEqual(risk, expected_risk)
                self.assertEqual(dml_safety.contains_ddl(sql), expected_ddl)


class SplitStatementsTest(unittest.TestCase):
    def test_counts(self):
        self.assertEqual(len(dml_safety.split_statements("a; b; c")), 3)
        self.assertEqual(len(dml_safety.split_statements("insert into t values(1);")), 1)


class DdlCoverageTest(unittest.TestCase):
    """F3：MySQL 全量 DDL 对象 / 修饰符组合的识别矩阵。

    每条用例同时锁住 contains_ddl、has_implicit_commit 与 classify_risk：
    漏识别任一项都会让 --allow-ddl 硬闸门被绕过，或让失败时谎报已回滚。
    """

    # (SQL, 期望风险级别)；所有项都必须 contains_ddl=True / has_implicit_commit=True
    DDL_CASES = [
        # 原有覆盖（不得回退）
        ("CREATE TABLE t (id int);", "MEDIUM"),
        ("CREATE TEMPORARY TABLE t (id int);", "MEDIUM"),
        ("CREATE OR REPLACE VIEW v AS SELECT 1;", "MEDIUM"),
        ("CREATE UNIQUE INDEX i ON t(c);", "MEDIUM"),
        ("CREATE FULLTEXT INDEX i ON t(c);", "MEDIUM"),
        ("CREATE SPATIAL INDEX i ON t(c);", "MEDIUM"),
        ("CREATE INDEX i ON t(c);", "MEDIUM"),
        ("CREATE DATABASE db2;", "MEDIUM"),
        ("ALTER TABLE t ADD COLUMN c int;", "HIGH"),
        ("DROP TEMPORARY TABLE t;", "HIGH"),
        ("DROP TABLE t;", "HIGH"),
        ("DROP DATABASE db2;", "HIGH"),
        ("DROP INDEX i ON t;", "HIGH"),
        ("DROP VIEW v;", "HIGH"),
        ("DROP TRIGGER trg;", "HIGH"),
        ("DROP PROCEDURE p;", "HIGH"),
        ("DROP FUNCTION f;", "HIGH"),
        ("DROP EVENT e;", "HIGH"),
        ("TRUNCATE t;", "HIGH"),
        ("TRUNCATE TABLE t;", "HIGH"),
        ("RENAME TABLE a TO b;", "MEDIUM"),
        ("GRANT SELECT ON *.* TO u;", "HIGH"),
        ("REVOKE SELECT ON *.* FROM u;", "HIGH"),
        ("SET PASSWORD FOR u = 'x';", "HIGH"),
        ("CREATE USER u IDENTIFIED BY 'x';", "HIGH"),
        ("CREATE ROLE r;", "HIGH"),
        # F3 新增：CREATE 各对象族
        ("CREATE SCHEMA s;", "MEDIUM"),
        ("CREATE TRIGGER tr BEFORE INSERT ON t FOR EACH ROW SET @x=1;", "HIGH"),
        ("CREATE PROCEDURE p() SELECT 1;", "HIGH"),
        ("CREATE PROCEDURE p() BEGIN SELECT 1; END;", "HIGH"),
        ("CREATE FUNCTION f() RETURNS INT RETURN 1;", "HIGH"),
        ("CREATE EVENT e ON SCHEDULE EVERY 1 DAY DO SELECT 1;", "HIGH"),
        ("CREATE SERVER s FOREIGN DATA WRAPPER mysql OPTIONS ();", "MEDIUM"),
        ("CREATE TABLESPACE ts ADD DATAFILE 'x.ibd';", "MEDIUM"),
        ("CREATE UNDO TABLESPACE ts ADD DATAFILE 'x.ibd';", "MEDIUM"),
        ("CREATE LOGFILE GROUP lg ADD UNDOFILE 'x';", "MEDIUM"),
        ("CREATE RESOURCE GROUP rg TYPE = SYSTEM;", "MEDIUM"),
        ("CREATE SPATIAL REFERENCE SYSTEM 4120 NAME 'wgs84';", "MEDIUM"),
        # F3 新增：ALTER 各对象族
        ("ALTER DATABASE d CHARACTER SET utf8mb4;", "MEDIUM"),
        ("ALTER SCHEMA s CHARACTER SET utf8mb4;", "MEDIUM"),
        ("ALTER VIEW v AS SELECT 1;", "HIGH"),
        ("ALTER EVENT e DISABLE;", "HIGH"),
        ("ALTER PROCEDURE p COMMENT 'x';", "HIGH"),
        ("ALTER FUNCTION f COMMENT 'x';", "HIGH"),
        ("ALTER SERVER s OPTIONS ();", "HIGH"),
        ("ALTER TABLESPACE ts SET INACTIVE;", "HIGH"),
        ("ALTER UNDO TABLESPACE ts SET INACTIVE;", "HIGH"),
        ("ALTER LOGFILE GROUP lg ADD UNDOFILE 'y';", "HIGH"),
        ("ALTER RESOURCE GROUP rg DISABLE;", "HIGH"),
        ("ALTER SPATIAL REFERENCE SYSTEM 4120 NAME 'x';", "HIGH"),
        ("ALTER INSTANCE ROTATE INNODB MASTER KEY;", "MEDIUM"),
        ("ALTER USER u IDENTIFIED BY 'x';", "HIGH"),
        # F3 新增：DROP 各对象族
        ("DROP SCHEMA s;", "HIGH"),
        ("DROP USER u;", "HIGH"),
        ("DROP ROLE r;", "HIGH"),
        ("DROP SERVER s;", "HIGH"),
        ("DROP TABLESPACE ts;", "HIGH"),
        ("DROP UNDO TABLESPACE ts;", "HIGH"),
        ("DROP LOGFILE GROUP lg;", "HIGH"),
        ("DROP RESOURCE GROUP rg;", "HIGH"),
        ("DROP SPATIAL REFERENCE SYSTEM 4120;", "HIGH"),
        ("RENAME USER a TO b;", "HIGH"),
        # F3 新增：装载插件 / 组件
        ("INSTALL PLUGIN p SONAME 'p.so';", "HIGH"),
        ("UNINSTALL PLUGIN p;", "HIGH"),
        ("INSTALL COMPONENT 'file://component';", "HIGH"),
        ("UNINSTALL COMPONENT 'file://component';", "HIGH"),
        # F3 新增：修饰符组合（OR REPLACE / DEFINER / SQL SECURITY / ALGORITHM）
        ("CREATE OR REPLACE VIEW v AS SELECT 1;", "MEDIUM"),
        (
            "CREATE ALGORITHM=MERGE DEFINER = CURRENT_USER SQL SECURITY INVOKER "
            "VIEW v AS SELECT 1;",
            "MEDIUM",
        ),
        (
            "CREATE OR REPLACE ALGORITHM = TEMPTABLE DEFINER=`root`@`localhost` "
            "SQL SECURITY DEFINER VIEW v AS SELECT 1;",
            "MEDIUM",
        ),
        ("CREATE DEFINER = 'root'@'localhost' PROCEDURE p() SELECT 1;", "HIGH"),
        (
            "CREATE DEFINER=`root`@`localhost` TRIGGER tr BEFORE INSERT ON t "
            "FOR EACH ROW SET @x=1;",
            "HIGH",
        ),
        ("CREATE DEFINER = CURRENT_USER PROCEDURE p() SELECT 1;", "HIGH"),
        ("CREATE DEFINER=CURRENT_USER() EVENT e ON SCHEDULE EVERY 1 DAY DO SELECT 1;", "HIGH"),
        ("CREATE AGGREGATE FUNCTION f RETURNS INT SONAME 'f.so';", "HIGH"),
        ("CREATE FUNCTION f RETURNS INT SONAME 'f.so';", "HIGH"),
        (
            "ALTER ALGORITHM=UNDEFINED DEFINER=`root`@`localhost` SQL SECURITY DEFINER "
            "VIEW v AS SELECT 1;",
            "HIGH",
        ),
        # 大小写、多空白与换行（DEFINER 的 @ 两侧允许空白）
        ("create procedure p() select 1;", "HIGH"),
        ("CrEaTe\n\tTrIgGeR tr BEFORE INSERT ON t FOR EACH ROW SET @x=1;", "HIGH"),
        ("create\ndefiner = 'u' @ 'h'\nprocedure p() select 1;", "HIGH"),
        ("ALTER\n   VIEW   v\nAS SELECT 1;", "HIGH"),
        ("drop   temporary   table   t;", "HIGH"),
        # 可执行注释 /*! ... */ 里的 DDL 真的会执行
        ("/*!50000 CREATE TRIGGER tr BEFORE INSERT ON t FOR EACH ROW SET @x=1 */;", "HIGH"),
        ("/*!40101 ALTER VIEW v AS SELECT 1 */;", "HIGH"),
        # 多语句：DDL 不在第一条
        ("INSERT INTO t VALUES (1); CREATE PROCEDURE p() SELECT 1;", "HIGH"),
        ("DELETE FROM t WHERE id=1; ALTER VIEW v AS SELECT 1;", "HIGH"),
    ]

    # 非 DDL / 不隐式提交的普通 DML 与字面量、注释干扰
    NON_DDL_CASES = [
        "SELECT 1;",
        "INSERT INTO t VALUES (1);",
        "UPDATE t SET a=1 WHERE id=1;",
        "DELETE FROM t WHERE id=1;",
        "SELECT 'CREATE PROCEDURE p() SELECT 1;';",
        "SELECT 'CREATE TRIGGER tr BEFORE INSERT ON t FOR EACH ROW SET @x=1';",
        "SELECT 'ALTER VIEW v AS SELECT 1';",
        "SELECT 'CREATE DEFINER = CURRENT_USER EVENT e ON SCHEDULE EVERY 1 DAY DO SELECT 1';",
        "INSERT INTO t VALUES ('CREATE FUNCTION f() RETURNS INT RETURN 1');",
        "UPDATE t SET note='CREATE TABLE x' WHERE id=1;",
        "DELETE FROM t WHERE note='DROP PROCEDURE p';",
        "-- CREATE PROCEDURE p() SELECT 1;\nSELECT 1;",
        "# ALTER VIEW v AS SELECT 1;\nSELECT 1;",
        "/* CREATE TRIGGER tr BEFORE INSERT ON t FOR EACH ROW SET @x=1; */ SELECT 1;",
        "SELECT 1 /*!50000 */;",
    ]

    def test_ddl_cases(self):
        for sql, expected_risk in self.DDL_CASES:
            with self.subTest(sql=sql):
                self.assertTrue(dml_safety.contains_ddl(sql), "contains_ddl 应命中最新的 DDL 对象")
                self.assertTrue(
                    dml_safety.has_implicit_commit(sql), "DDL 必须视为隐式提交，不能承诺回滚"
                )
                risk, hits = dml_safety.classify_risk(sql)
                self.assertEqual(risk, expected_risk)
                if expected_risk == "HIGH":
                    self.assertTrue(hits, "高风险必须给出命中描述")
                else:
                    self.assertEqual(hits, ["DDL 语句"])

    def test_non_ddl_cases_stay_low_and_rollbackable(self):
        for sql in self.NON_DDL_CASES:
            with self.subTest(sql=sql):
                self.assertFalse(dml_safety.contains_ddl(sql))
                self.assertFalse(dml_safety.has_implicit_commit(sql))
                risk, hits = dml_safety.classify_risk(sql)
                self.assertEqual(risk, "LOW")
                self.assertEqual(hits, [])

    def test_high_risk_hits_identify_objects(self):
        for sql, needle in (
            ("CREATE PROCEDURE p() SELECT 1;", "CREATE PROCEDURE"),
            ("ALTER VIEW v AS SELECT 1;", "ALTER VIEW"),
            (
                "CREATE DEFINER=CURRENT_USER() TRIGGER tr BEFORE INSERT ON t "
                "FOR EACH ROW SET @x=1;",
                "CREATE DEFINER=CURRENT_USER() TRIGGER",
            ),
        ):
            with self.subTest(sql=sql):
                risk, hits = dml_safety.classify_risk(sql)
                self.assertEqual(risk, "HIGH")
                self.assertTrue(any(needle in hit for hit in hits), hits)


if __name__ == "__main__":
    unittest.main()
