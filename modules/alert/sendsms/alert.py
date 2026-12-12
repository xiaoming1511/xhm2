#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""短信告警入口：日志扫描/规则触发/发送编排。"""

from __future__ import annotations

import argparse
import contextlib
import glob
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime
from typing import Any, Callable, Dict, cast

from common.config_path import resolve_config_path
from common.exceptions import XhmError
from common.text import decode_bytes, open_file_with_encoding, read_text_auto
from common.utils import ConfigParseError, format_timestamp, safe_main, safe_print

_ALERT_LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "alerting.txt")


def _resolve_path(path: str) -> str:
    """规则中的相对路径按仓库根展开。

    config.json 里的 log_path 不再写死 /projects/xhm 这类部署名，
    改成相对路径后由这里统一展开，切项目（软链）或迁目录都无需改配置。
    """
    if not path or os.path.isabs(path) or path.startswith(("/", "\\")):
        return path
    from common.paths import get_repo_root

    return os.path.join(get_repo_root(), path)


def _log_alert(message: str) -> None:
    """写入短信下发日志到 alerting.txt"""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = "[{}] {}\n".format(ts, message)
    try:
        with open(_ALERT_LOG_FILE, "a", encoding="utf-8", newline="\n") as f:
            f.write(line)
    except OSError as exc:
        # 告警已经发出，日志失败不回滚发送；但必须让人看见 ——
        # 少了这一行，事后无法证明「这条告警确实发过」。
        safe_print("[!] 告警日志写入失败（不影响本次发送）: {}".format(exc))


# 告警去重与限流（评审 P1-12）：同一 (规则, 对象, 异常值) 在窗口内最多发送 N 次
_state_cache: dict[str, Any] | None = None
_state_path_cache: str | None = None
_cycle_token: float = 0.0  # 本轮监控周期号 = 最新鲜监控文件的 mtime
# 评审 P2-4：记录本进程「判定过的键」与「prune 掉的键」，落盘时据此与磁盘
# 合并 —— 只覆盖自己碰过的键，不回滚同分钟其他规则进程刚写入的状态。
_dirty_keys: set[str] = set()
_dropped_keys: set[str] = set()
# 本轮「本该发但没发出去」的条目：通道返回失败、模板渲染失败。
# 原实现只在控制台打一行，退出码仍为 0 —— 短信通道挂了之后整条告警链
# 末端静默失效，cron 显示正常，与「没有告警」完全无法区分。
_send_failures: list[str] = []


def _record_send_failure(dedup_key: str, reason: str) -> None:
    """记录一次发送失败，并把去重键从状态里撤掉以便下一轮重试。

    撤键的必要性：``edge_decision`` 在放行时就已把键写进状态，若发送失败
    仍保留该键，同一周期内后续扫描会全部抑制 → 这条告警永久丢失。撤键后
    下一分钟会重试，失败持续则每分钟告警一次（响亮 > 静默）。
    """
    _send_failures.append("{}: {}".format(dedup_key, reason))
    state = _open_state()
    if dedup_key in state:
        state.pop(dedup_key, None)
        _dropped_keys.add(dedup_key)


def _ds() -> Any:
    """延迟加载周期去重状态机模块（包内模块须函数内导入）。"""
    try:
        from modules.alert.sendsms import dedup_state
    except ImportError:  # 脚本模式直跑时与 alert.py 同目录
        # 脚本模式直跑时模块名不同，mypy 视为重复定义；两者只命中一条分支。
        import dedup_state  # type: ignore[no-redef]
    return dedup_state


def _open_state() -> dict[str, Any]:
    """惰性加载告警状态（周期去重状态机，见 dedup_state）。"""
    global _state_cache, _state_path_cache
    if _state_cache is None:
        from modules.alert.sendsms.config import STATE_FILE

        _state_path_cache = os.path.expanduser(str(STATE_FILE or "~/.xhm/alert_state.json"))
        _state_cache = _ds().load_state(_state_path_cache)
    return _state_cache


def _flush_state() -> None:
    """保存告警状态（排他锁 + 唯一临时名 + 合并写，由 dedup_state 实现）。"""
    global _state_cache, _state_path_cache
    if _state_cache is None or not _state_path_cache:
        return
    if not _ds().save_state(
        _state_path_cache, _state_cache, touched=_dirty_keys, dropped=_dropped_keys
    ):
        # OCR：保存失败只打警告会让监控侧看到「一切正常」——状态丢失后
        # 同周期重复下发。计入 _send_failures 使退出码非零，末端静默
        # 失效必须暴露（本模块既定原则）。
        safe_print("[!] 告警去重状态保存失败")
        _send_failures.append("去重状态保存失败: {}".format(_state_path_cache))


