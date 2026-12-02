#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务参数查询/修改：基于 MCI_SA_SYSTEMPARAM 表（生产入口）。

校验、拼 SQL、解析输出、命令流编排统一复用 :mod:`modules.sql.param_core`
（与演练副本 ``modules/sql/yuan/queryAndUpdate_sql.py`` 共用同一份内核）；
本文件只保留**生产入口专属**的两件事：

1. 连接方式：``mysql --login-path=<name>``（口令由 ``~/.mylogin.cnf`` 提供）；
2. 渲染风格：ASCII 表格（复用 ``common.terminal_ui.print_table``）。

需要改表名/分隔符 → 改 ``modules/sql/config.py``（framework.yaml 的
``query_and_update`` 节），不必动本文件。
"""

import os
import sys

from common.terminal_ui import print_table
from common.utils import MySQLQueryError, run_command, safe_main, safe_print
from modules.sql import param_core

# 兼容旧引用（历史代码/测试按模块内私有名取用）
_PARAMVALUE_MAX_LEN = param_core.PARAMVALUE_MAX_LEN
validate_paramname = param_core.validate_paramname
validate_paramvalue = param_core.validate_paramvalue
normalize_paramvalue = param_core.normalize_paramvalue
sql_quote = param_core.sql_quote
sanitize_col = param_core.sanitize_col


def usage() -> None:
    """打印用法（入口名取真实脚本名，避免提示里出现不存在的文件名）。"""
    prog = os.path.basename(sys.argv[0]) or "queryAndUpdate_sql.py"
    for line in param_core.build_usage(prog, json_flag=True):
        safe_print(line)


def run_mysql(sql: str) -> str:
    """执行 SQL 并返回标准输出。

    SQL 经 stdin 管道传入，不再用 ``-e`` 放在 argv：UPDATE 的 PARAMVALUE
    会出现在本机 ``ps`` 的命令行里（同机其他用户可读），与 execute_sql
    链路的 stdin 口径保持一致；``-N -s`` 输出与退出码语义不变。

    不使用 ``--force``：出错必须让 mysql 以非 0 退出，否则 UPDATE 失败会被
    后续 SELECT 掩盖成「执行成功」（评审 P1-1）。
    """
    from modules.sql.config import LOGIN_PATH

    cmd = [
        "mysql",
        "--login-path={}".format(LOGIN_PATH),
        "-N",
        "-s",
    ]
    ok, out, err = run_command(cmd, timeout=60, stdin_data=sql)
    if not ok:
        raise MySQLQueryError("MySQL 执行失败", stdout=out, stderr=err)
    return str(out)


def build_query_sql(paramname: str) -> str:
    """构造查询语句（表名/分隔符来自 ``modules.sql.config``）。"""
    from modules.sql.config import SEP, TABLE

    return param_core.build_query_sql(paramname, table=TABLE, sep=SEP)


def build_update_sql(paramname: str, value_raw: str) -> str:
    """构造更新语句（表名/分隔符来自 ``modules.sql.config``）。"""
    from modules.sql.config import SEP, TABLE

    return param_core.build_update_sql(paramname, value_raw, table=TABLE, sep=SEP)


def parse_rows(out: str):
    """解析 mysql 输出（分隔符来自 ``modules.sql.config``）。"""
    from modules.sql.config import SEP

    return param_core.parse_rows(out, SEP)


def _ops() -> param_core.ParamOps:
    """按当前配置组装命令流（配置为惰性读取，此处取值即最新）。"""
    from modules.sql.config import SEP, TABLE

    return param_core.ParamOps(
        run_sql=run_mysql,
        render=print_table,
        table=TABLE,
        sep=SEP,
        command="query",
        usage=usage,
    )


@safe_main
def main() -> None:
    """入口：解析参数并执行查询/更新。"""
    _ops().run(sys.argv[1:])


if __name__ == "__main__":
    main()


# ============================================================
# cli.py 唯一路由自注册（评审 #2）：import 时注册；
# 脚本模式（python3 xxx.py）运行时由 __main__ guard 跳过
# ============================================================
if __name__ != "__main__":
    from common.entrypoint import register_module_entry

    register_module_entry("sql-query")
