#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务参数查询/修改：基于 MCI_SA_SYSTEMPARAM 表。"""

import re
import sys
from typing import List, Tuple

from common.terminal_ui import display_width
from common.utils import MySQLQueryError, ValidationError, run_command, safe_main, safe_print


def usage() -> None:
    """usage"""
    safe_print("用法:")
    safe_print("  python3 temp.py query  <PARAMNAME>")
    safe_print("  python3 temp.py update <PARAMNAME> <PARAMVALUE>")
    safe_print("示例:")
    safe_print("  python3 temp.py q PHOTO_OUTOCHECK_SWITCH")
    safe_print("  python3 temp.py u PHOTO_OUTOCHECK_SWITCH 2")


def run_mysql(sql: str) -> str:
    """run mysql

    不使用 ``--force``：出错必须让 mysql 以非 0 退出，否则 UPDATE 失败会被
    后续 SELECT 掩盖成「执行成功」（评审 P1-1）。
    """
    from modules.sql.config import LOGIN_PATH
    cmd = [
        "mysql",
        "--login-path={}".format(LOGIN_PATH),
        "-N",
        "-s",
        "-e",
        sql,
    ]
    ok, out, err = run_command(cmd, timeout=60)
    if not ok:
        raise MySQLQueryError("MySQL 执行失败", stdout=out, stderr=err)
    return str(out)


def sql_quote(s: str) -> str:
    r"""sql quote

    反斜杠必须先于单引号转义：MySQL 默认把 ``\`` 当作转义符，
    只翻倍单引号时 ``\'`` 会吃掉收尾引号，令字面量越界（SQL 注入）。
    """
    return "'" + str(s).replace("\\", "\\\\").replace("'", "''") + "'"


# 值校验（评审 P1-1）：出现以下字符直接拒绝，不依赖服务端 sql_mode
#   \  —— MySQL 默认转义符，是字面量越界的入口
#   '  " —— 字面量边界 / 标识符边界
#   ;  —— 多语句分隔符
#   --  #  /*  */ —— 注释起始符
_PARAMVALUE_FORBIDDEN = ("\\", "'", '"', ";", "--", "#", "/*", "*/")
_PARAMVALUE_MAX_LEN = 200


def validate_paramname(paramname: str) -> None:
    """validate paramname"""
    # OCR：^...$ 的 $ 会匹配结尾换行前的位置，"users\n" 能通过白名单、
    # 换行被写进 SQL 字面量。re.fullmatch 严格锚定整个字符串。
    if not re.fullmatch(r"[A-Za-z0-9_-]+", paramname):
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
        # OCR 批次八：不做静默大写化——PARAMVALUE 是用户输入的值，
        # 主机名/路径/混合大小写 ID 是大小写敏感的，悄悄改写后写进库里
        # 的就是另一个值。确需大写的码值由业务方自行输入大写形式。
        return value, "CODE"
    return value, "STR"


def _sanitize_col(col_expr: str, sep_literal: str) -> str:
    """把输出列中出现的分隔符替换成空格，防止数据本身含 SEP 时列错位。

    OCR 批次二十七：值/描述里合法地含 SEP（默认 ``|~|``）时，CONCAT 输出
    会被 parse_rows 拆出超过 3 列——print_table 静默截掉多余单元格，
    JSON 消费方拿到错位数据。写出前统一清洗。
    """
    return "REPLACE({}, {}, ' ')".format(col_expr, sep_literal)


def build_query_sql(paramname: str) -> str:
    """build query sql"""
    from modules.sql.config import SEP, TABLE
    pn = sql_quote(paramname)
    sep_lit = sql_quote(SEP)
    return (
        "SELECT CONCAT({name_col}, '{sep}', {desc_col}, "
        "'{sep}', {value_col}) FROM {table} WHERE PARAMNAME = {pn};".format(
            name_col=_sanitize_col("IFNULL(PARAMNAME, '')", sep_lit),
            desc_col=_sanitize_col("IFNULL(PARAMDESC, '')", sep_lit),
            value_col=_sanitize_col("IFNULL(PARAMVALUE, '')", sep_lit),
            sep=SEP,
            table=TABLE,
            pn=pn,
        )
    )