def _edge_decision(key: str, now_ts: float) -> tuple[bool, str]:
    """周期去重判定：监控文件每更新一轮（新周期）放行 1 条。"""
    allowed, reason = _ds().edge_decision(_open_state(), key, now_ts, _cycle_token)
    _dirty_keys.add(key)
    return allowed, reason


def _get_sendsms_command() -> str:
    """读取 sendsms 命令路径：配置绝对路径 → PATH → 常见路径回退。"""
    from modules.alert.sendsms.config import SENDSMS_COMMAND

    configured = SENDSMS_COMMAND

    # 如果配置的是绝对路径且存在，直接使用
    if os.path.isabs(configured) and os.path.isfile(configured) and os.access(configured, os.X_OK):
        return str(configured)

    # 在 PATH 中查找
    found = shutil.which(configured)
    if found:
        return str(found)

    # 回退尝试常见路径
    fallback_paths = [
        "/home/wasadmin/bin/sendsms",
        "/usr/local/bin/sendsms",
        "/usr/bin/sendsms",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "sendsms"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "send_sms.py"),
    ]
    for p in fallback_paths:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p

    # 都找不到，返回原配置值
    return str(configured)


def find_config(custom_path: str | None = None) -> str | None:
    """寻找 config.json：framework.yaml alert.config_json > 脚本目录 > CWD。

    2026-09-05 修复：候选须为含 alert_rules 的 JSON 对象（防误加载其它模块
    同名 config.json，如 execute_sql 任务列表）。
    """
    if custom_path:
        return custom_path
    from modules.alert.sendsms.config import CONFIG_JSON

    configured = CONFIG_JSON or None
    if configured and os.path.isfile(str(configured)):
        return str(configured)
    script_config = os.path.join(os.path.dirname(os.path.realpath(__file__)), "config.json")
    for candidate in (script_config, os.path.join(os.getcwd(), "config.json")):
        if not os.path.exists(candidate):
            continue
        try:
            data = json.loads(
                read_text_auto(candidate, encodings=("utf-8", "gbk", "gb18030", "latin-1"))
            )
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and "alert_rules" in data:
            return candidate
    return None


def load_config(config_path: str | None) -> dict[str, Any]:
    """加载并解析 JSON 配置文件"""
    if not config_path:
        raise ConfigParseError("未找到 config.json 配置文件")
    for encodings in [
        ("utf-8", "gbk", "gb18030", "latin-1"),
        ("gbk", "utf-8", "gb18030", "latin-1"),
    ]:
        try:
            data = json.loads(read_text_auto(config_path, encodings=encodings))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or "alert_rules" not in data:
            raise ConfigParseError("无效告警配置(缺 alert_rules)", path=config_path)
        return cast(Dict[str, Any], data)
    raise ConfigParseError("加载配置文件失败", path=config_path)


# 去重键的身份字段（评审 P1-1）：同一规则下**不同应用/主机**的同类异常必须
# 各自独立告警，否则「10 个应用同时 status=0」会算成同一个键，只发 1 条短信，
# 且内容只含第一个应用 —— 故障爆炸半径最大时反而静默。
# 按优先级取非空字段组合（jar 有 app_name+ip，file_check 有 name+ip，ato 有 api）。
_IDENTITY_FIELDS = ("app_name", "name", "ip", "api")


