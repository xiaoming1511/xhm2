#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务参数查询/修改：演练/灰度副本（显式连接参数 + 三行式输出）。

与生产入口 ``modules/sql/queryAndUpdate_sql.py`` 共用同一份内核
:mod:`modules.sql.param_core`（校验 / 拼 SQL / 解析 / 编排），二者只在这两点
不同，改动也就只可能落在这些差异上：

1. **连接方式**：本副本用 ``-u/-h/-P`` + ``MYSQL_PWD`` 环境变量传口令，并用
   ``--default-character-set=utf8mb4`` 固定客户端字符集：避免其他用户执行时因
   ``~/.mylogin.cnf`` 缺失 login-path 而鉴权失败；LANG=C/POSIX 下客户端退回
   latin1 导致库中中文被转成单字节而乱码。
2. **渲染风格**：固定三行式（开关名称 / 开关内容 / 当前值），多行时块间空行。

选项顺序：``--login-path`` / ``--default-character-set`` 这类影响选项文件
处理的选项必须排在 ``-u/-h/-P`` 之前，否则 MySQL 报
``unknown variable 'login-path=xxx'``（BUG #70856/#94239）。

.. warning::
   本文件是**演练/灰度副本**，仍被外部 cron 直接执行。修改
   :mod:`modules.sql.param_core`（两侧共用内核）或本文件的连接/渲染分支时，
   必须同时验证生产入口 ``modules/sql/queryAndUpdate_sql.py``——两份入口
   只在文件头列出的连接方式与渲染风格上允许不同，其余行为必须一致。
"""

from __future__ import annotations

import os
import sys

from common.importer import lazy_module
from common.utils import safe_main, safe_print
from modules.sql import param_core

# 配置源：脚本**同目录**的 config.py（而非框架内的 modules.sql.config）。
# 使本脚本可复制到任意演练/灰度目录并携带该目录的 config.py 独立运行。
_config = lazy_module("config")

# mysql 客户端字符集固定为 utf8mb4，与库表实际字符集一致。
_MYSQL_CHARSET = "utf8mb4"

# 兼容旧引用（历史代码/测试按模块内私有名取用）
_PARAMVALUE_MAX_LEN = param_core.PARAMVALUE_MAX_LEN
validate_paramname = param_core.validate_paramname
validate_paramvalue = param_core.validate_paramvalue
sql_quote = param_core.sql_quote
sanitize_col = param_core.sanitize_col


def normalize_paramvalue(value: str):
    """规整并判定 PARAMVALUE 类型（副本沿用「CODE 大写」的历史口径）。"""
    return param_core.normalize_paramvalue(value, uppercase_codes=True)


def usage() -> None:
    """打印用法（入口名取真实脚本名，避免提示里出现不存在的文件名）。"""
    prog = os.path.basename(sys.argv[0]) or "queryAndUpdate_sql.py"
    for line in param_core.build_usage(prog, json_flag=True):
        safe_print(line)


def build_mysql_cmd(sql: str) -> list[str]:
    """构建 mysql 命令行（显式连接参数形式）。

    形如::

        mysql [--login-path=<name>] --default-character-set=utf8mb4 -N -s -e "<sql>"

    未配置 ``mysql_password`` 时回退 ``--login-path`` 以保持旧行为；配置了口令
    则改用 ``-u/-h/-P``，口令经 :func:`_mysql_env` 走 ``MYSQL_PWD``。

    Args:
        sql: 待执行的 SQL 语句

    Returns:
        可直接交给 subprocess 的 argv 列表
    """
    cmd = ["mysql"]
    if not _config.MYSQL_PASSWORD:
        cmd.append("--login-path={}".format(_config.LOGIN_PATH))
    cmd.append("--default-character-set={}".format(_MYSQL_CHARSET))
    if _config.MYSQL_PASSWORD:
        cmd.extend(
            [
                "-u",
                str(_config.MYSQL_USER),
                "-h",
                str(_config.MYSQL_HOST),
                "-P",
                str(_config.MYSQL_PORT),
            ]
        )
    cmd.extend(["-N", "-s", "-e", sql])
    return cmd


def _mysql_env() -> dict[str, str]:
    """构造子进程环境：口令经 MYSQL_PWD 传递，避免出现在进程命令行里。

    评审 S3：``--password=xxx`` 会出现在 ``ps``/``/proc/<pid>/cmdline``，
    本机任何用户都能读到；``MYSQL_PWD`` 只有同用户（或 root）可读。
    """
    env = dict(os.environ)
    password = _config.MYSQL_PASSWORD
    if password:
        env["MYSQL_PWD"] = str(password)
    else:
        env.pop("MYSQL_PWD", None)
    return env


def run_mysql(sql: str) -> str:
    """执行 SQL 并返回标准输出。"""
    return param_core.run_sql_command(build_mysql_cmd(sql), timeout=60, env=_mysql_env())


def build_query_sql(paramname: str) -> str:
    """构造查询语句（表名/分隔符来自同目录 ``config.py``）。"""
    return param_core.build_query_sql(paramname, table=_config.TABLE, sep=_config.SEP)


def build_update_sql(paramname: str, value_raw: str) -> str:
    """构造更新语句（副本口径：CODE 类型大写）。"""
    return param_core.build_update_sql(
        paramname, value_raw, table=_config.TABLE, sep=_config.SEP, uppercase_codes=True
    )


def parse_rows(out: str) -> list[list[str]]:
    """解析 mysql 输出。"""
    return param_core.parse_rows(out, _config.SEP)


def print_switch(rows: list[list[str]], headers: list[str] | None = None) -> None:
    """按「开关」语义输出查询/更新结果（简洁三行式）。

    ``headers`` 由 :class:`param_core.ParamOps` 按 ``render(rows, headers)``
    契约传入，本渲染风格不使用列名，保留参数以匹配回调签名。
    """
    safe_print(param_core.format_switch(rows))


def _ops() -> param_core.ParamOps:
    """按当前配置组装命令流（配置为惰性读取，此处取值即最新）。"""
    return param_core.ParamOps(
        run_sql=run_mysql,
        render=print_switch,
        table=_config.TABLE,
        sep=_config.SEP,
        command="query",
        uppercase_codes=True,
        usage=usage,
    )


@safe_main
def main() -> None:
    """入口：解析参数并执行查询/更新。"""
    _ops().run(sys.argv[1:])


if __name__ == "__main__":
    main()


# ============================================================
# 本文件是演练/灰度副本（见文件头），只支持脚本模式独立运行：
#   python modules/sql/yuan/queryAndUpdate_sql.py
# 包模式下**不注册路由**——否则会与 modules/sql/queryAndUpdate_sql.py 的
# "sql-query" 重复注册，且原 module_import 指向父目录模块，属张冠李戴。
# ============================================================
