# -*- coding: utf-8 -*-
"""SQL DML 风险识别回归测试（DDL 隐式提交 / 无 WHERE 判定）。"""

import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.sql.sql_dml import dml_safety  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
