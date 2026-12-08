#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""演练副本入口 ``modules/sql/yuan/queryAndUpdate_sql.py`` 的行为特征测试。

本文件锁定「用户可见行为」——命令行参数、mysql argv 顺序、输出文案与退出码，
供把命令构造收敛到共享核心时做差分对比。用例只 mock 子进程边界
（``modules.sql.param_core.run_command``），不依赖本机 mysql 客户端。

覆盖矩阵：

- 查询 / 更新、带参 / 不带参、``--json`` 与文本输出；
- 有数据 / 无数据 / UPDATE 回读为空 / mysql 执行失败；
- ``--login-path`` 与显式 ``-u/-h/-P`` 两种连接方式（含 ``MYSQL_PWD``）；
- 注入形态（含 ANSI_QUOTES 下作为标识符边界的双引号）在执行前被拒绝。
"""

import contextlib
import io
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common.exceptions import MySQLQueryError
from modules.sql import param_core
from modules.sql import queryAndUpdate_sql as production
from modules.sql.yuan import queryAndUpdate_sql as Q

_PROG = "queryAndUpdate_sql.py"
_ROW = "SW|~|desc|~|1\n"


def _cfg(**overrides):
    values = {
        "SEP": "|~|",
        "TABLE": "MCI_SA_SYSTEMPARAM",
        "LOGIN_PATH": "lp",
        "MYSQL_HOST": "10.0.0.1",
        "MYSQL_PORT": 3306,
        "MYSQL_USER": "ops",
        "MYSQL_PASSWORD": "",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class _EntryHarness(unittest.TestCase):
    """驱动 ``main()`` 并捕获 stdout / 退出码 / 子进程调用。"""

    def run_entry(self, argv, result=(True, _ROW, ""), config=None):
        out = io.StringIO()
        with mock.patch.object(Q, "_config", config or _cfg()):
            with mock.patch("modules.sql.param_core.run_command", return_value=result) as run:
                with mock.patch.object(sys, "argv", [_PROG, *argv]):
                    with contextlib.redirect_stdout(out):
                        code = 0
                        try:
                            Q.main()
                        except SystemExit as exc:
                            code = exc.code
        return code, out.getvalue(), run

    def assert_no_subprocess(self, run):
        self.assertFalse(run.called, "参数校验失败时不得启动 mysql 子进程")


class QueryEntryTest(_EntryHarness):
    def test_query_renders_three_line_block(self):
        code, out, run = self.run_entry(["query", "SW"])
        self.assertEqual(code, 0)
        self.assertEqual(out, "开关名称：SW\n开关内容：desc\n当前值：1\n")
        cmd = run.call_args.args[0]
        self.assertEqual(
            cmd[:6],
            ["mysql", "--login-path=lp", "--default-character-set=utf8mb4", "-N", "-s", "-e"],
        )
        self.assertIn(" FROM MCI_SA_SYSTEMPARAM WHERE PARAMNAME = 'SW';", cmd[6])
        self.assertEqual(run.call_args.kwargs["timeout"], 60)

    def test_query_alias_q(self):
        code, out, run = self.run_entry(["q", "SW"])
        self.assertEqual((code, out), (0, "开关名称：SW\n开关内容：desc\n当前值：1\n"))
        self.assertTrue(run.called)

    def test_query_without_rows_prints_no_data(self):
        code, out, _ = self.run_entry(["query", "SW"], result=(True, "", ""))
        self.assertEqual((code, out), (0, "(无数据)\n"))

    def test_query_multiple_rows_separated_by_blank_line(self):
        rows = "A|~|a|~|1\nB|~|b|~|2\n"
        code, out, _ = self.run_entry(["query", "SW"], result=(True, rows, ""))
        self.assertEqual(code, 0)
        self.assertEqual(
            out,
            "开关名称：A\n开关内容：a\n当前值：1\n\n开关名称：B\n开关内容：b\n当前值：2\n",
        )

    def test_query_json_mode(self):
        code, out, _ = self.run_entry(["--json", "query", "SW"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["command"], "query")
        self.assertEqual(payload["code"], 0)
        self.assertEqual(payload["data"]["rows"], [["SW", "desc", "1"]])
        self.assertEqual(payload["data"]["headers"], param_core.PARAM_COLUMNS)


class UpdateEntryTest(_EntryHarness):
    def test_update_uppercases_code_value(self):
        code, out, run = self.run_entry(["update", "SW", "abc"])
        self.assertEqual(code, 0)
        self.assertEqual(out, "开关名称：SW\n开关内容：desc\n当前值：1\n")
        sql = run.call_args.args[0][-1]
        self.assertIn("SET PARAMVALUE = 'ABC'", sql)
        self.assertIn("WHERE PARAMNAME = 'SW'", sql)
        self.assertIn("COMMIT;", sql)
        self.assertEqual(sql.count("SELECT"), 1)

    def test_update_keeps_numeric_leading_zeros_quoted(self):
        _, _, run = self.run_entry(["update", "SW", "007"])
        sql = run.call_args.args[0][-1]
        self.assertIn("SET PARAMVALUE = '007'", sql)

    def test_update_alias_u(self):
        code, _, run = self.run_entry(["u", "SW", "2"])
        self.assertEqual(code, 0)
        self.assertIn("SET PARAMVALUE = '2'", run.call_args.args[0][-1])

    def test_update_json_mode(self):
        code, out, _ = self.run_entry(["--json", "update", "SW", "abc"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["command"], "query")

    def test_update_empty_readback_exits_config_error(self):
        code, out, _ = self.run_entry(["update", "SW", "abc"], result=(True, "", ""))
        self.assertEqual(code, 2)
        self.assertIn("更新失败", out)
        self.assertIn("PARAMNAME [SW] 不存在", out)


class ErrorEntryTest(_EntryHarness):
    def test_mysql_failure_exits_config_error(self):
        code, out, _ = self.run_entry(["query", "SW"], result=(False, "", "ERROR 1146"))
        self.assertEqual(code, 2)
        self.assertIn("MySQL 执行失败", out)
        self.assertIn("ERROR 1146", out)

    def test_missing_arguments_prints_usage(self):
        code, out, run = self.run_entry(["query"])
        self.assertEqual(code, 2)
        self.assertIn("用法:", out)
        self.assertIn("python3 queryAndUpdate_sql.py query", out)
        self.assertIn("参数不足", out)
        self.assert_no_subprocess(run)

    def test_update_requires_three_arguments(self):
        code, out, run = self.run_entry(["update", "SW"])
        self.assertEqual(code, 2)
        self.assertIn("update 操作需要 3 个参数", out)
        self.assert_no_subprocess(run)

    def test_unknown_action(self):
        code, out, run = self.run_entry(["drop", "SW"])
        self.assertEqual(code, 2)
        self.assertIn("未知操作: drop", out)
        self.assert_no_subprocess(run)

    def test_run_mysql_raises_query_error(self):
        with mock.patch.object(Q, "_config", _cfg()):
            with mock.patch(
                "modules.sql.param_core.run_command", return_value=(False, "", "denied")
            ):
                with self.assertRaises(MySQLQueryError):
                    Q.run_mysql("SELECT 1;")


class AnsiQuotesAndEscapeTest(_EntryHarness):
    """危险字符必须在拼 SQL / 启动子进程之前被拒绝。

    ``"`` 在 ANSI_QUOTES 模式下是标识符边界（不是字符串字面量），同样不能
    从值或参数名里进入 SQL；``\\`` 是 MySQL 默认转义符，必须拒绝。
    """

    BAD_VALUES = (
        '1"; DROP TABLE t',
        '2" OR "1"="1',
        "it's",
        "a\\b",
        "1; DROP TABLE t",
        "x--y",
        "x#y",
        "/*x*/",
        "a\nb",
        "a\x00b",
        "a\x7fb",
    )

    def test_bad_values_rejected_before_subprocess(self):
        for value in self.BAD_VALUES:
            with self.subTest(value=value):
                code, out, run = self.run_entry(["update", "SW", value])
                self.assertEqual(code, 2)
                self.assertIn("业务错误", out)
                self.assert_no_subprocess(run)

    def test_overlong_value_rejected(self):
        code, out, run = self.run_entry(["update", "SW", "a" * (param_core.PARAMVALUE_MAX_LEN + 1)])
        self.assertEqual(code, 2)
        self.assertIn("超长", out)
        self.assert_no_subprocess(run)

    def test_bad_paramname_rejected_before_subprocess(self):
        for name in ("a'b", 'a"b', "a\\b", "a;b", "a b", "a\nb", "中文"):
            with self.subTest(name=name):
                code, out, run = self.run_entry(["query", name])
                self.assertEqual(code, 2)
                self.assertIn("无效的 PARAMNAME", out)
                self.assert_no_subprocess(run)


class ConnectionModeTest(_EntryHarness):
    def test_login_path_mode_does_not_leak_password(self):
        with mock.patch.dict(os.environ, {"MYSQL_PWD": "inherited"}):
            _, _, run = self.run_entry(["query", "SW"])
        env = run.call_args.kwargs["env"]
        self.assertNotIn("MYSQL_PWD", env, "未配置口令时必须清除继承的 MYSQL_PWD")

    def test_explicit_credentials_mode(self):
        cfg = _cfg(MYSQL_PASSWORD="s3cret")
        _, _, run = self.run_entry(["query", "SW"], config=cfg)
        cmd = run.call_args.args[0]
        self.assertEqual(
            cmd[:11],
            [
                "mysql",
                "--default-character-set=utf8mb4",
                "-u",
                "ops",
                "-h",
                "10.0.0.1",
                "-P",
                "3306",
                "-N",
                "-s",
                "-e",
            ],
        )
        self.assertNotIn("--login-path=lp", cmd)
        self.assertIn("WHERE PARAMNAME = 'SW'", cmd[11])
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["MYSQL_PWD"], "s3cret")
        self.assertNotIn("s3cret", " ".join(cmd), "口令不得出现在 argv")


class ProductionEntryUnchangedTest(unittest.TestCase):
    """生产入口连接方式不在本次收敛范围内：SQL 走 stdin、argv 不变。"""

    def test_production_uses_login_path_and_stdin(self):
        from modules.sql.config import LOGIN_PATH

        with mock.patch(
            "modules.sql.param_core.run_command", return_value=(True, "ok\n", "")
        ) as run:
            self.assertEqual(production.run_mysql("SELECT 1;"), "ok\n")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd, ["mysql", "--login-path={}".format(LOGIN_PATH), "-N", "-s"])
        self.assertEqual(run.call_args.kwargs["stdin_data"], "SELECT 1;")
        self.assertEqual(run.call_args.kwargs["timeout"], 60)


if __name__ == "__main__":
    unittest.main(verbosity=2)
