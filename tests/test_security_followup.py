# -*- coding: utf-8 -*-
"""SQL/脚本安全遗留项回归测试。

覆盖 PR #1 复核后发现的四个遗留问题：

- ``temp.sh`` 输出路径只拦单引号，反斜杠（ClickHouse 转义）与控制字符仍能
  改变 ``INTO OUTFILE '...'`` 的字面量边界；bak 备份缺少保留策略。
- ``queryAndUpdate_sql.run_mysql`` 仍用 ``mysql -e <sql>``，UPDATE 的
  PARAMVALUE 会出现在本机 ``ps`` 的 argv 里。
- ``param_core._select_concat`` 的 CONCAT 分隔符直接拼未转义的 ``sep``，
  而同一表达式里的 REPLACE 已用 ``sql_quote``。
- ``mysql_charset._probe_db_charset`` 用 ``re.match`` 校验库名，``$`` 会
  放过结尾换行。
"""

import glob
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from unittest import mock

from common.utils import MySQLQueryError
from modules.sql import param_core


class TempShOutputGuardTest(unittest.TestCase):
    """temp.sh 必须拒绝能突破 INTO OUTFILE 字面量边界的输出路径。"""

    SCRIPT_REL = os.path.join("modules", "sql", "execute_sql", "temp.sh")

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="xhm_temp_sh_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # 复制到临时「仓库」布局：脚本按 SCRIPT_DIR/../../.. 推导 XHM_ROOT，
        # bak 备份因此落在临时目录，不会污染工作树。
        self.repo = os.path.join(self.tmp, "repo")
        self.script = os.path.join(self.repo, "modules", "sql", "execute_sql", "temp.sh")
        os.makedirs(os.path.dirname(self.script))
        shutil.copy2(os.path.join(_ROOT, self.SCRIPT_REL), self.script)
        self.fake_client = self._write_fake_client()

    def _write_fake_client(self):
        """假 clickhouse-client：把 INTO OUTFILE 指定的文件追加一行后成功退出。"""
        path = os.path.join(self.tmp, "bin", "clickhouse-client")
        os.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(
                "#!/bin/bash\n"
                'query=""\n'
                'for arg in "$@"; do query="$arg"; done\n'
                "target=$(printf '%s\\n' \"$query\" | "
                "sed -n \"s/.*INTO OUTFILE '\\([^']*\\)'.*/\\1/p\")\n"
                '[ -n "$target" ] && printf \'x\\n\' >> "$target"\n'
                "exit 0\n"
            )
        os.chmod(path, 0o755)
        return path

    def _run(self, output):
        env = dict(os.environ)
        env.update(
            {
                "XHM_CLICKHOUSE_PASSWORD": "test-password",
                "XHM_CH_OUTPUT": output,
                "XHM_CLICKHOUSE_CLIENT": self.fake_client,
            }
        )
        return subprocess.run(
            ["bash", self.script],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )

    def test_rejects_backslash_output_path(self):
        """反斜杠在 ClickHouse 字符串里是转义符，能吃掉收尾引号。"""
        proc = self._run(os.path.join(self.tmp, "out\\dir", "temp.csv"))
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("反斜杠", proc.stderr)

    def test_rejects_control_character_output_path(self):
        """换行/回车会截断 SQL 语句，必须在拼 SQL 前拒绝。"""
        for bad in ("out\ndir.csv", "out\rdir.csv", "out\tdir.csv"):
            with self.subTest(bad=repr(bad)):
                proc = self._run(os.path.join(self.tmp, bad))
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("控制字符", proc.stderr)

    def test_rejects_single_quote_output_path(self):
        """原有单引号拦截不能回退。"""
        proc = self._run(os.path.join(self.tmp, "out'dir", "temp.csv"))
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("单引号", proc.stderr)

    def test_valid_path_writes_and_prunes_old_backups(self):
        """合法路径照常导出；超过 7 天的 bak 被清理，新备份保留。"""
        output = os.path.join(self.tmp, "out", "temp.csv")
        bak_dir = os.path.join(self.repo, "dpzs_data", "bak")
        os.makedirs(bak_dir)
        old_backup = os.path.join(bak_dir, "temp_20000101_000000.csv")
        with open(old_backup, "w", encoding="utf-8") as handle:
            handle.write("old\n")
        old_ts = time.time() - 10 * 86400
        os.utime(old_backup, (old_ts, old_ts))

        proc = self._run(output)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(os.path.exists(output))
        self.assertFalse(os.path.exists(old_backup), "超过 7 天的 bak 应被清理")
        backups = glob.glob(os.path.join(bak_dir, "temp_*.csv"))
        self.assertEqual(len(backups), 1, backups)


