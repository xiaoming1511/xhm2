#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DPZS 通用字段采集模式（collect）。

从原 ``dpzs20261015.py`` 原样抽出，采集逻辑零改动，仅把与 ``dpzs.py``
共用的配置读取/主机信息/推送函数改由 ``dpzs_common`` 提供。

[EXTENSION] 通用字段采集模式 —— 与 v1/v2/v3 完全隔离，不触碰
``*_result.txt`` / ``*.csv`` 的解析与 ``_write_format_v1/v2/v3``。

背景：各接口监控输出的字段名、列位置、字段个数都不相同，原逻辑为每个接口
写一套解析代码，新增接口就要改脚本。本模式把「源文件路径 + 列序号 + 指标名」
外置为配置（collect.ini），一个任务段 = 一个接口，新增接口只改配置不改代码。

配置示例（collect.ini）::

    [COLLECT]
    enabled = nk_csv
    filename = {ts}_{task}.tok

    [DEFAULT]
    separator = ,
    prefix = YX*HSH*

    [nk_csv]
    file = /app/data/nk.csv
    key_field = 2
    time_field = 1
    fields = 6:success_rate_table:float2,7:failure_rate_table:float2,4:process_volume_table:int

    [nk_csv:rename]
    odchkorderinfo_echannel = odchkorderinfo

用法::

    python3 dpzs.py --collect                   # 按 enabled 执行（未配置则执行全部任务）
    python3 dpzs.py --collect --profile nk_csv  # 只执行某个任务
    python3 dpzs.py --collect --list-profiles   # 列出所有任务

命令行 ``--src-file`` / ``--fields`` / ... 仍可作临时覆盖，优先级最高。

行格式（每条记录的每个采集字段各占一行）::

    <prefix><key字段值>|<指标名>|<该字段值>|<时间戳>

示例（key 列为接口，采集 4 个字段）::

    YX*HSH*realUsrAreaInfo|success_rate_table|100.00|20261015152000
    YX*HSH*realUsrAreaInfo|failure_rate_table|0.00|20261015152000
    YX*HSH*realUsrAreaInfo|process_volume_table|370|20261015152000
    YX*HSH*realUsrAreaInfo|total_count|370|20261015152000

