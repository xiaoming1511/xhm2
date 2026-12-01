#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ch_commands.py - 常用 ClickHouse 查询：命令定义、参数解析与校验。

本模块只负责「命令行 token -> 结构化 QueryRequest」的转换与校验，
不连接数据库、不打印结果，便于单独测试。

支持的命令（命令名大小写不敏感）::

    nycx 5min
    nycx <接口名称> <开始时间> <结束时间>
    nyshowerror <接口名称> <开始时间> <结束时间>

时间主用紧凑写法 ``YYYYMMDDHHMM``（如 ``202611231400``，无分隔符、无需引号），
同时兼容 ``YYYYMMDD``（按 00:00 起算）、``YYYYMMDDHHMMSS``，以及旧的
``YYYY-MM-DD`` / ``YYYY-MM-DD HH:MM[:SS]``（分隔符空格或 ``T``）——旧格式
带空格时会被拆成多个 token，解析时会把「第一个时间之前的内容」整体作为接口名称。

写进 SQL 的时间格式由 ``framework.yaml -> ch_query.sql_time_format`` 控制，
默认 ``%Y-%m-%d %H:%M:%S``（``2026-11-23 14:00:00``，与日志表时间列同形，
模板里可直接 ``WHERE 时间列 >= '{{start_time}}'``）；需要紧凑参数时改成
``%Y%m%d%H%M``。命令行输入始终接受上面的紧凑写法。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from common.framework_config import get as get_config
from common.utils import ValidationError

# ============================================================
# 常量
# ============================================================

#: 「nycx 5min」固定查询最近 5 分钟
RECENT_MINUTES = 5

#: 接口名称最大长度（防御性上限，避免把超长串塞进 SQL）
MAX_INTERFACE_LEN = 128

#: 时间表达式（两种写法都认，都要求两侧不再接数字，避免把长数字串截一半）：
#:   1) 紧凑：YYYYMMDD / YYYYMMDDHHMM / YYYYMMDDHHMMSS
#:   2) 带分隔符：YYYY-MM-DD [ HH:MM[:SS] ]（分隔符空格或 T）
TIME_PATTERN = re.compile(
    r"(?<!\d)\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?(?!\d)"
    r"|(?<!\d)(?:\d{14}|\d{12}|\d{8})(?!\d)"
)

#: 接口名称允许的字符：字母/数字/下划线/中划线/点/斜杠/冒号/星号
#: （``\w`` 在 Python 中已包含中文，兼容中文接口名）
_INTERFACE_PATTERN = re.compile(r"^[\w\-./:*]+$")

#: 旧格式输入（紧凑格式按长度单独解析）
_INPUT_TIME_FORMATS: Tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
)

#: 紧凑格式：位数 -> 解析模板
_COMPACT_TIME_FORMATS: Dict[int, str] = {
    8: "%Y%m%d",
    12: "%Y%m%d%H%M",
    14: "%Y%m%d%H%M%S",
}

#: 写进 SQL 的时间格式默认值（可被 ch_query.sql_time_format 覆盖）
#: 默认用标准写法：日志表的时间列多为 "2026-11-23 10:00:00"——字符串列直接
#: 按字典序比较即可，DateTime 列也能自动转换，模板里写
#: WHERE 时间列 >= '{{start_time}}' 就行。需要紧凑参数时改成 "%Y%m%d%H%M"。
DEFAULT_SQL_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


# ============================================================
# 命令/模板定义（新增查询项时在这里加一条 Variant + 对应 .sql 模板）
# ============================================================

@dataclass(frozen=True)
class Variant:
    """一个可执行查询项的静态定义。"""

    vid: str                       # 唯一标识（同时用于结果/JSON 输出）
    command: str                   # 命令名
    usage: str                     # 用法串
    summary: str                   # 一行说明
    template: str                  # SQL 模板文件名（menus/ch_query/sql/ 下）
    params: Tuple[str, ...]        # 模板必须提供的参数（limit 单独由执行层注入）
    #: 非空表示「最近 N 分钟」类查询，摘要里按「最近 N 分钟」描述（不用写死 vid）
    recent_minutes: Optional[int] = None


