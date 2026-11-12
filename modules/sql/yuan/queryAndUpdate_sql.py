#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务参数查询/修改：基于 MCI_SA_SYSTEMPARAM 表。

【本次改造】两处：
1. 输出简洁化：ASCII 表格 ``print_table()`` 改为 ``print_switch()``，
   固定三行式（开关名称 / 开关内容 / 当前值），多行时块间空一行。
2. 编码与选项顺序修正：
   - 补 ``--default-character-set=utf8mb4``，避免 LANG=C/POSIX 时 mysql 客户端
     退回 latin1 导致库中中文被转成单字节而乱码；
   - ``--login-path`` 前移到 ``-u/-h/-P`` 之前（MySQL BUG #70856/#94239：
     凡影响选项文件处理的选项（--login-path / --defaults-file 等）必须排在
     其他选项前面，否则报 ``unknown variable 'login-path=xxx'``）。
"""

import re
import sys
from typing import List, Tuple

from common.importer import lazy_module
from common.utils import safe_print, run_command, safe_main, MySQLQueryError, ValidationError

# 配置源：脚本**同目录**的 config.py（而非框架内的 modules.sql.config）。
# 使本脚本可复制到任意演练/灰度目录（如 modules/sql/yuan/）并携带该目录的
# config.py 独立运行；脚本模式下同样可解析（见 AGENTS.md 导入规范）。
_config = lazy_module("config")

# mysql 客户端字符集固定为 utf8mb4，与库表实际字符集一致。
_MYSQL_CHARSET = "utf8mb4"


def usage() -> None:
    """usage"""
    safe_print("用法:")
    safe_print("  python3 temp.py query  <PARAMNAME>")
    safe_print("  python3 temp.py update <PARAMNAME> <PARAMVALUE>")
    safe_print("示例:")
    safe_print("  python3 temp.py q PHOTO_OUTOCHECK_SWITCH")
    safe_print("  python3 temp.py u PHOTO_OUTOCHECK_SWITCH 2")


def build_mysql_cmd(sql: str) -> List[str]:
    """构建 mysql 命令行（显式连接参数形式）。

    形如::

        mysql --login-path=<name> --default-character-set=utf8mb4 --force -N -s -e "<sql>"

    使用显式 ``-u/-h/-P/--password`` 而非用户级 ``--login-path``，避免其他用户
    执行时因 ``~/.mylogin.cnf`` 缺失 login-path 而鉴权失败；
    未配置 ``mysql_password`` 时回退 ``--login-path`` 以保持旧行为。

    ``--login-path`` / ``--default-character-set`` 统一排在 ``--force`` 之前：
    影响选项文件处理的选项（--login-path）必须位于其他选项之前，否则 MySQL
    会报 ``unknown variable 'login-path=xxx'``。

    ``--default-character-set`` 固定 utf8mb4，避免客户端 locale 为 C/POSIX 时
    退回 latin1 造成中文乱码；``-N -s`` 保留制表符裸输出，供 ``parse_rows``
    按 SEP 解析。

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
        cmd.extend([
            "-u", str(_config.MYSQL_USER),
            "-h", str(_config.MYSQL_HOST),
            "-P", str(_config.MYSQL_PORT),
            "--password={}".format(_config.MYSQL_PASSWORD),
        ])
    cmd.extend(["--force", "-N", "-s", "-e", sql])
    return cmd


def run_mysql(sql: str) -> str:
    """run mysql"""
    ok, out, err = run_command(build_mysql_cmd(sql), timeout=60)
    if not ok:
        raise MySQLQueryError("MySQL 执行失败", stdout=out, stderr=err)
    return str(out)


def sql_quote(s: str) -> str:
    """sql quote"""
    return "'" + s.replace("'", "''") + "'"


def validate_paramname(paramname: str) -> None:
    """validate paramname"""
    if not re.match(r"^[A-Za-z0-9_-]+$", paramname):
        raise ValidationError("无效的 PARAMNAME: {}".format(paramname))


def normalize_paramvalue(value: str) -> Tuple[str, str]:
    """normalize paramvalue"""
    value = value.strip()
    if not value:
        raise ValidationError("PARAMVALUE 不能为空")
    if re.match(r"^\d+(?:\|\d+)*$", value):
        return value, "NUM"
    if re.match(r"^[A-Za-z0-9]+(?:\|[A-Za-z0-9]+)*$", value):
        return value.upper(), "CODE"
    return value, "STR"