def _alert_identity(data_context: dict[str, Any], rule: dict[str, Any] | None = None) -> str:
    """提取「谁出问题了」的身份标识，作为去重键的一部分。

    Args:
        data_context: 单行日志解析后的字段字典
        rule: 规则配置（OCR 批次二十七：支持 rule.identity_fields 覆盖默认字段）

    Returns:
        形如 ``HSH_MAINORDER_D|jara1`` 的标识；全缺失时以去除时间戳后的
        日志行稳定片段兜底（不再恒为 ``-``，避免不同对象共用去重键互吞告警）
    """
    # OCR 批次二十七：身份字段支持从规则配置读取（identity_fields 列表），
    # 未配置时沿用默认优先级字段。
    fields = None
    if isinstance(rule, dict):
        fields = rule.get("identity_fields")
    if not isinstance(fields, (list, tuple)) or not fields:
        fields = _IDENTITY_FIELDS
    parts: list[str] = []
    for field in fields:
        value = data_context.get(field)
        text = str(value).strip() if value is not None else ""
        if text and text not in parts:
            parts.append(text)
    if parts:
        return "|".join(parts)
    # OCR 批次二十七：身份字段全缺失时以日志行（去除前导时间戳）兜底，
    # 使不同日志对象得到不同去重键，而不是全部共用 "-"。
    raw = str(data_context.get("raw_line") or "").strip()
    stripped = re.sub(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}\s*|^\d{12,14}\s*", "", raw).strip()
    return stripped[:80] or "-"


_OPS = {
    "==": lambda a, b: a == b,
    ">": lambda a, b: a > b,
    "<": lambda a, b: a < b,
    ">=": lambda a, b: a >= b,
    "<=": lambda a, b: a <= b,
    "!=": lambda a, b: a != b,
}


def check_condition(actual_value: Any, operator: str, threshold: Any) -> bool:
    """逻辑判断核心函数"""
    try:
        val: Any = float(actual_value)
        thresh: Any = float(threshold)
    except (ValueError, TypeError):
        val = str(actual_value)
        thresh = str(threshold)
    # OCR 批次二十七：未识别的运算符（配置笔误，如 "=" / "=>"）静默恒 False
    # 会让规则永远不触发且无人知晓，至少打一条告警便于发现配置错误。
    op = _OPS.get(operator)
    if op is None:
        safe_print(
            "[!] 未识别的比较运算符: {!r}，该条件恒为 False，请检查规则配置".format(operator)
        )
        return False
    return bool(op(val, thresh))


def _safe_gbk(value: str) -> bytes:
    """Encode text as GBK, replacing unsupported characters."""
    try:
        return value.encode("gbk")
    except UnicodeEncodeError:
        cleaned = value.encode("gbk", errors="replace")
        _log_alert("[SEND] 警告: 消息中包含 GBK 不支持字符，已替换为 ?")
        return cleaned


def call_send_sms(message: str, channel: str, code: str) -> tuple[bool, str]:
    """调用系统 shell 命令执行短信/告警发送

    直接以 GBK 编码字节方式传参，避免 shell 编码解析问题。
    """
    import subprocess

    cmd = _get_sendsms_command()
    _log_alert(
        "[SEND] 执行命令: {} channel={} code={} message_len={}".format(
            cmd, channel, code, len(message)
        )
    )

    # 字节参数；.py 目标（含符号链接）改用当前解释器执行，
    # 不依赖 shebang 的 env python3（生产 python3 可能是 alias，env 找不到）
    argv = [sys.executable, cmd] if os.path.realpath(cmd).endswith(".py") else [cmd]
    args_bytes = [a.encode("utf-8") for a in argv]
    args_bytes += [_safe_gbk(message), _safe_gbk(channel), _safe_gbk(code)]

    try:
        p = subprocess.run(
            args_bytes,
            shell=False,
            capture_output=True,
            timeout=30,
            check=False,
        )
        ok = p.returncode == 0
        out = decode_bytes(p.stdout or b"").strip()
        err = decode_bytes(p.stderr or b"").strip()
    except (OSError, ValueError, TypeError, LookupError, subprocess.SubprocessError) as exc:
        _log_alert("[SEND] 异常: {}".format(str(exc)[:200]))
        return False, str(exc)

    if ok:
        _log_alert("[SEND] 成功: {}".format(out[:200]))
    else:
        _log_alert("[SEND] 失败: cmd={} err={} out={}".format(cmd, err[:200], out[:200]))
    return ok, out if ok else (err or out)


# 辅助函数：降低复杂度
def _open_file_with_encoding(file_path: str) -> Any | None:
    """尝试多种编码打开文件（使用统一的 text 模块）"""
    try:
        fp, _ = open_file_with_encoding(file_path)
        return fp
    except IOError:
        return None