VARIANTS: Tuple[Variant, ...] = (
    Variant(
        vid="nycx_5min",
        command="nycx",
        usage="nycx 5min",
        summary="查询近五分钟库表数据",
        template="nycx_5min.sql",
        params=("start_time", "end_time"),
        recent_minutes=RECENT_MINUTES,
    ),
    Variant(
        vid="nycx_range",
        command="nycx",
        usage="nycx <接口名称> <开始时间> <结束时间>",
        summary="查询指定接口在指定时间范围内的调用情况",
        template="nycx_interface_range.sql",
        params=("interface", "start_time", "end_time"),
    ),
    Variant(
        vid="nyshowerror_range",
        command="nyshowerror",
        usage="nyshowerror <接口名称> <开始时间> <结束时间>",
        summary="查询指定接口在指定时间范围内的失败原因",
        template="nyshowerror_interface_range.sql",
        params=("interface", "start_time", "end_time"),
    ),
)

VARIANTS_BY_ID: Dict[str, Variant] = {item.vid: item for item in VARIANTS}


@dataclass
class QueryRequest:
    """一次解析完成的查询请求（尚未渲染 SQL、尚未执行）。"""

    vid: str
    command: str
    title: str
    params: Dict[str, str]
    warnings: List[str] = field(default_factory=list)

    @property
    def variant(self) -> Variant:
        """返回该请求对应的命令定义。"""
        return VARIANTS_BY_ID[self.vid]

    @property
    def template(self) -> str:
        """返回该请求使用的 SQL 模板文件名。"""
        return self.variant.template

    def describe(self) -> str:
        """生成人读摘要（用于执行前后展示）。"""
        start = self.params.get("start_time", "-")
        end = self.params.get("end_time", "-")
        if self.variant.recent_minutes:
            return "{}（最近 {} 分钟：{} ~ {}）".format(
                self.variant.usage, self.variant.recent_minutes, start, end)
        return "{} {}（{} ~ {}）".format(
            self.command, self.params.get("interface", "-"), start, end)


def usage_text() -> str:
    """命令用法说明（帮助菜单与参数错误提示共用）。"""
    lines = ["用法："]
    for item in VARIANTS:
        lines.append("  {}    {}".format(item.usage.ljust(46), item.summary))
    lines.append("")
    lines.append("时间格式：202611231400（YYYYMMDDHHMM，无分隔符、无需引号）")
    lines.append("          也接受 20261123（按 00:00）、20261123140000（秒级）")
    lines.append("示例：nycx 5min")
    lines.append("      nycx /carry/reApply 202611231000 202611231100")
    lines.append("      nyshowerror /carry/reApply 202611231000 202611231100")
    return "\n".join(lines)


# ============================================================
# 配置读取（全部带默认值，缺配置也能用）
# ============================================================

def _int_setting(key: str, default: int, minimum: int = 0) -> int:
    """读取整数配置项，非法值回退默认（菜单场景不应因配置 typo 中断）。"""
    try:
        value = int(get_config("ch_query", key, default))
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


# ============================================================
# 解析与校验
# ============================================================

def sql_time_format() -> str:
    """写进 SQL 的时间格式（strftime），默认 ``%Y%m%d%H%M``。"""
    value = str(get_config("ch_query", "sql_time_format",
                           DEFAULT_SQL_TIME_FORMAT) or "").strip()
    return value or DEFAULT_SQL_TIME_FORMAT


def _parse_time(raw: str, label: str) -> datetime:
    """解析时间文本，失败时抛 ValidationError（带可读提示）。"""
    text = raw.strip().replace("T", " ")
    for fmt in _INPUT_TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    # 紧凑写法：按位数区分精度（8=日 / 12=分 / 14=秒）
    if text.isdigit() and len(text) in _COMPACT_TIME_FORMATS:
        try:
            return datetime.strptime(text, _COMPACT_TIME_FORMATS[len(text)])
        except ValueError:
            pass
    raise ValidationError(
        "{} 无法识别：{}（支持 202611231400、20261123、20261123140000，"
        "也兼容 2026-11-23 14:00 / 2026-11-23）".format(label, raw.strip()))