def build_query_sql(paramname: str) -> str:
    """build query sql"""
    sep = _config.SEP
    table = _config.TABLE
    pn = sql_quote(paramname)
    return "SELECT CONCAT(PARAMNAME, '{}', PARAMDESC, '{}', PARAMVALUE) FROM {} WHERE PARAMNAME = {};".format(
        sep,
        sep,
        table,
        pn,
    )


def build_update_sql(paramname: str, value_raw: str) -> str:
    """build update sql"""
    sep = _config.SEP
    table = _config.TABLE
    value_norm, kind = normalize_paramvalue(value_raw)
    val_expr = value_norm if kind == "NUM" and ("|" not in value_norm) else sql_quote(value_norm)
    pn = sql_quote(paramname)
    return (
        "UPDATE {table} SET PARAMVALUE = {value} WHERE PARAMNAME = {param}; "
        "COMMIT; "
        "SELECT CONCAT(PARAMNAME, '{sep}', PARAMDESC, '{sep}', PARAMVALUE) "
        "FROM {table} WHERE PARAMNAME = {param};"
    ).format(table=table, value=val_expr, param=pn, sep=sep)


def print_switch(rows: List[List[str]]) -> None:
    """按「开关」语义输出查询/更新结果（简洁三行式）。

    每个开关固定输出三行::

        开关名称：<PARAMNAME>
        开关内容：<PARAMDESC>
        当前值：<PARAMVALUE>

    多个开关之间空一行；无数据时输出 ``(无数据)``。

    Args:
        rows: ``parse_rows`` 解析出的行列表，每行为
            ``[PARAMNAME, PARAMDESC, PARAMVALUE]``
    """
    if not rows:
        safe_print("(无数据)")
        return

    blocks = []
    for row in rows:
        cells = list(row) + [""] * (3 - len(row))
        blocks.append("\n".join((
            "开关名称：{}".format(cells[0]),
            "开关内容：{}".format(cells[1]),
            "当前值：{}".format(cells[2]),
        )))
    safe_print("\n\n".join(blocks))


def parse_rows(out: str) -> List[List[str]]:
    """parse rows"""
    sep = _config.SEP
    rows: List[List[str]] = []
    for line in [x for x in out.splitlines() if x.strip()]:
        if sep in line:
            rows.append([c.strip() for c in line.split(sep)])
    return rows


@safe_main
def main() -> None:
    """main"""
    from common.output import create_formatter

    json_mode = "--json" in sys.argv
    args = [a for a in sys.argv[1:] if a != "--json"]
    fmt = create_formatter(json_mode=json_mode, command="query")

    if len(args) < 2:
        usage()
        raise ValidationError("参数不足")

    action = args[0].strip().lower()
    paramname = args[1].strip()

    validate_paramname(paramname)
    headers = ["PARAMNAME", "PARAMDESC", "PARAMVALUE"]

    if action in ("query", "q"):
        rows = parse_rows(run_mysql(build_query_sql(paramname)))
        if json_mode:
            fmt.success("查询完成", data={"rows": rows, "headers": headers})
        else:
            print_switch(rows)
    elif action in ("update", "u"):
        if len(args) != 3:
            usage()
            raise ValidationError("update 操作需要 3 个参数")
        rows = parse_rows(run_mysql(build_update_sql(paramname, args[2])))
        if json_mode:
            fmt.success("更新完成", data={"rows": rows, "headers": headers})
        else:
            print_switch(rows)
    else:
        raise ValidationError("未知操作: {}".format(action))

    fmt.output_result()


if __name__ == "__main__":
    main()


# ============================================================
# cli.py 唯一路由自注册（评审 #2）：import 时注册；
# 脚本模式（python3 xxx.py）运行时由 __main__ guard 跳过
# ============================================================
if __name__ != "__main__":
    from common.entrypoint import register_module_entry
    register_module_entry(
        command="sql-query",
        module_import="modules.sql.queryAndUpdate_sql",
    aliases=["query"],
        help_text="业务参数查询/修改",
    )