def build_update_sql(paramname: str, value_raw: str) -> str:
    """build update sql"""
    from modules.sql.config import SEP, TABLE
    value_norm = normalize_paramvalue(value_raw)[0]
    # OCR：PARAMVALUE 是字符串列，纯数字不再发裸字面量——MySQL 隐式
    # 转换把 007 存成 7、超长数字串经 DECIMAL/DOUBLE 丢位（与批次十三
    # yuan 副本口径一致）。IFNULL 包住 CONCAT 各列：任一列为 NULL 时
    # CONCAT 整体返回 NULL，mysql -N -s 打出无分隔符的 "NULL"，行被
    # parse_rows 静默丢弃，已有参数显示成 (无数据)、update 看起来空转。
    val_expr = sql_quote(value_norm)
    pn = sql_quote(paramname)
    sep_lit = sql_quote(SEP)
    return (
        "UPDATE {table} SET PARAMVALUE = {value} WHERE PARAMNAME = {param}; "
        "COMMIT; "
        "SELECT CONCAT({name_col}, '{sep}', {desc_col}, "
        "'{sep}', {value_col}) "
        "FROM {table} WHERE PARAMNAME = {param};"
    ).format(table=TABLE, value=val_expr, param=pn, sep=SEP,
             name_col=_sanitize_col("IFNULL(PARAMNAME, '')", sep_lit),
             desc_col=_sanitize_col("IFNULL(PARAMDESC, '')", sep_lit),
             value_col=_sanitize_col("IFNULL(PARAMVALUE, '')", sep_lit))


def _pad(text: str, width: int) -> str:
    """pad"""
    return str(text + (" " * max(0, width - display_width(text))))


def print_table(rows: List[List[str]], headers: List[str]) -> None:
    """print table"""
    cols = len(headers)
    widths = [display_width(h) for h in headers]

    for row in rows:
        for i in range(cols):
            cell = row[i] if i < len(row) else ""
            widths[i] = max(widths[i], display_width(cell))

    line = "+-" + "-+-".join("-" * w for w in widths) + "-+"
    safe_print(line)
    safe_print("| " + " | ".join(_pad(headers[i], widths[i]) for i in range(cols)) + " |")
    safe_print(line)

    if not rows:
        safe_print("| " + _pad("(无数据)", sum(widths) + (3 * (cols - 1))) + " |")
        safe_print(line)
        return

    for row in rows:
        row = row + [""] * (cols - len(row))
        safe_print("| " + " | ".join(_pad(row[i], widths[i]) for i in range(cols)) + " |")
    safe_print(line)


def parse_rows(out: str) -> List[List[str]]:
    """parse rows"""
    from modules.sql.config import SEP
    rows: List[List[str]] = []
    for line in [x for x in out.splitlines() if x.strip()]:
        if SEP in line:
            rows.append([c.strip() for c in line.split(SEP)])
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
            print_table(rows, headers)
    elif action in ("update", "u"):
        if len(args) != 3:
            usage()
            raise ValidationError("update 操作需要 3 个参数")
        rows = parse_rows(run_mysql(build_update_sql(paramname, args[2])))
        if not rows:
            # OCR：UPDATE 用 -N -s 无输出，尾部 SELECT 空结果是「PARAMNAME
            # 不存在」的唯一信号——空表仍报「更新完成」易被误读为写成功。
            raise ValidationError(
                "更新失败: PARAMNAME [{}] 不存在（UPDATE 后回读无数据）".format(paramname))
        if json_mode:
            fmt.success("更新完成", data={"rows": rows, "headers": headers})
        else:
            print_table(rows, headers)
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