def _format_time(value: datetime) -> str:
    """把时间格式化为写入 SQL 的字符串（格式见 ch_query.sql_time_format）。"""
    return value.strftime(sql_time_format())


def _validate_range(start: datetime, end: datetime,
                    now: Optional[datetime] = None) -> List[str]:
    """校验时间范围，返回不影响执行的告警列表。

    Raises:
        ValidationError: 结束时间不晚于开始时间，或范围超过配置上限
    """
    if end <= start:
        raise ValidationError(
            "结束时间必须晚于开始时间（{} -> {}）".format(
                _format_time(start), _format_time(end)))

    max_hours = _int_setting("max_range_hours", 24)
    span_hours = (end - start).total_seconds() / 3600.0
    if max_hours > 0 and span_hours > max_hours:
        raise ValidationError(
            "时间范围 {:.1f} 小时超过上限 {} 小时（可调整 framework.yaml "
            "ch_query.max_range_hours）".format(span_hours, max_hours))

    warnings: List[str] = []
    current = now or datetime.now()
    if start > current:
        warnings.append("开始时间晚于当前时间 {}，该时段可能还没有数据".format(
            _format_time(current)))
    elif end > current:
        warnings.append("结束时间晚于当前时间，未来时段不会产生数据")
    return warnings


def _validate_interface(interface: str, usage: str) -> str:
    """校验接口名称（同时承担 SQL 注入防护：非法字符直接拒绝）。"""
    if not interface:
        raise ValidationError("缺少接口名称。用法：{}".format(usage))
    if len(interface) > MAX_INTERFACE_LEN:
        raise ValidationError(
            "接口名称过长（{} 字符，上限 {}）".format(len(interface), MAX_INTERFACE_LEN))
    if not _INTERFACE_PATTERN.match(interface):
        raise ValidationError(
            "接口名称包含非法字符：{}（仅允许字母、数字、下划线、中划线、"
            "点、斜杠、冒号、星号）".format(interface))
    return interface


def _build_recent(now: Optional[datetime] = None) -> QueryRequest:
    """构造「近五分钟」请求：时间窗口在执行前按当前时刻计算。"""
    end = (now or datetime.now()).replace(microsecond=0)
    start = end - timedelta(minutes=RECENT_MINUTES)
    variant = VARIANTS_BY_ID["nycx_5min"]
    return QueryRequest(
        vid=variant.vid,
        command=variant.command,
        title=variant.summary,
        params={
            "start_time": _format_time(start),
            "end_time": _format_time(end),
            "minutes": str(RECENT_MINUTES),
        },
    )


def _split_interface_and_range(variant: Variant, tokens: Sequence[str],
                               now: Optional[datetime]) -> QueryRequest:
    """把「接口 + 两个时间」的 token 序列解析成请求。"""
    text = " ".join(tokens).strip()
    matches = list(TIME_PATTERN.finditer(text))
    if len(matches) < 2:
        raise ValidationError(
            "参数不足：需要「接口名称 + 开始时间 + 结束时间」。用法：{}".format(
                variant.usage))
    if len(matches) > 2:
        raise ValidationError(
            "识别到 {} 处时间，但只支持「开始时间 + 结束时间」两处；"
            "请检查接口名称或时间范围。用法：{}".format(len(matches), variant.usage))

    interface = text[:matches[0].start()].strip()
    between = text[matches[0].end():matches[1].start()].strip()
    tail = text[matches[1].end():].strip()
    if between:
        raise ValidationError(
            "开始时间与结束时间之间存在无法识别的内容：{}".format(between))
    if tail:
        raise ValidationError("结束时间之后存在多余参数：{}".format(tail))

    interface = _validate_interface(interface, variant.usage)
    start = _parse_time(matches[0].group(0), "开始时间")
    end = _parse_time(matches[1].group(0), "结束时间")
    warnings = _validate_range(start, end, now=now)

    return QueryRequest(
        vid=variant.vid,
        command=variant.command,
        title=variant.summary,
        params={
            "interface": interface,
            "start_time": _format_time(start),
            "end_time": _format_time(end),
        },
        warnings=warnings,
    )


