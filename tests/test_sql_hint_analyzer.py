#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hint_analyzer 关键路径：SQL 解析、元数据批量查询/缓存、规则决策与注入。

元数据查询全部 mock（`run_mysql_query`），不连数据库；缓存用例在
`clear_metadata_cache()` 前后清理，保证进程级缓存不串场。
"""

import os
import sys
import unittest
from unittest import mock

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from modules.sql.execute_sql import hint_analyzer as ha


def _table(name, alias, rows=-1, in_where=False, has_index=False, join_column=""):
    t = ha.TableInfo(name, alias)
    t.rows = rows
    t.in_where = in_where
    t.has_join_index = has_index
    t.join_column = join_column
    return t


class TableInfoTest(unittest.TestCase):
    def test_repr_contains_fields(self):
        info = _table("db.t", "t", rows=5, join_column="id", has_index=True, in_where=True)
        text = repr(info)
        self.assertIn("db.t", text)
        self.assertIn("rows=5", text)
        self.assertIn("has_idx=True", text)

    def test_literal_escape_doubles_quotes(self):
        self.assertEqual(ha._sql_literal_escape("a'b"), "a''b")


class ParseSqlTest(unittest.TestCase):
    def test_single_table_returns_one(self):
        tables = ha.parse_sql("SELECT * FROM orders WHERE id = 1")
        self.assertEqual(len(tables), 1)
        self.assertEqual(tables[0].name, "orders")
        self.assertEqual(tables[0].alias, "orders")

    def test_join_with_aliases_and_where(self):
        sql = (
            "SELECT * FROM orders o JOIN users u ON o.user_id = u.id "
            "WHERE o.created_at > '2026-01-01'"
        )
        tables = ha.parse_sql(sql)
        by_alias = {t.alias: t for t in tables}
        self.assertEqual(set(by_alias), {"o", "u"})
        self.assertEqual(by_alias["o"].join_column, "user_id")
        self.assertEqual(by_alias["u"].join_column, "id")
        self.assertTrue(by_alias["o"].in_where)
        self.assertFalse(by_alias["u"].in_where)

    def test_left_join_without_alias_uses_table_name(self):
        tables = ha.parse_sql("SELECT * FROM a LEFT JOIN b ON a.id = b.id")
        self.assertEqual({t.name for t in tables}, {"a", "b"})
        self.assertEqual({t.alias for t in tables}, {"a", "b"})

    def test_join_as_alias(self):
        tables = ha.parse_sql("SELECT * FROM a JOIN b AS x ON a.id = x.id")
        self.assertIn("x", {t.alias for t in tables})

    def test_comma_join(self):
        tables = ha.parse_sql("SELECT * FROM t1, t2 WHERE t1.id = t2.id")
        self.assertEqual({t.name for t in tables}, {"t1", "t2"})

    def test_group_by_terminates_from_clause(self):
        tables = ha.parse_sql("SELECT * FROM a JOIN b ON a.id = b.id GROUP BY a.id")
        self.assertEqual({t.name for t in tables}, {"a", "b"})

    def test_order_by_and_limit_terminate(self):
        tables = ha.parse_sql("SELECT * FROM a JOIN b ON a.id = b.id ORDER BY a.id LIMIT 10")
        self.assertEqual({t.name for t in tables}, {"a", "b"})

    def test_schema_qualified_table(self):
        tables = ha.parse_sql("SELECT * FROM db1.t1 JOIN db2.t2 ON t1.id = t2.id")
        self.assertEqual({t.name for t in tables}, {"db1.t1", "db2.t2"})
        self.assertEqual({t.alias for t in tables}, {"t1", "t2"})

    def test_no_from_returns_empty(self):
        self.assertEqual(ha.parse_sql("SELECT 1"), [])


class TsvHelpersTest(unittest.TestCase):
    def test_parse_tsv_skips_blank_lines(self):
        self.assertEqual(ha._parse_tsv("a\tb\n\nc\td\n"), [["a", "b"], ["c", "d"]])

    def test_or_conditions_escape_quotes(self):
        text = ha._or_conditions([("db", "t'x")])
        self.assertEqual(
            text,
            "(TABLE_SCHEMA='db' AND TABLE_NAME='t''x')",
        )

    def test_or_conditions_multiple(self):
        text = ha._or_conditions([("d1", "t1"), ("d2", "t2")])
        self.assertIn(" OR ", text)
        self.assertIn("TABLE_NAME='t1'", text)
        self.assertIn("TABLE_NAME='t2'", text)


class RowsBatchTest(unittest.TestCase):
    def test_empty_pairs_no_query(self):
        with mock.patch.object(ha, "run_mysql_query") as query:
            self.assertEqual(ha._query_rows_batch({}, []), (True, {}))
        query.assert_not_called()

    def test_parses_rows_and_skips_non_integer(self):
        out = "db\tT1\t10\ndb\tT2\tbad\nshort\n"
        with mock.patch.object(ha, "run_mysql_query", return_value=(True, out, "")):
            ok, rows = ha._query_rows_batch({}, [("db", "T1")])
        self.assertTrue(ok)
        self.assertEqual(rows, {("db", "t1"): 10})

    def test_failure_reports_and_returns_false(self):
        with (
            mock.patch.object(ha, "run_mysql_query", return_value=(False, "", "denied")),
            mock.patch.object(ha, "safe_print") as printer,
        ):
            ok, rows = ha._query_rows_batch({}, [("db", "t")])
        self.assertFalse(ok)
        self.assertEqual(rows, {})
        self.assertIn("行数批量查询失败", printer.call_args.args[0])


class IndexBatchTest(unittest.TestCase):
    def test_first_index_column_and_primary(self):
        out = (
            "db\tt1\tid\tPRIMARY\t1\n"
            "db\tt1\tname\tidx_name\t1\n"
            "db\tt1\ttenant\tidx_multi\t2\n"
            "short\n"
        )
        with mock.patch.object(ha, "run_mysql_query", return_value=(True, out, "")):
            ok, result = ha._query_index_batch({}, [("db", "t1")])
        self.assertTrue(ok)
        entry = result[("db", "t1")]
        self.assertEqual(entry["columns"], {"id", "name"})
        self.assertEqual(entry["primary"], "id")

    def test_missing_seq_defaults_to_one(self):
        with mock.patch.object(ha, "run_mysql_query", return_value=(True, "db\tt\tcol\tidx\n", "")):
            ok, result = ha._query_index_batch({}, [("db", "t")])
        self.assertTrue(ok)
        self.assertIn("col", result[("db", "t")]["columns"])

    def test_invalid_seq_defaults_to_one(self):
        with mock.patch.object(
            ha, "run_mysql_query", return_value=(True, "db\tt\tcol\tidx\tNaN\n", "")
        ):
            ok, result = ha._query_index_batch({}, [("db", "t")])
        self.assertTrue(ok)
        self.assertIn("col", result[("db", "t")]["columns"])

    def test_failure_returns_false(self):
        with (
            mock.patch.object(ha, "run_mysql_query", return_value=(False, "", "x")),
            mock.patch.object(ha, "safe_print") as printer,
        ):
            ok, result = ha._query_index_batch({}, [("db", "t")])
        self.assertFalse(ok)
        self.assertEqual(result, {})
        self.assertIn("索引批量查询失败", printer.call_args.args[0])


class ShardByTest(unittest.TestCase):
    def test_parses_shard_by(self):
        ddl = "CREATE TABLE t (\n  id int\n) SHARD BY 'uid'"
        with mock.patch.object(ha, "run_mysql_query", return_value=(True, ddl, "")):
            self.assertEqual(ha._query_shard_by({}, "db", "t"), "uid")

    def test_non_shard_ddl_returns_none(self):
        with mock.patch.object(
            ha, "run_mysql_query", return_value=(True, "CREATE TABLE t (id int)", "")
        ):
            self.assertIsNone(ha._query_shard_by({}, "db", "t"))

    def test_failure_returns_none(self):
        with mock.patch.object(ha, "run_mysql_query", return_value=(False, "", "x")):
            self.assertIsNone(ha._query_shard_by({}, "db", "t"))

    def test_exception_returns_none(self):
        with mock.patch.object(ha, "run_mysql_query", side_effect=OSError("boom")):
            self.assertIsNone(ha._query_shard_by({}, "db", "t"))


class ResolveTableKeyTest(unittest.TestCase):
    def test_qualified_name(self):
        self.assertEqual(ha._resolve_table_key(ha.TableInfo("db.t", "t"), "fallback"), ("db", "t"))

    def test_unqualified_uses_database(self):
        self.assertEqual(
            ha._resolve_table_key(ha.TableInfo("t", "t"), "fallback"), ("fallback", "t")
        )

    def test_illegal_name_rejected(self):
        with mock.patch.object(ha, "safe_print") as printer:
            self.assertIsNone(ha._resolve_table_key(ha.TableInfo("bad-name", "b"), "db"))
        self.assertIn("非法字符", printer.call_args.args[0])


class EnsureCachedTest(unittest.TestCase):
    def setUp(self):
        ha.clear_metadata_cache()
        self.addCleanup(ha.clear_metadata_cache)

    def test_success_writes_cache(self):
        with (
            mock.patch.object(ha, "_query_rows_batch", return_value=(True, {("db", "t"): 100})),
            mock.patch.object(
                ha,
                "_query_index_batch",
                return_value=(True, {("db", "t"): {"columns": {"id"}, "primary": "id"}}),
            ),
            mock.patch.object(ha, "_query_shard_by", return_value="uid"),
        ):
            ha._ensure_cached({}, [("db", "t")])
        info = ha._METADATA_CACHE[("db", "t")]
        self.assertEqual(info["rows"], 100)
        self.assertEqual(info["columns"], {"id"})
        self.assertEqual(info["primary"], "id")
        self.assertEqual(info["shard"], "uid")

    def test_partial_failure_not_cached(self):
        with (
            mock.patch.object(ha, "_query_rows_batch", return_value=(False, {})),
            mock.patch.object(ha, "_query_index_batch", return_value=(True, {})),
            mock.patch.object(ha, "safe_print") as printer,
        ):
            ha._ensure_cached({}, [("db", "t")])
        self.assertEqual(ha._METADATA_CACHE, {})
        self.assertIn("本轮不写缓存", printer.call_args.args[0])

    def test_cached_table_not_requeried(self):
        ha._METADATA_CACHE[("db", "t")] = {"rows": 1}
        with mock.patch.object(ha, "_query_rows_batch") as rows_batch:
            ha._ensure_cached({}, [("db", "t")])
        rows_batch.assert_not_called()


class QueryTableMetadataTest(unittest.TestCase):
    def setUp(self):
        ha.clear_metadata_cache()
        self.addCleanup(ha.clear_metadata_cache)

    def test_applies_cached_values(self):
        ha._METADATA_CACHE[("db", "t")] = {
            "rows": "42",
            "columns": {"uid"},
            "primary": "id",
            "shard": "uid",
        }
        table = _table("db.t", "t", join_column="uid")
        with mock.patch.object(ha, "_ensure_cached"):
            ha.query_table_metadata({"database": "db"}, [table])
        self.assertEqual(table.rows, 42)
        self.assertTrue(table.has_join_index)
        self.assertEqual(table.shard_key, "uid")

    def test_unknown_rows_stay_minus_one(self):
        ha._METADATA_CACHE[("db", "t")] = {"rows": None, "columns": set(), "shard": None}
        table = _table("db.t", "t", join_column="id")
        with mock.patch.object(ha, "_ensure_cached"):
            ha.query_table_metadata({"database": "db"}, [table])
        self.assertEqual(table.rows, -1)
        self.assertFalse(table.has_join_index)

    def test_invalid_tables_skipped(self):
        table = _table("bad-name", "b", join_column="id")
        with mock.patch.object(ha, "_ensure_cached") as ensure, mock.patch.object(ha, "safe_print"):
            ha.query_table_metadata({}, [table])
        ensure.assert_not_called()


class DecideHintTest(unittest.TestCase):
    def test_single_table_no_hint(self):
        hint, reason = ha.decide_hint([_table("a", "a", rows=1)])
        self.assertEqual(hint, "")
        self.assertIn("单表", reason)

    def test_unknown_rows_skips_rules(self):
        hint, reason = ha.decide_hint([_table("a", "a", rows=1), _table("b", "b", rows=-1)])
        self.assertEqual(hint, "")
        self.assertIn("未知", reason)

    def test_two_big_tables_without_filter_use_hash(self):
        hint, _ = ha.decide_hint([_table("a", "a", rows=300000), _table("b", "b", rows=400000)])
        self.assertEqual(hint, "/*+ use_hash(b) */")

    def test_two_unfiltered_small_tables_no_hint(self):
        hint, reason = ha.decide_hint([_table("a", "a", rows=10), _table("b", "b", rows=20)])
        self.assertEqual(hint, "")
        self.assertIn("未达", reason)

    def test_driven_without_index_no_hint(self):
        tables = [
            _table("a", "a", rows=10, in_where=True, join_column="id"),
            _table("b", "b", rows=1000, has_index=False, join_column="id"),
        ]
        hint, reason = ha.decide_hint(tables)
        self.assertEqual(hint, "")
        self.assertIn("无索引", reason)

    def test_matching_shard_key_no_hint(self):
        driver = _table("a", "a", rows=10, in_where=True, join_column="uid")
        driven = _table("b", "b", rows=1000, has_index=True, join_column="uid")
        driver.shard_key = "uid"
        driven.shard_key = "uid"
        hint, reason = ha.decide_hint([driver, driven])
        self.assertEqual(hint, "")
        self.assertIn("分片键一致", reason)

    def test_large_driver_uses_hash(self):
        driver = _table("a", "a", rows=80000, in_where=True, join_column="id")
        driven = _table("b", "b", rows=100000, has_index=True, join_column="id")
        hint, _ = ha.decide_hint([driver, driven])
        self.assertEqual(hint, "/*+ use_hash(b) */")

    def test_large_resultset_uses_hash(self):
        driver = _table("a", "a", rows=30000, in_where=True, join_column="id")
        driven = _table("b", "b", rows=100000, has_index=True, join_column="id")
        with (
            mock.patch("modules.sql.execute_sql.config.JOIN_ESTIMATION_MULTIPLIER", 20),
            mock.patch("modules.sql.execute_sql.config.LARGE_RESULTSET_THRESHOLD", 100000),
        ):
            hint, reason = ha.decide_hint([driver, driven])
        self.assertEqual(hint, "/*+ use_hash(b) */")
        self.assertIn("结果集估算", reason)

    def test_small_driver_uses_nl(self):
        driver = _table("small", "s", rows=100, in_where=True, join_column="id")
        driven = _table("big", "b", rows=500000, has_index=True, join_column="id")
        hint, reason = ha.decide_hint([driver, driven])
        self.assertEqual(hint, "/*+ leading(s) use_nl(b) */")
        self.assertIn("使用 NL", reason)

    def test_multi_table_without_index_on_driven(self):
        tables = [
            _table("a", "a", rows=10),
            _table("b", "b", rows=100),
            _table("c", "c", rows=1000, has_index=False, join_column="id"),
        ]
        hint, reason = ha.decide_hint(tables)
        self.assertEqual(hint, "")
        self.assertIn("无索引", reason)

    def test_multi_table_builds_leading_chain(self):
        tables = [
            _table("a", "a", rows=10),
            _table("b", "b", rows=100),
            _table("c", "c", rows=1000, has_index=True, join_column="id"),
        ]
        hint, reason = ha.decide_hint(tables)
        self.assertEqual(hint, "/*+ leading(a, b) use_nl(c) */")
        self.assertIn("多表JOIN", reason)


class AutoOptimizeTest(unittest.TestCase):
    def test_single_table_returns_original(self):
        sql = "SELECT * FROM t"
        self.assertEqual(ha.auto_optimize({}, sql), (sql, "单表查询，无需优化"))

    def test_injects_hint_into_select(self):
        tables = [_table("a", "a", rows=1), _table("b", "b", rows=2)]
        with (
            mock.patch.object(ha, "parse_sql", return_value=tables),
            mock.patch.object(ha, "query_table_metadata"),
            mock.patch.object(ha, "decide_hint", return_value=("/*+ leading(a) */", "reason")),
            mock.patch.object(ha, "safe_print"),
        ):
            sql, reason = ha.auto_optimize({}, "SELECT * FROM a JOIN b ON a.id = b.id")
        self.assertEqual(sql, "SELECT /*+ leading(a) */ * FROM a JOIN b ON a.id = b.id")
        self.assertEqual(reason, "reason")

    def test_existing_hint_skips_injection(self):
        tables = [_table("a", "a", rows=1), _table("b", "b", rows=2)]
        original = "SELECT /*+ use_hash(b) */ * FROM a JOIN b ON a.id = b.id"
        with (
            mock.patch.object(ha, "parse_sql", return_value=tables),
            mock.patch.object(ha, "query_table_metadata"),
            mock.patch.object(ha, "decide_hint", return_value=("/*+ leading(a) */", "reason")),
            mock.patch.object(ha, "safe_print") as printer,
        ):
            sql, _ = ha.auto_optimize({}, original)
        self.assertEqual(sql, original)
        self.assertTrue(any("跳过注入" in c.args[0] for c in printer.call_args_list))

    def test_non_select_start_not_injected(self):
        tables = [_table("a", "a", rows=1), _table("b", "b", rows=2)]
        original = "(SELECT * FROM a JOIN b ON a.id = b.id) UNION (SELECT 1)"
        with (
            mock.patch.object(ha, "parse_sql", return_value=tables),
            mock.patch.object(ha, "query_table_metadata"),
            mock.patch.object(ha, "decide_hint", return_value=("/*+ leading(a) */", "reason")),
            mock.patch.object(ha, "safe_print") as printer,
        ):
            sql, _ = ha.auto_optimize({}, original)
        self.assertEqual(sql, original)
        self.assertTrue(any("未注入" in c.args[0] for c in printer.call_args_list))

    def test_no_hint_returns_original(self):
        tables = [_table("a", "a", rows=1), _table("b", "b", rows=2)]
        with (
            mock.patch.object(ha, "parse_sql", return_value=tables),
            mock.patch.object(ha, "query_table_metadata"),
            mock.patch.object(ha, "decide_hint", return_value=("", "no hint")),
            mock.patch.object(ha, "safe_print"),
        ):
            sql, reason = ha.auto_optimize({}, "SELECT * FROM a JOIN b ON a.id = b.id")
        self.assertEqual(reason, "no hint")
        self.assertTrue(sql.startswith("SELECT *"))

    def test_parse_exception_falls_back(self):
        with (
            mock.patch.object(ha, "parse_sql", side_effect=ValueError("bad sql")),
            mock.patch.object(ha, "safe_print") as printer,
        ):
            sql, reason = ha.auto_optimize({}, "SELECT 1")
        self.assertEqual(sql, "SELECT 1")
        self.assertIn("分析异常", reason)
        self.assertIn("自动分析失败", printer.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