字段规格 ``"<列序号(1基)>:<指标名>[:<类型>]"``，类型 int / float2 / raw；
采集字段数量不限、可任意增删；key 列与时间列同样可自选。
"""

from __future__ import annotations

import configparser
import datetime
import os
import warnings
from typing import Any, Callable

from common.exceptions import ValidationError
from common.importer import import_sibling
from common.utils import read_text_auto, safe_print

# 与 dpzs.py 共用：配置读取、主机信息、推送（脚本模式与包模式均可用）
_common = import_sibling("dpzs_common")
load_config = _common.load_config
get_host_info = _common.get_host_info
_strip_quotes: Callable[[str], str] = _common.strip_quotes
_build_push_manager = _common.build_push_manager
_push_report_files = _common.push_report_files
resolve_path = _common.resolve_path
locate_config = _common.locate_config
_get_output_dir: Callable[[configparser.ConfigParser], str] = _common.get_output_dir
_output_file_path: Callable[[str, str], str] = _common.output_file_path
_now_timestamps = _common.now_timestamps
_metric_line = _common.metric_line
_write_report_file = _common.write_report_file

# 默认采集源文件：相对仓库根，避免写死 /projects/xhm 导致切项目后读错目录
_COLLECT_DEFAULT_FILE = "modules/monitor/ato_monitor/ato.txt"
_COLLECT_DEFAULT_INI = "collect.ini"
# ============ 采集字段类型注册表（扩展点） ============
#
# 字段规格 ``"<列序号>:<指标名>:<类型>"`` 里的类型由下表解析；新增一种
# 采集格式/值变换（如 ``percent``、``duration_ms``）只需注册一次：
#
#     register_collect_value_type("duration_ms", lambda raw: str(parse_duration(raw)))
#
# 未注册的类型在 _parse_field_spec 里回退 ``raw``（不格式化、宽容输出），
# 保证新配置在旧版本代码上不会崩溃。
CollectValueFormatter = Callable[[str], str]


def _fmt_int(raw: str) -> str:
    """int：值无法直接解析为整数时，退化为 float 取整（历史行为）。"""
    try:
        return str(int(raw))
    except ValueError:
        return str(int(float(raw)))


def _fmt_float2(raw: str) -> str:
    """float2：保留 2 位小数。"""
    return "{:.2f}".format(float(raw))


_COLLECT_VALUE_TYPES: dict[str, CollectValueFormatter] = {
    "int": _fmt_int,
    "float2": _fmt_float2,
    "raw": lambda raw: raw,
}


def register_collect_value_type(
    name: str, formatter: CollectValueFormatter, *, replace: bool = False
) -> None:
    """注册一种采集字段值格式（fields 规格里的类型）。

    Args:
        name: 类型名（小写；fields 规格第三段触发）
        formatter: ``str -> str`` 值格式化函数（如 ``"99.5" -> "99.50"``）
        replace: 已存在同名类型时是否覆盖

    Raises:
        ValueError/TypeError: 类型名已存在（未 replace）或 formatter 不可调用
    """
    if not callable(formatter):
        raise TypeError("采集字段格式化函数必须可调用: {!r}".format(formatter))
    key = str(name or "").strip().lower()
    if not key:
        raise ValueError("采集字段类型名不能为空")
    if key in _COLLECT_VALUE_TYPES and not replace:
        raise ValueError("采集字段类型 {!r} 已注册（如需覆盖请传 replace=True）".format(key))
    _COLLECT_VALUE_TYPES[key] = formatter


def available_collect_value_types() -> list[str]:
    """返回已注册的采集字段类型名（排序后）。"""
    return sorted(_COLLECT_VALUE_TYPES)


_COLLECT_RESERVED_SECTIONS = ("collect", "default")
_COLLECT_FILENAME_DEFAULT = "{host}_{ip}_{ts}.tok"
# 采集源文件编码探测顺序：utf-8-sig 先行，自动剥掉 Windows 常见的 UTF-8 BOM
_COLLECT_SOURCE_ENCODINGS = ("utf-8-sig", "utf-8", "gbk", "gb18030", "latin-1")


def _parse_field_spec(spec: Any) -> tuple[int, str, str] | None:
    """解析单条字段规格 ``"<列序号>:<指标名>[:<类型>]"``（列序号 1 基）。

    Args:
        spec: 规格字符串，如 ``"6:success_rate_table:float2"``

    Returns:
        ``(列序号, 指标名, 类型)``；规格非法时返回 ``None``
    """
    text = str(spec or "").strip()
    if not text:
        return None
    parts = [p.strip() for p in text.split(":")]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None
    try:
        index = int(parts[0])
    except ValueError:
        return None
    if index < 1:
        return None
    vtype = parts[2].lower() if len(parts) >= 3 and parts[2] else "int"
    if vtype not in _COLLECT_VALUE_TYPES:
        # 未注册类型回退 raw（不格式化、宽容输出），并提示一次，避免静默丢格式
        warnings.warn(
            "未注册的采集字段类型 {!r} 已回退为 raw（可注册的: {}）".format(
                vtype, ", ".join(available_collect_value_types())
            ),
            stacklevel=2,
        )
        vtype = "raw"
    return index, parts[1], vtype


def _format_field_value(raw: str, vtype: str) -> str:
    """按类型格式化采集字段的值（查 ``_COLLECT_VALUE_TYPES`` 注册表）。

    - ``raw`` 不校验，原样返回；
    - 已注册类型（如 ``int`` / ``float2``）按对应格式化函数输出，
      值无法解析为数值时抛 ``ValueError``；是否因此报错由调用方按
      ``strict_value`` 决定（宽容模式回退原值）；
    - 未注册类型按 ``raw`` 宽容处理（新配置在旧版代码上不崩溃）。
    """
    value = _strip_quotes(str(raw or "").strip())
    formatter = _COLLECT_VALUE_TYPES.get(vtype)
    if formatter is None:
        e = f"未注册的采集字段类型 {vtype!r}，按 raw 原样输出"
        warnings.warn(e, stacklevel=2)
        return value
    return formatter(value)


def _parse_field_time(raw: str) -> str | None:
    """严格解析源文件的时间列，返回 ``YYYYMMDDHHMMSS``；无法解析返回 ``None``。

    与 ``format_datetime`` 的区别：本函数解析失败返回 ``None`` 而不是退回
    「去符号」的近似结果，由调用方据此判为数据异常并报错。
    """
    text = _strip_quotes(str(raw or "").strip())
    if not text:
        return None
    # OCR 批次二十七：14 位数字快路径放在 strptime 循环之前——正常化的
    # YYYYMMDDHHMMSS 列原先要先经历 5 次抛异常的解析尝试，大监控导出文件
    # 上这是逐行的主要开销。
    if len(text) == 14 and text.isdigit():
        return text
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y-%m-%d",
    ):
        try:
            return datetime.datetime.strptime(text, fmt).strftime("%Y%m%d%H%M%S")
        except ValueError:
            continue
    return None


def _collect_config_path(args: Any) -> str:
    """解析采集任务配置文件路径（CLI > framework.yaml dpzs.collect.config_ini > 内置默认）。"""
    cli_value = getattr(args, "collect_config", None)
    if cli_value:
        return str(cli_value)
    from modules.report.dpzs_data.config import COLLECT

    section = COLLECT or {}
    if isinstance(section, dict):
        configured = section.get("config_ini")
        if configured:
            return str(configured)
    return _COLLECT_DEFAULT_INI


def _collect_locate_file(path: str) -> str | None:
    """定位采集配置文件：先按给定路径，再回退到模块目录（crontab 场景）。"""
    located = locate_config(path)
    return located if os.path.isfile(located) else None


def _load_collect_profiles(
    path: str,
) -> tuple[dict[str, str], dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    """读取采集任务配置文件（INI，键=值）。

    Args:
        path: 配置文件路径

    注意：这里**不能**换成 :func:`dpzs_common.load_config`。collect.ini 使用
    ``key=value``（只认 ``=`` 分隔）、允许行内 ``#`` 注释，而 config.ini 的
    加载语义是标准 INI（``:`` 也作分隔符、无行内注释）。两者只是长得像，
    强行合并会让 collect.ini 的注释/值被错误解析。

    Returns:
        ``([COLLECT] 全局段, {任务名: 任务键值对}, {任务名: {原名: 新名}})``。
        - ``[COLLECT]`` 段承载全局开关：``enabled``（执行哪些任务）、``filename``（文件名模板）；
        - 任务段键值对已合并 [DEFAULT] 公共键；
        - 形如 ``[任务名:rename]`` 的子段解析为「接口名重命名表」，
          与 [COLLECT] / [DEFAULT] 一样不参与任务列表。
    """
    parser = configparser.ConfigParser(
        delimiters=("=",), interpolation=None, inline_comment_prefixes=("#",)
    )
    parser.read_string(read_text_auto(path, encodings=("utf-8", "gbk", "gb18030", "latin-1")))

    collect_cfg: dict[str, str] = {}
    if parser.has_section("COLLECT"):
        # OCR 批次二十七：parser.items("COLLECT") 已合并 [DEFAULT]，但原过滤
        # 会把「在 [COLLECT] 里显式覆盖过的同名键」也丢掉——共享 filename/enabled
        # 在 [DEFAULT] 定义、[COLLECT] 重新赋值时，覆盖值被静默丢弃（collect_cfg
        # 变空/全局 filename 失效）。只排除未被段内覆盖的 DEFAULT 继承键。
        section_own = getattr(parser, "_sections", {}).get("COLLECT", {})
        collect_cfg = {
            k: (v or "").strip()
            for k, v in parser.items("COLLECT")
            if k not in parser.defaults() or k in section_own
        }

    jobs: dict[str, dict[str, str]] = {}
    renames: dict[str, dict[str, str]] = {}
    for name in parser.sections():
        section = name.strip()
        if section.lower() in _COLLECT_RESERVED_SECTIONS:
            continue
        if ":" in section:
            # 子段 [任务名:rename]：接口名映射（key 统一小写，匹配时大小写不敏感）
            job_name, _, purpose = section.partition(":")
            if purpose.strip().lower() == "rename":
                renames[job_name.strip()] = {
                    k.strip().lower(): v.strip()
                    for k, v in parser.items(section)
                    if k not in parser.defaults()
                }
            continue
        # items() 已把 [DEFAULT] 公共键并入，段内同名键覆盖公共键
        jobs[section] = dict(parser.items(name))
    return collect_cfg, jobs, renames


def _collect_cli_overrides(args: Any) -> dict[str, Any]:
    """收集命令行显式传入的临时覆盖项（未传的键不出现在结果里）。"""
    mapping = {
        "file": getattr(args, "src_file", None),
        "separator": getattr(args, "sep", None),
        "prefix": getattr(args, "prefix", None),
        "key_field": getattr(args, "key_field", None),
        "time_field": getattr(args, "time_field", None),
        "fields": getattr(args, "fields", None),
    }
    return {k: v for k, v in mapping.items() if v not in (None, "")}


def _merged_job_settings(job: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """合并单个任务的最终取值，优先级：命令行覆盖 > 任务段 > 内置默认。"""

    def _get(key: str, builtin: Any) -> Any:
        """按优先级取单个键的值。"""
        value = overrides.get(key)
        if value in (None, ""):
            value = job.get(key)
        return builtin if value in (None, "") else value

    try:
        key_field = int(_get("key_field", 2))
    except (TypeError, ValueError):
        key_field = 2
    try:
        time_field = int(_get("time_field", 1))
    except (TypeError, ValueError):
        time_field = 1
    # 评审：key_field/time_field 必须做与列号一致的 < 1 校验。配置成 0 或
    # 负数会通过 parts[key_field - 1] 从行尾反向索引（parts[-1]/parts[-2]），
    # 错误数据被当键/时间输出且无任何报错；同时 need_cols = max(... + [...])
    # 的列数守卫也会被非法值破坏。
    if key_field < 1:
        raise ValidationError("key_field 必须为正整数（1 起算），当前: {}".format(key_field))
    if time_field < 1:
        raise ValidationError("time_field 必须为正整数（1 起算），当前: {}".format(time_field))

    separator = str(_get("separator", ","))
    if not separator:
        # 空分隔符回退逗号，避免 split("") 抛 ValueError
        separator = ","
    fields_raw = str(_get("fields", ""))
    return {
        "file": str(_get("file", _COLLECT_DEFAULT_FILE)),
        "separator": separator,
        "prefix": str(_get("prefix", "YX*HSH*")),
        "key_field": key_field,
        "time_field": time_field,
        "specs_raw": [s.strip() for s in fields_raw.split(",") if s.strip()],
        # 值严格校验开关：true 时 int/float2 字段拿到非数值/空 → 报错
        "strict_value": str(_get("strict_value", "")).strip().lower() in ("1", "true", "yes", "on"),
        # 每个任务自己的输出文件名模板（占位符 {host}/{ip}/{ts}/{task}；可在 [DEFAULT] 统一配）
        "filename": str(_get("filename", _COLLECT_FILENAME_DEFAULT)),
        # 输出目录（可选）：非空时优先于 config.ini 的 [OUTPUT] output_dir（生产临时验证用）
        "output_dir": str(_get("output_dir", "")).strip(),
    }


def _parse_specs(raw_specs: list[Any]) -> list[tuple[int, str, str]]:
    """解析字段规格列表，忽略非法项并告警。"""
    specs: list[tuple[int, str, str]] = []
    for raw in raw_specs:
        parsed = _parse_field_spec(raw)
        if parsed is None:
            safe_print("[!] 警告: 忽略非法字段规格: {}".format(raw))
            continue
        specs.append(parsed)
    return specs


def _build_collect_rows(
    content: str,
    opts: dict[str, Any],
    specs: list[tuple[int, str, str]],
    renames: dict[str, str] | None = None,
    source: str = "",
) -> tuple[list[str], list[str]]:
    """把源文件文本展开为 tok 行列表。

    列位置与列数**完全由配置决定**（``key_field`` / ``time_field`` / ``fields`` 的列序号），
    不硬编码任何固定列。源文件约定**无表头**：任何一行取不到配置声明的列、时间列无法解析、
    或接口列为空，都视为数据异常，抛 ``ValidationError`` 报错终止，避免脏数据下发。

    Args:
        content: 源文件全文
        opts: ``_merged_job_settings`` 产出的选项
        specs: ``(列序号, 指标名, 类型)`` 列表
        renames: 可选的接口名重命名表（key 小写匹配；未命中用原名）
        source: 源文件路径（错误提示用）

    Returns:
        ``(行列表, 记录时间戳列表)``

    Raises:
        ValidationError: 存在列数不足、时间列无法解析、接口列为空等数据异常
    """
    separator = opts["separator"]
    prefix = opts["prefix"]
    key_field = opts["key_field"]
    time_field = opts["time_field"]
    need_cols = max([s[0] for s in specs] + [key_field, time_field])
    strict = bool(opts.get("strict_value", False))

    rows: list[str] = []
    timestamps: list[str] = []
    errors: list[str] = []
    for lineno, raw_line in enumerate(content.splitlines(), 1):
        line_rows, line_ts, line_errors = _collect_line(
            lineno,
            raw_line,
            separator,
            prefix,
            key_field,
            time_field,
            need_cols,
            specs,
            renames,
            strict,
        )
        rows.extend(line_rows)
        timestamps.extend(line_ts)
        errors.extend(line_errors)

    if errors:
        detail = _format_collect_error_detail(errors)
        from common.exceptions import ValidationError

        raise ValidationError("采集源数据异常（{}）: {}".format(source or "未知文件", detail))
    return rows, timestamps


def _collect_line(
    lineno: int,
    raw_line: str,
    separator: str,
    prefix: str,
    key_field: int,
    time_field: int,
    need_cols: int,
    specs: list[tuple[int, str, str]],
    renames: dict[str, str] | None,
    strict: bool,
) -> tuple[list[str], list[str], list[str]]:
    """解析一行，返回 ``(该行的 tok 行, 该行时间戳, 该行错误)``。

    校验顺序固定：空行跳过 → 列数 → 时间列 → key 列 → 各采集字段，
    保证抛出的错误消息与拆分前一致。
    """
    line = raw_line.strip()
    if not line:
        return [], [], []
    parts = [p.strip() for p in line.split(separator)]

    if len(parts) < need_cols:
        return [], [], [_collect_column_shortage_error(lineno, parts, specs, key_field, time_field)]

    ts = _parse_field_time(parts[time_field - 1])
    if ts is None:
        return (
            [],
            [],
            [
                "第 {} 行 第 {} 列（time_field）不是合法时间: {}".format(
                    lineno, time_field, parts[time_field - 1][:30]
                )
            ],
        )

    key = _strip_quotes(parts[key_field - 1])
    if not key:
        return [], [], ["第 {} 行 第 {} 列（key_field）为空".format(lineno, key_field)]

    if renames:
        # 接口名重命名（大小写不敏感，未命中保持原名）
        key = renames.get(key.lower(), key)
    spec_rows, spec_errors = _collect_spec_rows(lineno, parts, specs, prefix, key, ts, strict)
    return spec_rows, [ts], spec_errors


def _collect_column_shortage_error(
    lineno: int,
    parts: list[str],
    specs: list[tuple[int, str, str]],
    key_field: int,
    time_field: int,
) -> str:
    """生成列数不足的错误消息，精确指出取不到的字段/列。"""
    missing = ["{}(第{}列)".format(name, index) for index, name, _ in specs if index > len(parts)]
    if key_field > len(parts):
        missing.append("key_field(第{}列)".format(key_field))
    if time_field > len(parts):
        missing.append("time_field(第{}列)".format(time_field))
    return "第 {} 行 列数不足（实际 {} 列）: 取不到 {}".format(
        lineno, len(parts), "、".join(missing)
    )


def _collect_spec_rows(
    lineno: int,
    parts: list[str],
    specs: list[tuple[int, str, str]],
    prefix: str,
    key: str,
    ts: str,
    strict: bool,
) -> tuple[list[str], list[str]]:
    """把一行里的各采集字段展开为 tok 行，返回 ``(行列表, 错误列表)``。

    ``strict`` 为真时值非法记错误并跳过该字段；否则原样输出。
    """
    rows: list[str] = []
    errors: list[str] = []
    for index, name, vtype in specs:
        raw_value = parts[index - 1]
        try:
            value = _format_field_value(raw_value, vtype)
        except ValueError:
            if strict:
                errors.append(
                    "第 {} 行 第 {} 列（{}）值非法: {}".format(lineno, index, name, raw_value[:20])
                )
                continue
            value = raw_value  # 宽容模式：原样输出
        rows.append(_metric_line(prefix, key, name, value, ts))
    return rows, errors


def _format_collect_error_detail(errors: list[str]) -> str:
    """拼接采集错误明细（最多列 5 处，其余汇总计数）。"""
    detail = "；".join(errors[:5])
    if len(errors) > 5:
        detail += "；…共 {} 处".format(len(errors))
    return detail


def _build_collect_filename(template: str, h_name: str, h_ip: str, ts_min: str, task: str) -> str:
    """按模板拼装输出文件名。

    占位符：``{host}``=主机名、``{ip}``=主机IP、``{ts}``=时间戳到分钟(YYYYMMDDHHMM)、
    ``{task}``=任务名（非法文件名字符自动替换为 ``_``）。标识可放在模板任意位置。
    """
    safe_task = "".join(c if (c.isalnum() or c in "_-") else "_" for c in str(task or "")).strip(
        "_"
    )
    return (
        str(template or _COLLECT_FILENAME_DEFAULT)
        .replace("{host}", str(h_name))
        .replace("{ip}", str(h_ip))
        .replace("{ts}", ts_min)
        .replace("{task}", safe_task)
    )


def _write_format_collect(rows: list[str], file_name: str, output_dir: str = "") -> str:
    """写出采集指标文件（``file_name`` 由 ``_build_collect_filename`` 按模板拼装），返回文件路径。

    OCR 批次二十七：编码不再写死 gbk，改用 write_text 默认的项目可配置编码
    （common.utils._output_encoding，读 framework.yaml logging.output_encoding）。
    采集内容来自任意源文件，GBK 之外的字符原先会在这里抛裸的
    UnicodeEncodeError 且已写盘的任务文件不推送；现在统一转成
    ValidationError，与其他数据异常的报错契约一致。
    """
    file_path = _output_file_path(output_dir, file_name)
    try:
        _write_report_file(file_path, "".join(rows), "采集指标文件")
    except UnicodeEncodeError as exc:
        from common.exceptions import ValidationError

        raise ValidationError("生成采集文件失败（{}）: {}".format(file_path, exc)) from exc
    return file_path


def _load_collect_jobs(
    overrides: dict[str, Any], prof_path: str, located: str | None
) -> tuple[dict[str, str], dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    """读取任务配置；配置文件缺失时按命令行覆盖项降级或抛业务异常。"""
    if located:
        collect_cfg, jobs, renames_map = _load_collect_profiles(located)
        safe_print("[*] 采集配置: {}（共 {} 个任务）".format(located, len(jobs)))
        return collect_cfg, jobs, renames_map
    if overrides.get("file") and overrides.get("fields"):
        # 无配置文件时允许纯命令行临时采集（兼容旧用法）
        safe_print("[!] 警告: 未找到采集配置文件 {}，按命令行参数执行单次采集".format(prof_path))
        return {}, {"cli": {}}, {}
    # OCR 批次二十七：配置/选择类失败原先只打一行就 return，脚本 exit 0、
    # 无文件无推送——cron 无法与成功采集区分，且与同流程其他失败路径
    # （源文件缺失、行数据异常抛 ValidationError）的报错契约不一致。
    # 统一改为抛 ValidationError，让调度器立刻感知失败。
    raise ValidationError(
        "未找到采集配置文件 {}，且未通过命令行指定 --src-file/--fields".format(prof_path)
    )


def _print_collect_profiles(jobs: dict[str, dict[str, str]]) -> None:
    """``--list-profiles``：打印任务清单。"""
    for name, job in jobs.items():
        safe_print(
            "  - {:<16} file={} fields={}".format(name, job.get("file", ""), job.get("fields", ""))
        )


def _select_collect_jobs(
    jobs: dict[str, dict[str, str]], enabled: list[str], profile: str | None
) -> list[str]:
    """按 --profile / [COLLECT] enabled / 全量 的优先级选出要执行的任务。"""
    if profile:
        if profile not in jobs:
            # OCR 批次二十七：选择失败不再静默 return（exit 0），见 _load_collect_jobs 说明
            raise ValidationError(
                "任务不存在: {}（可选: {}）".format(profile, ", ".join(jobs.keys()))
            )
        return [profile]
    if enabled:
        selected = [n for n in enabled if n in jobs]
        missing = [n for n in enabled if n not in jobs]
        if missing:
            safe_print("[!] 警告: 配置中启用的任务不存在，已忽略: " + ", ".join(missing))
    else:
        selected = list(jobs.keys())
    if not selected:
        # OCR 批次二十七：无可执行任务同样明确失败（exit 0 会让 cron 误判成功）
        raise ValidationError("没有可执行的任务（enabled 配置与任务段不匹配或全部为空）")
    return selected


def _load_collect_config(config_path: str) -> configparser.ConfigParser:
    """加载 config.ini（[OUTPUT]/[PUSH]）；缺失时返回空配置并告警。"""
    config = configparser.ConfigParser()
    if os.path.isfile(config_path):
        config = load_config(config_path)
    else:
        safe_print("[!] 警告: 未找到 config.ini（{}），跳过 OUTPUT/PUSH 配置".format(config_path))
    return config


def _collect_output_dir(config: configparser.ConfigParser) -> str:
    """读取 config.ini 的 [OUTPUT] output_dir；缺节时为空（写当前目录）。

    保留本函数名供既有调用点/测试使用，实现与 v1/v2/v3 共用
    :func:`dpzs_common.get_output_dir`。这里返回原样值，由
    ``_collect_one_job`` 与任务级 output_dir 合并后再 ``resolve_path``。
    """
    return _get_output_dir(config)


def _read_collect_source(data_file: str, source_cache: dict[str, str] | None) -> str:
    """读取采集源文件；同一次运行内同一文件只读一次。

    缓存键用 ``realpath + st_mtime_ns + st_size``：任务共用同一源文件时直接
    复用已读内容；文件被替换/改写后 stat 变化，自然失效。缓存只在单次
    ``process_data_by_collect`` 运行内存在，不跨运行复用。
    """
    if source_cache is None:
        return read_text_auto(data_file, encodings=_COLLECT_SOURCE_ENCODINGS)
    stat = os.stat(data_file)
    cache_key = "{}|{}|{}".format(os.path.realpath(data_file), stat.st_mtime_ns, stat.st_size)
    if cache_key not in source_cache:
        source_cache[cache_key] = read_text_auto(data_file, encodings=_COLLECT_SOURCE_ENCODINGS)
    return source_cache[cache_key]


def _collect_one_job(
    name: str,
    job: dict[str, Any],
    overrides: dict[str, Any],
    renames: dict[str, str],
    h_name: str,
    h_ip: str,
    ts_min: str,
    config_out_dir: str,
    seen_file_names: dict[str, str],
    source_cache: dict[str, str] | None = None,
) -> tuple[int, str | None]:
    """执行单个采集任务，返回 (行数, 生成的文件路径)；跳过时路径为 None。"""
    opts = _merged_job_settings(job, overrides)
    specs = _parse_specs(opts["specs_raw"])
    if not specs:
        safe_print("[!] 警告: 任务 {} 未配置有效采集字段，跳过".format(name))
        return 0, None
    # 相对路径按仓库根展开，让 collect.ini 与部署目录解耦
    data_file = resolve_path(opts["file"])
    if not os.path.isfile(data_file):
        raise ValidationError("任务 {} 源文件不存在: {}".format(name, data_file))
    rows, ts_list = _build_collect_rows(
        _read_collect_source(data_file, source_cache),
        opts,
        specs,
        renames,
        source=data_file,
    )
    safe_print(
        "[*] 任务 {}: {} 条记录 × {} 个字段 = {} 行".format(
            name, len(ts_list), len(specs), len(rows)
        )
    )
    if not rows:
        safe_print("[!] 警告: 任务 {} 无数据行，未生成文件".format(name))
        return 0, None
    # 每个任务各自写一个文件，靠模板里的 {task}（或任务段独立 filename）区分。
    # 评审：默认模板不含 {task} 时，多任务在同一 run（同 ts_min）会解析出
    # 同一文件名，_write_format_collect 是 mode="w"——后写覆盖先写，前面
    # 任务的数据静默丢失，只有最后一个任务的文件被推送。这里检测重名并
    # 报错终止（不悄悄改默认文件名，避免破坏下游对固定文件名的依赖）。
    file_name = _build_collect_filename(opts["filename"], h_name, h_ip, ts_min, name)
    if file_name in seen_file_names:
        raise ValidationError(
            "任务 {} 与任务 {} 的输出文件名重复（{}）：filename 模板缺少 "
            "{{task}} 占位符或两任务配了相同 filename，继续会互相覆盖".format(
                name, seen_file_names[file_name], file_name
            )
        )
    seen_file_names[file_name] = name
    # 输出目录：collect.ini 的 output_dir（任务段 > [DEFAULT]）优先，其次 config.ini [OUTPUT]；
    # 相对路径按仓库根展开，避免配置绑定项目名
    out_dir = resolve_path(str(opts.get("output_dir", "") or "").strip() or config_out_dir)
    return len(rows), _write_format_collect(rows, file_name, output_dir=out_dir)


def _run_collect_jobs(
    selected: list[str],
    jobs: dict[str, dict[str, Any]],
    overrides: dict[str, Any],
    renames_map: dict[str, dict[str, str]],
    h_name: str,
    h_ip: str,
    ts_min: str,
    config_out_dir: str,
) -> tuple[list[str], int]:
    """逐个执行任务，返回 (生成文件列表, 总行数)。"""
    generated: list[str] = []
    seen_file_names: dict[str, str] = {}
    # 同一运行内共用一份源文件内容缓存：多个任务指向同一文件时只做一次
    # 全量读取（键含 realpath + mtime_ns + size，文件变化自然失效）。
    source_cache: dict[str, str] = {}
    total_rows = 0
    for name in selected:
        row_count, file_path = _collect_one_job(
            name,
            jobs[name],
            overrides,
            renames_map.get(name, {}),
            h_name,
            h_ip,
            ts_min,
            config_out_dir,
            seen_file_names,
            source_cache,
        )
        if file_path is None:
            continue
        total_rows += row_count
        generated.append(file_path)
    return generated, total_rows


def process_data_by_collect(args: Any, config_path: str) -> None:
    """通用字段采集主流程：读任务配置 → 逐任务展开行 → 合并写单个 tok → 推送。

    任务来源为 collect.ini（每个 ``[任务名]`` 段 = 一次采集）：
      - ``--profile NAME`` 只执行指定任务；
      - 否则执行 ``[COLLECT] enabled`` 列出的任务，未配置则执行全部任务。
    命令行 ``--src-file/--fields/...`` 作最高优先级临时覆盖，作用于所有任务。
    文件名时间戳取「脚本实际执行时间」；**每个任务各自写一个文件**，文件名模板为任务键
    ``filename``（可在 [DEFAULT] 统一配，占位符 {host}/{ip}/{ts}/{task}，靠 {task} 区分任务）；
    源文件约定无表头，任何一行列数/时间异常直接报错终止。
    """
    overrides = _collect_cli_overrides(args)
    profile = getattr(args, "profile", None)

    prof_path = _collect_config_path(args)
    located = _collect_locate_file(prof_path)
    collect_cfg, jobs, renames_map = _load_collect_jobs(overrides, prof_path, located)

    if not jobs:
        raise ValidationError("采集配置文件中没有任何任务段（[任务名]）: {}".format(located))

    enabled = [s.strip() for s in (collect_cfg.get("enabled") or "").split(",") if s.strip()]

    if getattr(args, "list_profiles", False):
        _print_collect_profiles(jobs)
        return

    selected = _select_collect_jobs(jobs, enabled, profile)

    # 文件名时间戳取「脚本实际执行时间」（与旧 --csv 行为一致）；
    # 行内末段的时间戳仍取自源数据的时间列，两者用途不同。
    ts_min, _ = _now_timestamps()
    h_name, h_ip = get_host_info()
    # config.ini 用于 [OUTPUT]（默认输出目录兜底）与 [PUSH]；缺失时降级（写当前目录、不推送）
    config = _load_collect_config(config_path)
    config_out_dir = _collect_output_dir(config)

    generated, total_rows = _run_collect_jobs(
        selected, jobs, overrides, renames_map, h_name, h_ip, ts_min, config_out_dir
    )
    if not generated:
        # OCR 批次二十七：零产出原先静默返回 exit 0，cron 无法区分失败
        raise ValidationError("所选任务均未产出数据，未生成任何采集文件")

    safe_print(
        "[*] 采集汇总: 任务 {} / {} 个文件 / {} 行".format(
            ",".join(selected), len(generated), total_rows
        )
    )

    if getattr(args, "no_push", False):
        safe_print("[*] --no-push：跳过推送")
        return
    push_mgr = _build_push_manager(config)
    _push_report_files(push_mgr, generated)