def _parse_nycx(rest: Sequence[str], now: Optional[datetime]) -> QueryRequest:
    """解析 nycx 命令（两种形态：5min / 接口+时间范围）。"""
    if not rest:
        raise ValidationError(
            "nycx 缺少参数。用法：\n  nycx 5min\n  {}".format(
                VARIANTS_BY_ID["nycx_range"].usage))
    if len(rest) == 1 and rest[0].strip().lower() in ("5min", "5m", "5"):
        return _build_recent(now)
    return _split_interface_and_range(VARIANTS_BY_ID["nycx_range"], rest, now)


def _parse_nyshowerror(rest: Sequence[str], now: Optional[datetime]) -> QueryRequest:
    """解析 nyshowerror 命令（接口 + 时间范围）。"""
    if not rest:
        raise ValidationError(
            "nyshowerror 缺少参数。用法：{}".format(
                VARIANTS_BY_ID["nyshowerror_range"].usage))
    return _split_interface_and_range(
        VARIANTS_BY_ID["nyshowerror_range"], rest, now)


def parse_command(argv: Sequence[str],
                  now: Optional[datetime] = None) -> QueryRequest:
    """把命令 token 序列解析为 QueryRequest。

    Args:
        argv: 命令 token（不含程序名），如 ``["nycx", "5min"]``；
            已是 ``shlex.split`` 之后的结果
        now: 注入当前时间（测试用，默认取 ``datetime.now()``）

    Returns:
        QueryRequest

    Raises:
        ValidationError: 命令未知、参数缺失或校验不通过
    """
    tokens = [str(token).strip() for token in argv if str(token).strip()]
    if not tokens:
        raise ValidationError("未输入命令。\n{}".format(usage_text()))

    name = tokens[0].lower()
    rest = tokens[1:]
    parser = get_command_parser(name)
    if parser is None:
        raise ValidationError("未知命令：{}。\n{}".format(name, usage_text()))
    return parser(rest, now)


# ============================================================
# 命令解析器登记表（新增查询命令不必改 parse_command）
# ============================================================

#: 一个命令名的解析器：``(除命令名外的 token, now) -> QueryRequest``
CommandParser = Callable[[Sequence[str], Optional[datetime]], QueryRequest]

#: 命令名（小写）→ 解析器
_COMMAND_PARSERS: Dict[str, CommandParser] = {}


def register_command_parser(name: str, parser: CommandParser, *,
                            replace: bool = False) -> CommandParser:
    """登记一个命令名的解析器。

    Args:
        name: 命令名（大小写不敏感，内部统一小写）
        parser: ``parser(rest, now)``，负责校验参数并返回 QueryRequest
        replace: 已有同名登记时是否覆盖（默认报错）

    Raises:
        ValueError: 命令名为空或重复登记
        TypeError: ``parser`` 不是可调用对象
    """
    key = str(name or "").strip().lower()
    if not key:
        raise ValueError("命令名不能为空")
    if not callable(parser):
        raise TypeError("命令解析器必须可调用，收到 {!r}".format(parser))
    if key in _COMMAND_PARSERS and not replace:
        raise ValueError("命令 {!r} 已登记解析器，如需覆盖请传 replace=True".format(key))
    _COMMAND_PARSERS[key] = parser
    return parser


def get_command_parser(name: str) -> Optional[CommandParser]:
    """取命令名对应的解析器；未登记返回 None（由调用方决定报错文案）。"""
    return _COMMAND_PARSERS.get(str(name or "").strip().lower())


def available_commands() -> List[str]:
    """已登记的查询命令名（排好序，供帮助/补全使用）。"""
    return sorted(_COMMAND_PARSERS)


register_command_parser("nycx", _parse_nycx)
register_command_parser("nyshowerror", _parse_nyshowerror)