def _parse_line(line: str, config: dict[str, Any], rule: dict[str, Any]) -> dict[str, Any]:
    """解析单行数据。

    OCR 批次八：合法 JSON 但不是对象（数组/数字/字符串/null）时不能直接
    当 dict 用——``data_context["raw_line"]`` 会 TypeError 一路冒出解析链路。

    行格式由 ``rule.format`` 决定（注册表分派）：
      - 未配置/``auto``：兼容旧行为 —— 先试 JSON，失败按字段位置切分；
      - 其余值（``json``/``delim``/``tok``/自定义注册名）：查行格式注册表，
        查不到时 safe_print 告警并按 ``auto`` 兜底，保证老配置零影响。
    """
    fmt = rule.get("format", "auto")
    parser = _LINE_FORMATS.get(fmt) if fmt not in (None, "auto") else None
    if parser is None:
        if fmt not in (None, "auto"):
            safe_print(
                "[!] 未知的行格式 '{}'（可用: {}），按 auto 解析".format(
                    fmt, ", ".join(available_line_formats())
                )
            )
        parsed = _parse_json_or_delim(line, config, rule)
    else:
        parsed = parser(line, config, rule)
    if not isinstance(parsed, dict):
        parsed = {"value": parsed}
    parsed["raw_line"] = line
    return parsed


def _parse_json_or_delim(line: str, config: dict[str, Any], rule: dict[str, Any]) -> Any:
    """auto 兜底解析：先试 JSON，非对象/失败按 fields 位置切分。

    返回值可能是 dict / 标量 / 数组，由调用方统一收口为 dict。
    """
    try:
        parsed = json.loads(line)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        return parsed
    if parsed is None:
        fields = config.get("fields", [])
        sep = rule.get("separator", "|")
        return dict(zip(fields, line.split(sep), strict=False))
    return parsed


LineFormatParser = Callable[[str, Dict[str, Any], Dict[str, Any]], Any]


def register_line_format(name: str, parser: LineFormatParser, *, replace: bool = False) -> None:
    """注册一个行格式解析器（扩展点）。

    ``parser(line, config, rule)`` 返回 dict 直接作为 data_context；
    返回非 dict（标量/数组）时统一包装为 ``{"value": ...}``。

    Args:
        name: 格式名，对应规则里的 ``rule.format``。
        parser: 解析函数，签名见上。
        replace: True 允许覆盖已注册的同名格式；默认重名抛 ValueError。

    Raises:
        ValueError: 格式名已存在且未指定 replace=True。
    """
    if name in _LINE_FORMATS and not replace:
        raise ValueError("行格式 {!r} 已注册（如需覆盖请传 replace=True）".format(name))
    if not callable(parser):
        raise TypeError("行格式解析器必须是可调用对象: {!r}".format(parser))
    _LINE_FORMATS[name] = parser


def available_line_formats() -> list[str]:
    """返回已注册的行格式名列表（自动解析除外）。"""
    return sorted(_LINE_FORMATS)


def _parse_tok_line(line: str, config: dict[str, Any], rule: dict[str, Any]) -> dict[str, Any]:
    """tok 行格式：``<前缀><key>|<指标名>|<值>|<时间戳>``。

    典型来源为 dpzs 采集输出。值字段取第 3 段（可被 float_fields 转型），
    key 段与指标名作为身份字段（``data_context["key"]``/``data_context["name"]``），
    供 ``_alert_identity`` 与模板引用。字段不足 4 段时按可用段数回退。
    """
    parts = line.split(rule.get("separator", "|"))
    data: dict[str, Any] = {}
    if len(parts) >= 4:
        data["key"] = parts[0]
        data["name"] = parts[1]
        data["value"] = parts[2]
        data["event_time"] = parts[3]
    elif len(parts) == 3:
        data["key"] = parts[0]
        data["name"] = parts[1]
        data["value"] = parts[2]
    else:
        data["value"] = line
    return data


# 行格式注册表（默认内置两种）+ 向后兼容的 auto 解析
_LINE_FORMATS: dict[str, LineFormatParser] = {
    "json": _parse_json_or_delim,
    "delim": lambda line, config, rule: dict(
        zip(config.get("fields", []), line.split(rule.get("separator", "|")), strict=False)
    ),
    "tok": _parse_tok_line,
}


_TIMESTAMP_FORMATS = ["%Y-%m-%d %H:%M:%S", "%Y%m%d%H%M%S", "%Y%m%d%H%M"]


