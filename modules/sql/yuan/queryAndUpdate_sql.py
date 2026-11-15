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

import os
import re
import sys
from typing import Dict, List, Tuple

from common.importer import lazy_module
from common.utils import MySQLQueryError, ValidationError, run_command, safe_main, safe_print

# 配置源：脚本**同目录**的 config.py（而非框架内的 modules.sql.config）。
# 使本脚本可复制到任意演练/灰度目录（如 modules/sql/yuan/）并携带该目录的
# config.py 独立运行；脚本模式下同样可解析（见 AGENTS.md 导入规范）。
_config = lazy_module("config")

# mysql 客户端字符集固定为 utf8mb4，与库表实际字符集一致。
_MYSQL_CHARSET = "utf8mb4"


def usage() -> None:
    """usage"""
    # OCR 批次三十：绑定真实入口名（原先硬编码不存在的 temp.py，照抄示例
    # 会报 No such file or directory），并补充受支持的 --json 旗标。
    prog = os.path.basename(sys.argv[0]) or "queryAndUpdate_sql.py"
    safe_print("用法:")
    safe_print("  python3 {} query  <PARAMNAME> [--json]".format(prog))
    safe_print("  python3 {} update <PARAMNAME> <PARAMVALUE> [--json]".format(prog))
    safe_print("示例:")
    safe_print("  python3 {} q PHOTO_OUTOCHECK_SWITCH".format(prog))
    safe_print("  python3 {} u PHOTO_OUTOCHECK_SWITCH 2".format(prog))