class QueryUpdateStdinTest(unittest.TestCase):
    """生产参数入口的 SQL 必须走 stdin，不能出现在进程 argv 里。"""

    def test_sql_passed_via_stdin_not_argv(self):
        from modules.sql import queryAndUpdate_sql as entry

        sql = (
            "UPDATE MCI_SA_SYSTEMPARAM SET PARAMVALUE = 'secret-value' "
            "WHERE PARAMNAME = 'SWITCH'; COMMIT; "
            "SELECT PARAMNAME FROM MCI_SA_SYSTEMPARAM;"
        )
        # 执行/抛错已收敛到 param_core.run_sql_command，patch 实际调用点
        with mock.patch(
            "modules.sql.param_core.run_command", return_value=(True, "ok\n", "")
        ) as run:
            output = entry.run_mysql(sql)

        self.assertEqual(output, "ok\n")
        cmd = run.call_args[0][0]
        self.assertNotIn("-e", cmd)
        self.assertFalse(
            any("secret-value" in str(arg) for arg in cmd), "SQL 不得出现在 argv: {}".format(cmd)
        )
        self.assertFalse(any("UPDATE" in str(arg) for arg in cmd))
        self.assertEqual(run.call_args.kwargs.get("stdin_data"), sql)
        self.assertEqual(run.call_args.kwargs.get("timeout"), 60)

    def test_failure_still_raises(self):
        from modules.sql import queryAndUpdate_sql as entry

        with mock.patch(
            "modules.sql.param_core.run_command", return_value=(False, "", "ERROR 1146")
        ):
            with self.assertRaises(MySQLQueryError):
                entry.run_mysql("SELECT 1;")


class ParamCoreSepQuoteTest(unittest.TestCase):
    """CONCAT/REPLACE 里的分隔符必须是同一份 sql_quote 转义结果。"""

    SEP = "|'|"

    def test_query_sql_quotes_sep_literal(self):
        sql = param_core.build_query_sql("SWITCH", table="T", sep=self.SEP)
        literal = param_core.sql_quote(self.SEP)
        self.assertEqual(literal, "'|''|'")
        self.assertIn("CONCAT(", sql)
        self.assertIn(", {}, ".format(literal), sql)
        self.assertIn("REPLACE(IFNULL(PARAMNAME, ''), {}, ' ')".format(literal), sql)
        # 未转义的原始 sep 直接拼进字面量会得到 '|'|' —— 必须不存在
        self.assertNotIn("'{}'".format(self.SEP), sql)

    def test_update_sql_quotes_sep_literal(self):
        sql = param_core.build_update_sql("SWITCH", "v", table="T", sep=self.SEP)
        literal = param_core.sql_quote(self.SEP)
        self.assertIn(", {}, ".format(literal), sql)
        self.assertNotIn("'{}'".format(self.SEP), sql)


class CharsetProbeDatabaseGuardTest(unittest.TestCase):
    """库名探测必须用 fullmatch，结尾换行不能被拼进探测 SQL。"""

    def test_trailing_newline_database_never_reaches_probe(self):
        from common import mysql_charset

        with (
            mock.patch("common.mysql_client.get_mysql_cmd") as get_cmd,
            mock.patch.object(
                mysql_charset, "_execute_charset_probe", return_value=("utf8mb4", True)
            ),
        ):
            result, ok = mysql_charset._probe_db_charset({"database": "hsh\n"}, "utf8mb4")
        self.assertFalse(ok)
        self.assertEqual(result, "utf8mb4")
        get_cmd.assert_not_called()

    def test_valid_database_still_probes(self):
        from common import mysql_charset

        with (
            mock.patch("common.mysql_client.get_mysql_cmd", return_value="/bin/true"),
            mock.patch.object(
                mysql_charset, "_execute_charset_probe", return_value=("utf8mb4", True)
            ) as probe,
        ):
            result, ok = mysql_charset._probe_db_charset({"database": "hsh"}, "utf8mb4")
        self.assertTrue(ok)
        self.assertEqual(result, "utf8mb4")
        probe.assert_called_once()


if __name__ == "__main__":
    unittest.main()
