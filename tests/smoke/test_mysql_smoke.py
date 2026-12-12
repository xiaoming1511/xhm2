# -*- coding: utf-8 -*-
"""MySQL 真实链路 smoke：项目代码 → 真实 mysqld。

覆盖三层：

1. ``modules.sql.param_core.run_sql_command``：项目统一的 mysql 命令执行封装；
2. ``common.mysql_client.run_mysql_query``：子进程执行封装与错误上报；
3. ``modules.sql.execute_sql._run_single_task``：配置驱动的导出任务（输出文件 +
   调度结果）。

所有 SQL 都使用唯一表名，``addCleanup`` 负责 ``DROP TABLE``，失败也不留脏数据。
"""

from __future__ import annotations

import contextlib
import os
import unittest
from contextlib import ExitStack
from unittest import mock

from common import mysql_client
from common.exceptions import MySQLQueryError
from modules.sql import param_core
from modules.sql.execute_sql import execute_sql as execute_sql_mod

from . import smoke_helpers as h


def _exec_sql(cnf_path: str, sql: str, timeout: int = 30) -> str:
    """通过项目封装执行一条 SQL 并返回 stdout。"""
    return param_core.run_sql_command(
        h.mysql_command(cnf_path, database=h.MYSQL_DATABASE),
        timeout=timeout,
        stdin_data=sql,
    )


def _drop_table(cnf_path: str, table: str) -> None:
    """清理临时表（失败时忽略，避免掩盖真正的断言失败）。"""
    with contextlib.suppress(MySQLQueryError):
        _exec_sql(cnf_path, "DROP TABLE IF EXISTS `{}`;".format(table))


def _create_fixture_table(cnf_path: str, table: str) -> None:
    """建一张两行的临时表。"""
    _exec_sql(
        cnf_path,
        "CREATE TABLE `{}` (id INT PRIMARY KEY, name VARCHAR(32)) ENGINE=InnoDB;".format(table),
    )
    _exec_sql(
        cnf_path, "INSERT INTO `{}` (id, name) VALUES (1, 'alpha'), (2, 'beta');".format(table)
    )


class _MysqlBase(unittest.TestCase):
    """共享：临时 HOME + 临时凭据文件 + 等待 mysqld 就绪。"""

    cnf_path = ""

    @classmethod
    def setUpClass(cls):
        cls._stack = ExitStack()
        cls.addClassCleanup(cls._stack.close)
        cls._home = cls._stack.enter_context(h.isolated_home())
        h.activate_home(cls._stack, cls._home)
        cls.cnf_path = cls._stack.enter_context(h.mysql_option_file())
        h.wait_until(cls._ping, timeout=60, description="MySQL 可连接")

    @classmethod
    def _ping(cls) -> bool:
        try:
            _exec_sql(cls.cnf_path, "SELECT 1;", timeout=10)
            return True
        except MySQLQueryError:
            return False

    def _run(self, sql: str, timeout: int = 30) -> str:
        return _exec_sql(self.cnf_path, sql, timeout=timeout)


@h.smoke_only
class MysqlParamCoreSmokeTest(_MysqlBase):
    """``param_core.run_sql_command`` 对真实 MySQL 的建表/写入/查询/报错。"""

    def setUp(self):
        self.table = h.unique_name("xhm_smoke_param_")
        self.addCleanup(_drop_table, self.cnf_path, self.table)

    def test_create_insert_select_round_trip(self):
        self._run(
            "CREATE TABLE `{}` (id INT PRIMARY KEY, name VARCHAR(32)) ENGINE=InnoDB;".format(
                self.table
            )
        )
        self._run(
            "INSERT INTO `{}` (id, name) VALUES (1, 'alpha'), (2, 'beta');".format(self.table)
        )
        out = self._run("SELECT id, name FROM `{}` ORDER BY id;".format(self.table))
        self.assertEqual(out.splitlines(), ["1\talpha", "2\tbeta"])

    def test_invalid_sql_raises_mysql_query_error(self):
        missing = h.unique_name("xhm_smoke_missing_")
        with self.assertRaises(MySQLQueryError) as ctx:
            self._run("SELECT * FROM `{}`;".format(missing))
        self.assertTrue(str(ctx.exception).strip())