def _probe_dt_format(
    evt_time_str: str, cached_dt_fmt: str | None
) -> tuple[datetime | None, str | None]:
    """探测事件时间格式（_validate_timestamp 辅助，评审 P2-16）。"""
    if cached_dt_fmt:
        try:
            return datetime.strptime(evt_time_str, cached_dt_fmt), cached_dt_fmt
        except (ValueError, TypeError):
            pass
    for fmt in _TIMESTAMP_FORMATS:
        try:
            return datetime.strptime(evt_time_str, fmt), fmt
        except (ValueError, TypeError):
            continue
    return None, None


def _validate_timestamp(
    data_context: dict[str, Any],
    cached_dt_fmt: str | None,
    content_valid_sec: float,
    now_ts: float,
) -> tuple[bool, str | None]:
    """验证时间戳是否有效"""
    evt_time_str = data_context.get("event_time")
    if not evt_time_str:
        return False, cached_dt_fmt

    dt, matched_fmt = _probe_dt_format(str(evt_time_str), cached_dt_fmt)
    if dt is None:
        return False, cached_dt_fmt

    if now_ts - dt.timestamp() > content_valid_sec:
        return True, matched_fmt
    return False, matched_fmt


def _apply_percent_fields(data_context: dict[str, Any], config: dict[str, Any]) -> None:
    """[EXTENSION] 派生百分比字段：config.percent_fields = {新字段: [分子, 分母]}。

    值 = 分子/分母*100（保留 2 位）。用于不改导出 SQL 的前提下把次数列
    转为百分比供模板展示与阈值比较；分子/分母缺失或除零时跳过该字段。
    """
    for out_key, pair in (config.get("percent_fields") or {}).items():
        try:
            num_key, den_key = pair
            data_context[out_key] = round(
                float(data_context[num_key]) / float(data_context[den_key]) * 100, 2
            )
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            pass


def _apply_float_fields(data_context: dict[str, Any], config: dict[str, Any]) -> None:
    """[EXTENSION] 数值字段转换：config.float_fields 中的字段强制转 float。

    CSV/TSV 按位置解析出的均为字符串，模板里 '{字段:.2f}' 的 'f' 格式码
    只接受数值，转换失败（缺失/非数值）时跳过原值。
    """
    for fk in config.get("float_fields") or []:
        with contextlib.suppress(KeyError, TypeError, ValueError):
            data_context[fk] = float(data_context[fk])


def _inject_thresholds(data_context: dict[str, Any], rule: dict[str, Any]) -> Any:
    """把规则阈值注入模板上下文，返回 rule.conditions（供条件判定复用）。

    单条件规则模板可用 {threshold} 动态引用 rule.threshold；多条件规则另按
    条件注入 "<字段名>_threshold"。
    """
    data_context["threshold"] = rule.get("threshold", "")
    conditions = rule.get("conditions")
    if isinstance(conditions, list):
        for cond in conditions:
            if isinstance(cond, dict) and cond.get("check_field"):
                data_context["{}_threshold".format(cond["check_field"])] = cond.get("threshold", "")
    return conditions


def _first_triggered_condition(
    data_context: dict[str, Any], conditions: list[Any]
) -> tuple[str, Any] | None:
    """多条件判定：任一条件满足即触发（OR），返回首个满足的 (字段, 值)。"""
    for cond in conditions:
        if not isinstance(cond, dict):
            continue
        field_name = str(cond.get("check_field") or "")
        value = data_context.get(field_name)
        if value is not None and check_condition(
            value, cond.get("operator", "=="), cond.get("threshold", "0")
        ):
            return field_name, value
    return None


def _single_triggered_condition(
    data_context: dict[str, Any], rule: dict[str, Any]
) -> tuple[str, Any] | None:
    """传统单条件判定（check_field/operator/threshold）。"""
    check_field = str(rule.get("check_field") or "")
    value = data_context.get(check_field)
    if value is not None and check_condition(
        value, rule.get("operator", "=="), rule.get("threshold", "0")
    ):
        return check_field, value
    return None


def _evaluate_conditions(
    data_context: dict[str, Any], rule: dict[str, Any], conditions: Any
) -> tuple[str, Any] | None:
    """按是否配置 conditions 选择多条件/单条件判定，返回触发的 (字段, 值)。"""
    # [EXTENSION] 多条件判定：rule.conditions = [{check_field, operator, threshold}, ...]
    # 任一条件满足即触发（OR）；未配置 conditions 时走传统单条件，
    # 存量规则零影响。
    if isinstance(conditions, list) and conditions:
        return _first_triggered_condition(data_context, conditions)
    return _single_triggered_condition(data_context, rule)