def build_mysql_cmd(sql: str) -> List[str]:
    """构建 mysql 命令行（显式连接参数形式）。

    形如::

        mysql --login-path=<name> --default-character-set=utf8mb4 -N -s -e "<sql>"

    使用显式 ``-u/-h/-P`` 而非用户级 ``--login-path``，避免其他用户
    执行时因 ``~/.mylogin.cnf`` 缺失 login-path 而鉴权失败；
    未配置 ``mysql_password`` 时回退 ``--login-path`` 以保持旧行为。

    ``--login-path`` / ``--default-character-set`` 统一排在前面：
    影响选项文件处理的选项（--login-path）必须位于其他选项之前，否则 MySQL
    会报 ``unknown variable 'login-path=xxx'``。

    ``--default-character-set`` 固定 utf8mb4，避免客户端 locale 为 C/POSIX 时
    退回 latin1 造成中文乱码；``-N -s`` 保留制表符裸输出，供 ``parse_rows``
    按 SEP 解析。

    评审 S3：
    - 移除 ``--force``：出错必须让 mysql 以非 0 退出，否则 UPDATE 失败会被
      后续 SELECT 掩盖成「执行成功」；
    - 口令不再经 ``--password=`` 上 argv（本机任意用户 ``ps`` 可见），
      改由 ``_mysql_env()`` 通过 ``MYSQL_PWD`` 环境变量传递。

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
        ])
    cmd.extend(["-N", "-s", "-e", sql])
    return cmd


def _mysql_env() -> Dict[str, str]:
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
    """run mysql"""
    ok, out, err = run_command(build_mysql_cmd(sql), timeout=60, env=_mysql_env())
    if not ok:
        raise MySQLQueryError("MySQL 执行失败", stdout=out, stderr=err)
    return str(out)


def sql_quote(s: str) -> str:
    r"""sql quote

    反斜杠必须先于单引号转义：MySQL 默认把 ``\`` 当作转义符，
    只翻倍单引号时 ``\'`` 会吃掉收尾引号，令字面量越界（SQL 注入）。
    """
    return "'" + str(s).replace("\\", "\\\\").replace("'", "''") + "'"


# 值校验（评审 S3）：出现以下字符直接拒绝，不依赖服务端 sql_mode
#   \  —— MySQL 默认转义符，是字面量越界的入口
#   '  " —— 字面量边界 / 标识符边界
#   ;  —— 多语句分隔符
#   --  #  /*  */ —— 注释起始符
_PARAMVALUE_FORBIDDEN = ("\\", "'", '"', ";", "--", "#", "/*", "*/")
_PARAMVALUE_MAX_LEN = 200


def validate_paramname(paramname: str) -> None:
    """validate paramname"""
    if not re.match(r"^[A-Za-z0-9_-]+$", paramname):
        raise ValidationError("无效的 PARAMNAME: {}".format(paramname))


def validate_paramvalue(value: str) -> None:
    """校验 PARAMVALUE，拦截可突破字符串字面量的字符。

    Raises:
        ValidationError: 超长、含控制字符或含危险字符
    """
    if len(value) > _PARAMVALUE_MAX_LEN:
        raise ValidationError(
            "PARAMVALUE 超长（{} > {}）".format(len(value), _PARAMVALUE_MAX_LEN))
    for ch in value:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise ValidationError("PARAMVALUE 含控制字符，已拒绝")
    for token in _PARAMVALUE_FORBIDDEN:
        if token in value:
            raise ValidationError(
                "PARAMVALUE 含非法字符 '{}'，已拒绝（如确需写入请联系 DBA）".format(token))


def normalize_paramvalue(value: str) -> Tuple[str, str]:
    """normalize paramvalue"""
    value = value.strip()
    if not value:
        raise ValidationError("PARAMVALUE 不能为空")
    # 三种类型统一先过基础校验（长度/控制字符/危险字符），
    # 避免 NUM/CODE 的正则命中导致长度限制被绕过
    validate_paramvalue(value)
    if re.match(r"^\d+(?:\|\d+)*$", value):
        return value, "NUM"
    if re.match(r"^[A-Za-z0-9]+(?:\|[A-Za-z0-9]+)*$", value):
        return value.upper(), "CODE"
    return value, "STR"


def _sanitize_col(col_expr: str, sep_literal: str) -> str:
    """把输出列中出现的分隔符替换成空格，防止数据本身含 SEP 时列错位。

    OCR 批次三十（与 modules/sql/queryAndUpdate_sql.py 批次二十七同口径）。
    """
    return "REPLACE({}, {}, ' ')".format(col_expr, sep_literal)


def build_query_sql(paramname: str) -> str:
    """build query sql

    OCR 批次三十：CONCAT 任一列为 NULL 时整体返回 NULL，mysql -N -s 打出
    无分隔符的 "NULL"，parse_rows 按「行内无 SEP」丢弃该行，有效记录
    静默变成 (无数据)；值/描述本身含 SEP 时还会拆出多余的列。各列用
    IFNULL 兜底并用 REPLACE 清洗 SEP。
    """
    sep = _config.SEP
    table = _config.TABLE
    pn = sql_quote(paramname)
    sep_lit = sql_quote(sep)
    return (
        "SELECT CONCAT({name_col}, '{sep}', {desc_col}, '{sep}', {value_col}) "
        "FROM {table} WHERE PARAMNAME = {pn};".format(
            name_col=_sanitize_col("IFNULL(PARAMNAME, '')", sep_lit),
            desc_col=_sanitize_col("IFNULL(PARAMDESC, '')", sep_lit),
            value_col=_sanitize_col("IFNULL(PARAMVALUE, '')", sep_lit),
            sep=sep,
            table=table,
            pn=pn,
        )
    )


def build_update_sql(paramname: str, value_raw: str) -> str:
    """build update sql"""
    sep = _config.SEP
    table = _config.TABLE
    value_norm = normalize_paramvalue(value_raw)[0]
    # 评审：PARAMVALUE 是字符串列，纯数字不再发裸字面量——MySQL 会隐式
    # 转换（007 存成 7；超长数字串经 DECIMAL/DOUBLE 丢位）。sql_quote
    # 本身转义安全，无必要为 NUM 特判。
    val_expr = sql_quote(value_norm)
    pn = sql_quote(paramname)
    sep_lit = sql_quote(sep)
    # OCR 批次三十：回读 SELECT 与 build_query_sql 同口径（IFNULL + SEP 清洗）
    return (
        "UPDATE {table} SET PARAMVALUE = {value} WHERE PARAMNAME = {param}; "
        "COMMIT; "
        "SELECT CONCAT({name_col}, '{sep}', {desc_col}, '{sep}', {value_col}) "
        "FROM {table} WHERE PARAMNAME = {param};"
    ).format(table=table, value=val_expr, param=pn, sep=sep,
             name_col=_sanitize_col("IFNULL(PARAMNAME, '')", sep_lit),
             desc_col=_sanitize_col("IFNULL(PARAMDESC, '')", sep_lit),
             value_col=_sanitize_col("IFNULL(PARAMVALUE, '')", sep_lit))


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
        if not rows:
            # 评审：UPDATE 用 -N -s 无输出，尾部 SELECT 空结果是唯一信号
            # ——空说明 PARAMNAME 不存在（typo），JSON 模式不能再报
            # 「更新完成」+ 空行列表、非 JSON 模式打 (无数据) 像查询失败。
            raise ValidationError(
                "更新失败: PARAMNAME [{}] 不存在（UPDATE 后回读无数据）".format(paramname))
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
# 本文件是演练/灰度副本（见文件头），只支持脚本模式独立运行：
#   python modules/sql/yuan/queryAndUpdate_sql.py
# 包模式下**不注册路由**——否则会与 modules/sql/queryAndUpdate_sql.py 的
# "sql-query" 重复注册，且原 module_import 指向父目录模块，属张冠李戴。
# ============================================================
