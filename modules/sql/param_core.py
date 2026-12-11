#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务参数（MCI_SA_SYSTEMPARAM）读写内核：与连接方式、配置来源无关的纯逻辑。

两个入口共用本模块，只保留各自的「连接方式 / 配置来源 / 渲染风格」：

- ``modules/sql/queryAndUpdate_sql.py``：生产入口（``--login-path`` 连接、表格输出）
- ``modules/sql/yuan/queryAndUpdate_sql.py``：演练副本（显式 ``-u/-h/-P``、三行式输出）

分层约定（后续扩展只需要改对应一层，不必动另一层）：

- **本模块**：校验、拼 SQL、解析输出、参数流编排（:class:`ParamOps`）。
- **入口模块**：命令行构建（:func:`run_mysql`）、配置来源（``config.py``）、
  渲染函数（表格 / 三行式）。

新增一条同类业务命令时，直接复用 :class:`ParamOps` 并只提供
``run_sql`` + ``render`` 两个可调用对象即可。
"""

from __future__ import annotations

import os
import re
import sys
from typing import Callable, Sequence

from common.utils import MySQLQueryError, ValidationError, run_command, safe_print

# 传给 mysql 客户端的列顺序，render 与 JSON 消费方共用
PARAM_COLUMNS = ["PARAMNAME", "PARAMDESC", "PARAMVALUE"]

# 值校验（不依赖服务端 sql_mode）：出现以下字符直接拒绝
#   \  —— MySQL 默认转义符，是字面量越界的入口
#   '  " —— 字面量边界 / 标识符边界
#   ;  —— 多语句分隔符
#   --  #  /*  */ —— 注释起始符
PARAMVALUE_FORBIDDEN = ("\\", "'", '"', ";", "--", "#", "/*", "*/")
PARAMVALUE_MAX_LEN = 200

# 兼容旧名（历史代码/测试按 ``_PARAMVALUE_MAX_LEN`` 引用）
_PARAMVALUE_MAX_LEN = PARAMVALUE_MAX_LEN


def sql_quote(s: str) -> str:
    r"""把值包成 SQL 字符串字面量。

    反斜杠必须先于单引号转义：MySQL 默认把 ``\`` 当作转义符，只翻倍单引号时
    ``\'`` 会吃掉收尾引号，令字面量越界（SQL 注入）。

    Args:
        s: 原始值

    Returns:
        形如 ``'value'`` 的安全字面量
    """
    return "'" + str(s).replace("\\", "\\\\").replace("'", "''") + "'"


def validate_paramname(paramname: str) -> None:
    """校验 PARAMNAME（只允许字母数字下划线连字符）。

    Raises:
        ValidationError: 名称不在白名单字符集内
    """
    # ``^...$`` 的 ``$`` 会匹配结尾换行前的位置，"users\\n" 能通过白名单、
    # 换行被写进 SQL 字面量。re.fullmatch 严格锚定整个字符串。
    if not re.fullmatch(r"[A-Za-z0-9_-]+", paramname):
        raise ValidationError("无效的 PARAMNAME: {}".format(paramname))


def validate_paramvalue(value: str, *, max_len: int = PARAMVALUE_MAX_LEN) -> None:
    """校验 PARAMVALUE，拦截可突破字符串字面量的字符。

    Args:
        value: 待写入的值
        max_len: 长度上限（不同业务表可按需放宽/收紧）

    Raises:
        ValidationError: 超长、含控制字符或含危险字符
    """
    if len(value) > max_len:
        raise ValidationError("PARAMVALUE 超长（{} > {}）".format(len(value), max_len))
    for ch in value:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise ValidationError("PARAMVALUE 含控制字符，已拒绝")
    for token in PARAMVALUE_FORBIDDEN:
        if token in value:
            raise ValidationError(
                "PARAMVALUE 含非法字符 '{}'，已拒绝（如确需写入请联系 DBA）".format(token)
            )


def normalize_paramvalue(value: str, *, uppercase_codes: bool = False) -> tuple[str, str]:
    """规整 PARAMVALUE 并判定类型（NUM / CODE / STR）。

    Args:
        value: 用户输入的值
        uppercase_codes: ``CODE`` 类型是否静默大写。生产入口保持 ``False``
            （值大小写敏感，见 OCR 批次八）；演练副本历史上是 ``True``，由
            入口层显式传入以保持既有行为。

    Returns:
        (规整后的值, 类型)
    """
    value = value.strip()
    if not value:
        raise ValidationError("PARAMVALUE 不能为空")
    # 三种类型统一先过基础校验（长度/控制字符/危险字符），
    # 避免 NUM/CODE 的正则命中导致长度限制被绕过
    validate_paramvalue(value)
    if re.match(r"^\d+(?:\|\d+)*$", value):
        return value, "NUM"
    if re.match(r"^[A-Za-z0-9]+(?:\|[A-Za-z0-9]+)*$", value):
        # 不做默认大写化：PARAMVALUE 是用户输入的值，主机名/路径/混合大小写
        # ID 都是大小写敏感的，悄悄改写后写进库里就是另一个值。
        return (value.upper() if uppercase_codes else value), "CODE"
    return value, "STR"


def sanitize_col(col_expr: str, sep_literal: str) -> str:
    """把输出列中出现的分隔符替换成空格，防止数据本身含 SEP 时列错位。

    值/描述里合法地含 SEP（默认 ``|~|``）时，CONCAT 输出会被 :func:`parse_rows`
    拆出超过 3 列——渲染层静默截掉多余单元格，JSON 消费方拿到错位数据。
    """
    return "REPLACE({}, {}, ' ')".format(col_expr, sep_literal)


def _select_concat(sep_literal: str) -> str:
    """构造三列 CONCAT 表达式（IFNULL 兜底 + SEP 清洗）。

    CONCAT 任一列为 NULL 时整体返回 NULL，``mysql -N -s`` 打出无分隔符的
    "NULL"，该行会被 :func:`parse_rows` 静默丢弃，有效记录显示成 (无数据)。

    Args:
        sep_literal: 已由 :func:`sql_quote` 包裹好的分隔符字面量；与
            :func:`sanitize_col` 里的 REPLACE 使用同一份转义结果，避免
            未转义的 sep 直接拼进 SQL 字面量。
    """
    return ("CONCAT({name_col}, {sep}, {desc_col}, {sep}, {value_col})").format(
        name_col=sanitize_col("IFNULL(PARAMNAME, '')", sep_literal),
        desc_col=sanitize_col("IFNULL(PARAMDESC, '')", sep_literal),
        value_col=sanitize_col("IFNULL(PARAMVALUE, '')", sep_literal),
        sep=sep_literal,
    )


def run_sql_command(
    cmd: Sequence[str],
    *,
    timeout: int = 60,
    env: dict[str, str] | None = None,
    stdin_data: str | bytes | None = None,
) -> str:
    """执行 mysql 命令并返回标准输出，失败统一抛 :class:`MySQLQueryError`。

    生产入口（stdin 传 SQL）与演练副本（``env`` 传口令）原先各写一遍
    「run_command + 非零即抛」；错误类型与文案收敛到这里，避免两侧分叉。
    """
    ok, out, err = run_command(cmd, timeout=timeout, env=env, stdin_data=stdin_data)
    if not ok:
        raise MySQLQueryError("MySQL 执行失败", stdout=out, stderr=err)
    return str(out)


def build_query_sql(paramname: str, *, table: str, sep: str) -> str:
    """构造查询语句。

    Args:
        paramname: 参数名（本函数不做校验，见 :func:`validate_paramname`）
        table: 目标表名
        sep: 列分隔符（原样进 SQL 字面量）

    Returns:
        单条 SELECT 语句
    """
    return "SELECT {concat} FROM {table} WHERE PARAMNAME = {pn};".format(  # nosec B608 # table 来自受信配置，paramname/sep 经 sql_quote 转义
        concat=_select_concat(sql_quote(sep)),
        table=table,
        pn=sql_quote(paramname),
    )


def build_update_sql(
    paramname: str, value_raw: str, *, table: str, sep: str, uppercase_codes: bool = False
) -> str:
    """构造更新语句（UPDATE + COMMIT + 回读 SELECT）。

    PARAMVALUE 是字符串列，纯数字也不发裸字面量——MySQL 隐式转换会把
    ``007`` 存成 ``7``、超长数字串经 DECIMAL/DOUBLE 丢位；统一走
    :func:`sql_quote`，字面忠实入库。

    Args:
        paramname: 参数名
        value_raw: 待写入的值（内部会先规整/校验）
        table: 目标表名
        sep: 列分隔符
        uppercase_codes: ``CODE`` 类型是否大写（见 :func:`normalize_paramvalue`）

    Returns:
        多语句 SQL（mysql 需 ``--multiquery``/``-e`` 多语句支持）
    """
    value_norm = normalize_paramvalue(value_raw, uppercase_codes=uppercase_codes)[0]
    return (
        "UPDATE {table} SET PARAMVALUE = {value} WHERE PARAMNAME = {param}; "  # nosec B608 # table 来自受信配置，value/param 经校验与 sql_quote 转义
        "COMMIT; "
        "SELECT {concat} FROM {table} WHERE PARAMNAME = {param};"
    ).format(
        table=table,
        value=sql_quote(value_norm),
        param=sql_quote(paramname),
        concat=_select_concat(sql_quote(sep)),
    )


def parse_rows(out: str, sep: str) -> list[list[str]]:
    """把 ``mysql -N -s`` 输出解析成二维表（丢弃空行与不含分隔符的行）。

    Args:
        out: mysql 标准输出
        sep: 列分隔符

    Returns:
        每行为 ``[PARAMNAME, PARAMDESC, PARAMVALUE]``
    """
    rows: list[list[str]] = []
    for line in [x for x in out.splitlines() if x.strip()]:
        if sep in line:
            rows.append([c.strip() for c in line.split(sep)])
    return rows


def format_switch(rows: Sequence[Sequence[str]]) -> str:
    """把结果渲染成「开关」三行式文本块（块间空行）。

    Args:
        rows: :func:`parse_rows` 的结果

    Returns:
        多行文本；无数据时返回 ``"(无数据)"``
    """
    if not rows:
        return "(无数据)"
    blocks = []
    for row in rows:
        cells = list(row) + [""] * (3 - len(row))
        blocks.append(
            "\n".join(
                (
                    "开关名称：{}".format(cells[0]),
                    "开关内容：{}".format(cells[1]),
                    "当前值：{}".format(cells[2]),
                )
            )
        )
    return "\n\n".join(blocks)


class ParamOps:
    """参数查询/更新的命令流编排。

    把「解析 argv → 校验 → 拼 SQL → 执行 → 渲染 → formatter 收尾」串成一条
    固定流水线；入口模块只提供两件事：

    - ``run_sql(sql) -> str``：怎么执行 SQL（连接方式由入口决定）
    - ``render(rows, headers)``：怎么展示结果（表格 / 三行式……）

    Args:
        run_sql: 执行 SQL 并返回标准输出的可调用对象
        render: 结果渲染函数 ``render(rows, headers)``
        table: 目标表名
        sep: 列分隔符
        command: 传给 formatter 的命令名（影响输出前缀）
        uppercase_codes: CODE 类型是否大写
        usage: 参数不足时打印用法的可调用对象
    """

    def __init__(
        self,
        *,
        run_sql: Callable[[str], str],
        render: Callable[[list[list[str]], list[str]], None],
        table: str,
        sep: str,
        command: str = "query",
        uppercase_codes: bool = False,
        usage: Callable[[], None] | None = None,
    ) -> None:
        self._run_sql = run_sql
        self._render = render
        self._table = table
        self._sep = sep
        self._command = command
        self._uppercase_codes = uppercase_codes
        self._usage = usage

    # ---------------------------------------------------------------- 单步
    def build_query_sql(self, paramname: str) -> str:
        """构造查询语句（使用本实例的表名/分隔符）。"""
        return build_query_sql(paramname, table=self._table, sep=self._sep)

    def build_update_sql(self, paramname: str, value: str) -> str:
        """构造更新语句（使用本实例的表名/分隔符/大小写策略）。"""
        return build_update_sql(
            paramname,
            value,
            table=self._table,
            sep=self._sep,
            uppercase_codes=self._uppercase_codes,
        )

    def query(self, paramname: str) -> list[list[str]]:
        """查询单个参数并返回结果行。"""
        validate_paramname(paramname)
        return parse_rows(self._run_sql(self.build_query_sql(paramname)), self._sep)

    def update(self, paramname: str, value: str) -> list[list[str]]:
        """更新单个参数并返回回读结果行（空表示 PARAMNAME 不存在）。"""
        validate_paramname(paramname)
        rows = parse_rows(self._run_sql(self.build_update_sql(paramname, value)), self._sep)
        if not rows:
            # UPDATE 用 -N -s 无输出，尾部 SELECT 空结果是「PARAMNAME 不存在」
            # 的唯一信号——空表仍报「更新完成」易被误读为写成功。
            raise ValidationError(
                "更新失败: PARAMNAME [{}] 不存在（UPDATE 后回读无数据）".format(paramname)
            )
        return rows

    # ---------------------------------------------------------------- 编排
    def run(self, argv: Sequence[str]) -> None:
        """按命令行参数执行一次查询/更新（含 ``--json`` 输出）。"""
        from common.output import create_formatter

        json_mode = "--json" in argv
        args = [a for a in argv if a != "--json"]
        fmt = create_formatter(json_mode=json_mode, command=self._command)

        if len(args) < 2:
            self._print_usage()
            raise ValidationError("参数不足")

        action = args[0].strip().lower()
        paramname = args[1].strip()

        if action in ("query", "q"):
            rows = self.query(paramname)
            if json_mode:
                fmt.success("查询完成", data={"rows": rows, "headers": PARAM_COLUMNS})
            else:
                self._render(rows, PARAM_COLUMNS)
        elif action in ("update", "u"):
            if len(args) != 3:
                self._print_usage()
                raise ValidationError("update 操作需要 3 个参数")
            rows = self.update(paramname, args[2])
            if json_mode:
                fmt.success("更新完成", data={"rows": rows, "headers": PARAM_COLUMNS})
            else:
                self._render(rows, PARAM_COLUMNS)
        else:
            raise ValidationError("未知操作: {}".format(action))

        fmt.output_result()

    def _print_usage(self) -> None:
        if self._usage is not None:
            self._usage()


def build_usage(prog: str, *, json_flag: bool = False) -> list[str]:
    """生成用法提示行（入口模块 ``usage()`` 直接 :func:`print` 即可）。

    Args:
        prog: 真实入口文件名（``os.path.basename(sys.argv[0])``）
        json_flag: 是否提示 ``--json`` 旗标

    Returns:
        待输出的文本行列表
    """
    suffix = " [--json]" if json_flag else ""
    return [
        "用法:",
        "  python3 {0} query  <PARAMNAME>{1}".format(prog, suffix),
        "  python3 {0} update <PARAMNAME> <PARAMVALUE>{1}".format(prog, suffix),
        "示例:",
        "  python3 {0} q PHOTO_OUTOCHECK_SWITCH".format(prog),
        "  python3 {0} u PHOTO_OUTOCHECK_SWITCH 2".format(prog),
    ]


def emit_usage(prog: str | None = None, *, json_flag: bool = False) -> None:
    """打印用法提示（两个入口共用，入口名默认取真实脚本名）。

    Args:
        prog: 入口文件名；``None`` 时取 ``sys.argv[0]`` 的 basename，取不到
            时回退 ``queryAndUpdate_sql.py``
        json_flag: 是否提示 ``--json`` 旗标
    """
    if prog is None:
        prog = os.path.basename(sys.argv[0]) or "queryAndUpdate_sql.py"
    for line in build_usage(prog, json_flag=json_flag):
        safe_print(line)


__all__ = [
    "PARAMVALUE_FORBIDDEN",
    "PARAMVALUE_MAX_LEN",
    "PARAM_COLUMNS",
    "ParamOps",
    "build_query_sql",
    "build_update_sql",
    "build_usage",
    "emit_usage",
    "format_switch",
    "normalize_paramvalue",
    "parse_rows",
    "run_sql_command",
    "sanitize_col",
    "sql_quote",
    "validate_paramname",
    "validate_paramvalue",
]