def _send_triggered_alert(
    data_context: dict[str, Any],
    template: str,
    config: dict[str, Any],
    rule_name: str,
    dedup_key: str,
    identity: str,
    actual_value: Any,
) -> None:
    """渲染模板并发送告警；发送/渲染失败记入失败清单（不静默）。"""
    try:
        alert_msg = template.format(**data_context)
        safe_print(
            " -> [告警触发] 规则: {} | 对象: {} | 关键值: {}".format(
                rule_name, identity, actual_value
            )
        )
        ok, out = call_send_sms(alert_msg, config.get("channel", ""), config.get("code", ""))
        if not ok:
            safe_print("    [-] 发送失败: {}".format(out))
            _record_send_failure(dedup_key, "短信通道返回失败: {}".format(out))
    except KeyError as e:
        safe_print("    [-] 模板渲染失败，缺失字段: {}".format(e))
        _record_send_failure(dedup_key, "模板渲染失败，缺失字段 {}".format(e))
    # 单条告警规则失败不能中断整轮，记录失败后继续处理后续规则。
    except Exception as e:
        safe_print("    [-] 执行告警逻辑异常: {}".format(e))
        _record_send_failure(dedup_key, "执行异常: {}".format(e))


def _process_line(
    line: str,
    config: dict[str, Any],
    rule: dict[str, Any],
    template: str,
    rule_name: str,
    cached_dt_fmt: str | None,
    content_valid_sec: float,
    now_ts: float,
) -> str | None:
    """处理单行日志"""
    data_context = _parse_line(line, config, rule)
    _apply_percent_fields(data_context, config)
    _apply_float_fields(data_context, config)
    conditions = _inject_thresholds(data_context, rule)

    is_too_old, cached_dt_fmt = _validate_timestamp(
        data_context, cached_dt_fmt, content_valid_sec, now_ts
    )
    if is_too_old:
        return cached_dt_fmt

    triggered = _evaluate_conditions(data_context, rule, conditions)
    if triggered is None:
        return cached_dt_fmt

    _, actual_value = triggered
    # 周期去重（2026-09-05）：同一监控周期内同一「对象 + 异常值」只发 1 条，
    # 监控文件更新推进周期后再次放行（故障持续=每周期 1 条心跳短信）。
    # 评审 P1-1：键里必须带身份，否则多个应用同时异常会被并成 1 条。
    identity = _alert_identity(data_context, rule)
    dedup_key = "{}:{}:{}".format(rule_name, identity, str(actual_value))
    allowed, reason = _edge_decision(dedup_key, now_ts)
    if not allowed:
        safe_print(
            " -> [已抑制] 规则: {} | 对象: {} | 关键值: {} ({})".format(
                rule_name, identity, actual_value, reason
            )
        )
        return cached_dt_fmt

    _send_triggered_alert(
        data_context, template, config, rule_name, dedup_key, identity, actual_value
    )
    return cached_dt_fmt


# ============================================================
# 主要模式函数
# ============================================================


def _parse_data_file(
    data_file: str,
    config: dict[str, Any],
    rule: dict[str, Any],
    template: str,
    rule_name: str,
    cached_dt_fmt: str | None,
    content_valid_sec: float,
    now_ts: float,
) -> str | None:
    """解析单个数据文件并返回最新 cached_dt_fmt（mode_file_parsing 辅助）。"""
    if not os.path.isfile(data_file):
        return cached_dt_fmt
    safe_print("正在解析活跃文件: {}".format(data_file))
    fp = _open_file_with_encoding(data_file)
    if fp is None:
        safe_print("    [-] 无法识别文件编码: {}".format(data_file))
        return cached_dt_fmt
    try:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            cached_dt_fmt = _process_line(
                line, config, rule, template, rule_name, cached_dt_fmt, content_valid_sec, now_ts
            )
    finally:
        fp.close()
    return cached_dt_fmt