@h.smoke_only
class MysqlClientSmokeTest(_MysqlBase):
    """``common.mysql_client`` 的命令构造与 ``run_mysql_query`` 真实执行。"""

    def setUp(self):
        self.table = h.unique_name("xhm_smoke_client_")
        self.addCleanup(_drop_table, self.cnf_path, self.table)
        _create_fixture_table(self.cnf_path, self.table)

    def _cmd(self, task, sql=None):
        return h.mysql_command(
            self.cnf_path,
            database=task.get("database") or h.MYSQL_DATABASE,
            extra=["-e", sql] if sql is not None else None,
        )

    def test_build_mysql_cmd_structure(self):
        def fake_get_config(section, key=None, default=None):
            if key in ("default_login_path", "default_database"):
                return ""
            return default

        with mock.patch.object(mysql_client, "get_config", side_effect=fake_get_config):
            cmd = mysql_client.build_mysql_cmd({"database": h.MYSQL_DATABASE, "charset": "utf8mb4"})
        self.assertEqual(cmd[0], mysql_client.get_mysql_cmd())
        self.assertIn("-N", cmd)
        self.assertIn("-B", cmd)
        self.assertEqual(cmd[-1], h.MYSQL_DATABASE)

    def test_run_mysql_query_returns_rows(self):
        task = {"database": h.MYSQL_DATABASE, "charset": "utf8mb4"}
        with mock.patch.object(
            mysql_client, "build_mysql_cmd", side_effect=lambda t, sql=None: self._cmd(t, sql)
        ):
            ok, out, err = mysql_client.run_mysql_query(
                task, "SELECT name FROM `{}` ORDER BY id;".format(self.table)
            )
        self.assertTrue(ok, err)
        self.assertEqual(out.splitlines(), ["alpha", "beta"])

    def test_run_mysql_query_reports_error(self):
        task = {"database": h.MYSQL_DATABASE, "charset": "utf8mb4"}
        with mock.patch.object(
            mysql_client, "build_mysql_cmd", side_effect=lambda t, sql=None: self._cmd(t, sql)
        ):
            ok, _out, err = mysql_client.run_mysql_query(
                task, "SELECT * FROM `{}`;".format(h.unique_name("xhm_smoke_missing_"))
            )
        self.assertFalse(ok)
        self.assertTrue(err.strip())


@h.smoke_only
class ExecuteSqlConfigDrivenSmokeTest(_MysqlBase):
    """``execute_sql._run_single_task`` 的配置驱动链路：真实 SQL + 输出文件 + 状态。"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.table = h.unique_name("xhm_smoke_exec_")
        cls.addClassCleanup(_drop_table, cls.cnf_path, cls.table)
        _create_fixture_table(cls.cnf_path, cls.table)

    def _cmd(self, task, sql=None):
        return h.mysql_command(
            self.cnf_path,
            database=task.get("database") or h.MYSQL_DATABASE,
            extra=["-e", sql] if sql is not None else None,
        )

    def _run_task(self, sql: str, output_name: str):
        output_path = os.path.join("temp", output_name)
        absolute = os.path.join(h.repo_root(), output_path)
        self.addCleanup(h.cleanup_repo_temp, absolute)
        task = {
            "_comment": "smoke",
            "sql": sql,
            "output_path": output_path,
            "database": h.MYSQL_DATABASE,
            "charset": "utf8mb4",
        }
        with (
            mock.patch.object(
                mysql_client, "build_mysql_cmd", side_effect=lambda t, sql=None: self._cmd(t, sql)
            ),
            mock.patch.object(execute_sql_mod, "_log_task_to_file", lambda *args, **kwargs: None),
        ):
            results, failed = execute_sql_mod._run_single_task(task, {}, False, None, "")
        return results, failed, absolute

    def test_select_writes_output_file_and_completed_status(self):
        results, failed, absolute = self._run_task(
            "SELECT name FROM `{}` ORDER BY id".format(self.table),
            h.unique_name("xhm_smoke_exec_") + ".out",
        )
        self.assertEqual(failed, [])
        self.assertEqual(results[0]["status"], "completed")
        self.assertEqual(results[0]["rows"], 2)
        with open(absolute, "r", encoding="utf-8") as handle:
            content = handle.read()
        self.assertIn("alpha", content)
        self.assertIn("beta", content)

    def test_mysql_error_marks_task_failed(self):
        results, failed, _absolute = self._run_task(
            "SELECT * FROM `{}`".format(h.unique_name("xhm_smoke_missing_")),
            h.unique_name("xhm_smoke_exec_") + ".out",
        )
        self.assertEqual(failed, [1])
        self.assertEqual(results[0]["status"], "failed")
        self.assertTrue(results[0].get("error", "").strip())