def _stat_files(paths: list[str]) -> list[tuple[str, float]]:
    """一次性采集文件的 (路径, mtime)，跳过已消失/无权限的项（评审 P2-9）。

    旧实现用列表推导对同一文件调两次 ``getmtime``，且 ``isfile()`` 与
    ``getmtime()`` 之间文件被清理会抛 ``OSError`` 把告警进程打挂。
    这里统一 stat 一次，异常一律跳过。

    Returns:
        [(可读文件的路径, mtime)]
    """
    result: list[tuple[str, float]] = []
    for path in paths:
        try:
            if os.path.isfile(path):
                result.append((path, os.path.getmtime(path)))
        except OSError:
            continue
    return result


def mode_file_parsing(args: argparse.Namespace, config: dict[str, Any]) -> None:
    """模式一：日志扫描解析"""
    global _cycle_token
    _open_state()  # 预加载状态
    rule_name = args.rule
    rule = config.get("alert_rules", {}).get(rule_name)
    if not rule:
        # OCR：规则名写错时只打一行就 return，main 仍 success + exit 0——
        # cron 无法区分「本周期无告警」和「这条规则根本没跑」。与缺模板
        # 处理一致抛业务异常。
        raise ConfigParseError(
            "规则 '{}' 在 config.json 中未定义，本次不会发送任何告警。".format(rule_name)
        )

    data_path = _resolve_path(args.file or rule.get("log_path"))
    if not data_path:
        raise ConfigParseError(
            "规则 '{}' 未指定数据路径（--file 与 log_path 均为空）。".format(rule_name)
        )

    data_files = glob.glob(data_path)
    # 规则级节奏覆盖 [EXTENSION]：规则键 > config 顶层 > framework 默认。
    # 低频数据源（如 file_check 每天两次）放宽窗口，高频源保持严格新鲜度。
    from modules.alert.sendsms.config import ACTIVE_INTERVAL, CONTENT_VALID_SEC

    active_interval = rule.get("active_interval", config.get("active_interval", ACTIVE_INTERVAL))
    content_valid_sec = rule.get(
        "content_valid_sec", config.get("content_valid_sec", CONTENT_VALID_SEC)
    )
    now_ts = time.time()

    # 每个文件只 stat 一次，后续判定与读取都复用它
    file_stats = _stat_files(data_files)

    # 监控周期号 = 有效监控文件中最新的 mtime（监控进程每重写一次即推进一轮）
    fresh_mtimes = [mtime for _path, mtime in file_stats if (now_ts - mtime) <= active_interval]
    _cycle_token = max(fresh_mtimes) if fresh_mtimes else now_ts

    templates = config.get("templates", {})
    template = templates.get(rule_name)
    if not template:
        # 不能只打一行警告就 exit 0：cron 会认为「这条规则正常跑过」，
        # 而实际上整条告警链没发出任何东西。配置缺模板属于配置错误。
        raise ConfigParseError(
            "未找到规则 '{}' 对应的告警模板（config.json 的 templates 节）。"
            "该规则不会发送任何告警，请补齐模板后重试。".format(rule_name)
        )

    cached_dt_fmt = None

    # 说明：监控进程每轮会**重写**结果文件，按偏移量增量读取会漏掉被改写
    # 的头部内容，因此这里保持整文件扫描（单文件仅数十行，代价可接受）。
    for data_file, mtime in file_stats:
        if (now_ts - mtime) > active_interval:
            continue
        cached_dt_fmt = _parse_data_file(
            data_file, config, rule, template, rule_name, cached_dt_fmt, content_valid_sec, now_ts
        )

    _finalize_run(now_ts)


def _finalize_run(now_ts: float) -> None:
    """扫描收尾：清理过期键（防状态文件无限增长）+ 状态落盘。

    评审 P2-4：prune 掉的键要登记到 ``_dropped_keys``，否则合并写盘时
    会把磁盘上这些过期键又捞回来，状态文件只增不减。
    """
    state = _open_state()
    before = set(state)
    _ds().prune_state(state, now_ts)
    _dropped_keys.update(before - set(state))
    _flush_state()
    # OCR：_dirty_keys/_dropped_keys 只累加从不清空——进程被当模块复用
    # 时，上一轮残留的 touched 键会用陈旧内存值覆盖磁盘上其他规则进程
    # 刚写的状态，dropped 键被反复删除。保存成功（或失败已登记）后清空。
    _dirty_keys.clear()
    _dropped_keys.clear()


def mode_direct_trigger(args: argparse.Namespace, config: dict[str, Any]) -> None:
    """模式二：手动/直接触发"""
    templates = config.get("templates", {})
    template = templates.get(args.rule)
    if not template:
        raise ConfigParseError(
            "模板 '{}' 未定义（config.json 的 templates 节），无法生成告警内容。".format(args.rule)
        )

    data_context: dict[str, str] = {}
    if args.params:
        for item in args.params:
            if "=" in item:
                key, value = item.split("=", 1)
                data_context[key] = value

    if "event_time" not in data_context:
        data_context["event_time"] = format_timestamp("%Y-%m-%d %H:%M:%S")

    try:
        alert_msg = template.format(**data_context)
        safe_print("直接触发告警: {}".format(args.rule))
        ok, out = call_send_sms(alert_msg, config.get("channel", ""), config.get("code", ""))
        safe_print(" -> 结果: {}".format("成功" if ok else "失败 {}".format(out)))
        if not ok:
            _send_failures.append("直接触发 {}: 短信通道返回失败 {}".format(args.rule, out))
    except (
        KeyError,
        IndexError,
        AttributeError,
        ValueError,
        TypeError,
        OSError,
        XhmError,
    ) as exc:
        safe_print("执行异常: {}".format(exc))
        _send_failures.append("直接触发 {}: 执行异常 {}".format(args.rule, exc))


@safe_main
def main() -> None:
    """main"""
    from common.output import create_formatter

    # 每次运行清空（同进程内被当模块复用时不继承上一轮失败）
    _send_failures.clear()
    parser = argparse.ArgumentParser(description="通用告警下发工具")
    # 2026-09-05：单横线为主（兼容历史用法），双横线为别名（防横线数量混淆）
    parser.add_argument("-rule", "--rule", required=True, help="规则或模板标识")
    parser.add_argument("-file", "--file", help="手动指定数据文件路径")
    parser.add_argument("-params", "--params", nargs="*", help="手动触发模式参数")
    parser.add_argument("-config", "--config", help="手动指定 JSON 配置文件路径")
    parser.add_argument("-sep", "--sep", default="|", help="日志字段分隔符")
    parser.add_argument(
        "--json", action="store_true", dest="json_mode", help="以 JSON 格式输出结果"
    )
    args = parser.parse_args()
    fmt = create_formatter(json_mode=args.json_mode, command="alert")

    # 启动调试日志
    cmd_path = _get_sendsms_command()
    _log_alert(
        "[START] rule={} params={} sendsms_cmd={} cwd={} PATH={}".format(
            args.rule, args.params, cmd_path, os.getcwd(), os.environ.get("PATH", "")[:500]
        )
    )

    # -config 显式给出时统一按 common.config_path 解析（当前目录优先，
    # 裸文件名回退模块目录/仓库根，路径写错立刻报错而不是回落到默认配置）；
    # 未给出时沿用 framework.yaml → 脚本目录 → CWD 的默认查找。
    config_data = load_config(
        find_config(
            resolve_config_path(
                args.config,
                module_file=__file__,
                label="告警配置文件",
                usage="xhm alert -rule <规则> [-config 配置文件路径]",
                required=False,
            )
        )
    )

    if args.params:
        mode_direct_trigger(args, config_data)
    else:
        mode_file_parsing(args, config_data)

    _flush_state()  # 评审 P1-12：兜底保存去重状态（覆盖提前返回路径）

    _log_alert("[END] rule={}".format(args.rule))
    # 发送失败必须非零退出：否则「短信通道挂了一天」和「今天没有异常」对
    # cron/监控自身的巡检完全等价，末端静默是最难发现的一类失效。
    if _send_failures:
        fmt.add_error("{} 条告警未送达（短信通道或模板异常）".format(len(_send_failures)))
        for item in _send_failures[:5]:
            safe_print("[!] 未送达: {}".format(item))
        if len(_send_failures) > 5:
            safe_print("[!] 另有 {} 条未送达".format(len(_send_failures) - 5))
    fmt.success("告警处理完成", data={"rule": args.rule})
    exit_code = fmt.output_result()
    if exit_code:
        sys.exit(exit_code)


if __name__ == "__main__":
    main()


# ============================================================
# cli.py 唯一路由自注册（评审 #2）：import 时注册；
# 脚本模式（python3 xxx.py）运行时由 __main__ guard 跳过
# ============================================================
if __name__ != "__main__":
    from common.entrypoint import register_module_entry

    register_module_entry("alert")
