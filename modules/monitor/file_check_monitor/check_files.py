#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
check_files.py - 文件存在性监控（配置驱动）

通过 config.json 描述每条检查规则（目录、模式、期望数量、比较运算符），
支持本地 glob 检查与远程 Ansible 检查。结果以 JSON 行文件输出，
供 modules/alert/sendsms/alert.py 扫描并触发短信告警。

规则字段（config.json 数组）：
  - enabled:     是否启用（true/false）
  - name:        检查项中文名（用于告警文案）
  - app_name:    应用标识（与告警模板 {app_name} 对齐）
  - target:      目标主机；空字符串=本地检查。远程必须写「清单里的单台主机」，
                 推荐主机别名（如 jara1），不要写裸 IP —— Ansible 的 hosts
                 pattern 只匹配清单主机名，IP 只是 ansible_host 属性。
                 组名只在组内仅一台主机时可用，多台会直接判环境异常。
  - check_dir:   被检查目录
  - pattern:     glob 模式，支持 {date} 占位符（%Y%m%d，日期由 date_days_ago 决定）
  - date_days_ago: 文件名里的日期是「几天前」，默认 1（昨天）。填 0 表示文件名带
                 当天日期（用于判断"今天有没有跑"）
  - not_before:  判定起始时刻 HH:MM（可选）。当前时间早于该时刻且文件数不足时，
                 不判异常，只记 `deferred=true` 与当前数量 —— 业务每天跑两次、
                 上午或下午不固定，白天检查时文件还没生成属正常现象。
                 格式写错（非 HH:MM）会打印告警并按「不设门槛」处理。
  - expected:    期望文件数
  - operator:    比较运算符（==|>=|<=|>|<|!=，默认 ==）

同一条 target 下的多条规则会合并成「一次 Ansible 调用」执行（远程命令内用
@@XHM_RULE_n@@ / @@XHM_FILE@@ / @@XHM_NODIR@@ 标记分段），实现见 remote_batch.py。

status 字段（常量见 common/status.py）：
  - "1" = 正常
  - "0" = 业务异常（文件数量不符合预期）
  - "2" = 环境异常（目录不可达 / target 解析失败 / 执行异常）

结果行还带 ``deferred``（未到判定时刻）与 ``actual_files_preview``（前 5 个文件名，
给短信模板用；``actual_files`` 是完整列表，供程序消费）。

输出文件按天归档为 ``output/file_check_<日期>.txt``，超过
``check_files.output_retention_days``（默认 7）天的历史文件会在每次运行后清理。

用法：
  python -m xhm check-files                  # 默认本地检查
  python -m xhm check-files --json           # JSON 输出
  python -m xhm check-files /path/cfg.json   # 自定义配置
"""

from __future__ import annotations

import argparse
import glob as glob_mod
import json
import os
import sys
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Callable

from common.config_path import resolve_config_path
from common.status import STATUS_BIZ_FAIL, STATUS_ENV_FAIL, STATUS_OK, label
from common.utils import safe_main, safe_print

if TYPE_CHECKING:
    from common.output import OutputFormatter

# 比较运算符映射
_OPS: dict[str, Callable[[int, int], bool]] = {
    "==": lambda a, b: a == b,
    ">=": lambda a, b: a >= b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    "<": lambda a, b: a < b,
    "!=": lambda a, b: a != b,
}

# 短信里展示的文件名数量上限（21 个分片全列会把短信撑爆）
_PREVIEW_LIMIT = 5


# ============================================================
# 配置加载
# ============================================================


def _load_rules(config_path: str | None) -> list[dict[str, Any]]:
    """加载 config.json 中的检查规则，过滤 enabled=true 的项并做字段体检。

    Raises:
        FileNotFoundError: 配置文件不存在
        ValueError: 内容不是数组
        ValidationError: **一条启用规则都没有**

    关于最后一条：0 条规则在巡检场景下没有正当用途，只有两种来源——配置被
    清空，或所有规则被改成 enabled=false。原来的行为是继续往下走：写出一个
    0 行的结果文件（**覆盖掉当天的真实巡检结果**），然后异常数 0 → 退出码 0
    → cron 认为「巡检通过」。两者叠加的结果是：文件缺失不再被发现，而告警
    读到的还是一份空文件。宁可报错，也不能假装检查过。
    """
    from common.exceptions import ValidationError
    from modules.monitor.file_check_monitor.config import CONFIG_JSON

    path = config_path or str(CONFIG_JSON)
    if not os.path.exists(path):
        raise FileNotFoundError("配置文件不存在: {}".format(path))
    with open(path, "r", encoding="utf-8") as f:
        rules = json.load(f)
    if not isinstance(rules, list):
        raise ValueError("配置文件必须是 JSON 数组: {}".format(path))
    enabled = [r for r in rules if r.get("enabled", True)]
    if not enabled:
        raise ValidationError(
            "配置 {} 未启用任何规则（数组为空或全部 enabled=false）。"
            "已中止，未覆盖已有巡检结果；请检查配置。".format(path)
        )
    _warn_rule_fields(enabled)
    return enabled


def _warn_rule_fields(rules: list[dict[str, Any]]) -> None:
    """规则字段体检：配置写错时立刻提示，而不是等到某天才静默误判。

    运行时这类规则会被判 ``status=2``（配置错误），提示只在这里打印一次，
    避免每条规则每次都刷屏。
    """
    for rule in rules:
        error = _rule_config_error(rule)
        if error:
            safe_print("[!] 规则 {} 配置有误: {}".format(rule.get("name", "<未命名>"), error))
            continue
        # not_before 写错只告警并按「不设门槛」处理（模块文档约定），
        # 不能升级成 status=2 把一条提示性写法变成环境异常告警。
        raw = str(rule.get("not_before", "") or "").strip()
        if raw and _defer_threshold(rule) is None:
            safe_print(
                "[!] 规则 {} 的 not_before 格式非法: {}（应为 HH:MM），已按不设门槛处理".format(
                    rule.get("name", "<未命名>"), raw
                )
            )


def _rule_config_error(rule: dict[str, Any]) -> str | None:
    """检查单条规则的字段合法性，返回错误描述（合法返回 None）。

    这里只判「会让核心判断失效」的字段：check_dir / pattern / expected /
    operator，命中即 ``status=2``（环境/配置异常）。

    ``expected`` 缺失或非整数不能按 0 处理：文件数为 0 时 ``0 == 0`` 会被判
    「正常」，把配置错误变成假阴性；配置里没写 expected 同样按缺项报错，
    否则运行时又被当成「期望 0 个文件」。

    ``not_before`` 不在此列：它只是可选的判定门槛，格式写错时降级为「不设门槛」
    仍能正确比对文件数，按模块文档约定只告警（见 :func:`_warn_rule_fields`）。
    """
    for field in ("check_dir", "pattern"):
        value = rule.get(field)
        if not isinstance(value, str) or not value.strip():
            return "缺少必填项 {}（非空字符串）".format(field)

    operator = rule.get("operator", "==")
    if operator not in _OPS:
        return "operator 非法: {}（可选 {}）".format(operator, "|".join(_OPS))

    expected = rule.get("expected")
    if expected is None:
        return "缺少必填项 expected（期望文件数）"
    try:
        int(expected)
    except (TypeError, ValueError):
        return "expected 不是整数: {}".format(expected)
    return None


# ============================================================
# 检查逻辑
# ============================================================


def _format_pattern(pattern: str, date_str: str) -> str:
    """替换模式中的 {date} 占位符为规则对应的日期。"""
    return pattern.replace("{date}", date_str)


def _rule_date(rule: dict[str, Any], now: datetime) -> str:
    """计算规则用于文件名匹配的日期。

    本项目的落地文件按**数据日期**命名：今天的批次产出的是昨天日期的文件
    （11-11 跑出 ``_20261110``）。因此默认 ``date_days_ago: 1`` 查的正是
    「今天应该产出的那份」——今天没跑，这个文件就不存在，据此告警。

    - ``date_days_ago: 1``（默认）—— 文件名日期是昨天（数据日期）
    - ``date_days_ago: 0`` —— 文件名日期是今天（当天落地、当天命名）
    """
    raw = rule.get("date_days_ago", 1)
    try:
        days_ago = int(raw)
    except (TypeError, ValueError):
        days_ago = 1
    return (now - timedelta(days=days_ago)).strftime("%Y%m%d")


def _resolve_target(target: str) -> tuple[str | None, str]:
    """把 target 字段解析为 (Ansible 目标表达式, 结果里展示的主机标签)。

    空字符串=本地（目标为 None）。远程解析规则统一在
    ``common.host_target.resolve_host_target``：别名原样、组名仅允许单台、
    IP 反查别名（裸 IP 不是清单主机名，直接传会 ``no hosts matched``）。

    Raises:
        ValueError: target 无法解析，或解析出多台主机（本模块要求单主机）
    """
    if not target or not target.strip():
        return None, "local"

    from common.host_target import resolve_host_target

    return resolve_host_target(target)


def _check_local(full_pattern: str) -> tuple[list[str], str | None]:
    """本地 glob 检查。返回 (匹配文件列表, 错误信息)。"""
    files = sorted(glob_mod.glob(full_pattern))
    return files, None


def _defer_threshold(rule: dict[str, Any]) -> time | None:
    """解析 ``not_before``（HH:MM）判定起始时刻，非法或未配置返回 None。

    非法值的提示统一在 :func:`_warn_rule_fields`（规则加载阶段）打印，
    这里保持静默，避免每条规则重复刷屏。
    """
    raw = str(rule.get("not_before", "") or "").strip()
    if not raw:
        return None
    try:
        hour, minute = raw.split(":")
        return time(int(hour), int(minute))
    except (TypeError, ValueError):
        return None


def _is_deferred(rule: dict[str, Any], now: datetime) -> bool:
    """当前时刻是否早于规则的判定起始时刻。

    业务每天跑两次、上午或下午不一定，白天检查时文件还没生成属于正常现象。
    ``not_before`` 之前不判「缺文件」，只记录当前数量，避免固定误报；
    到点之后仍然缺文件，才是真正的「今天没跑」。
    """
    threshold = _defer_threshold(rule)
    return threshold is not None and now.time() < threshold


def _norm_expected(rule: dict[str, Any]) -> int:
    """期望文件数（非整数按 0 处理，与加载阶段的提示保持一致）。"""
    try:
        return int(rule.get("expected", 0))
    except (TypeError, ValueError):
        return 0


def _norm_operator(rule: dict[str, Any]) -> str:
    """比较运算符（未知按 ``==`` 处理，避免比较与提示口径不一致）。"""
    operator = rule.get("operator", "==")
    return operator if operator in _OPS else "=="


def _evaluate(rule: dict[str, Any], file_count: int) -> tuple[str, str]:
    """比较文件数与期望值。返回 (status, message)。"""
    expected = _norm_expected(rule)
    operator = _norm_operator(rule)
    cmp_fn = _OPS[operator]
    if cmp_fn(file_count, expected):
        return STATUS_OK, "正常"
    return STATUS_BIZ_FAIL, "文件数 {} {} 期望 {}".format(file_count, operator, expected)


def _files_preview(files: list[str]) -> str:
    """前 N 个文件名（+总数），供短信模板展示。"""
    names = [os.path.basename(name) for name in files]
    if not names:
        return "(无)"
    if len(names) <= _PREVIEW_LIMIT:
        return ", ".join(names)
    return "{}, ... 等 {} 个".format(", ".join(names[:_PREVIEW_LIMIT]), len(names))


def _build_result_row(
    rule: dict[str, Any],
    now_str: str,
    host_label: str,
    files: list[str],
    status: str,
    message: str,
    check_date: str = "",
    deferred: bool = False,
) -> dict[str, Any]:
    """构造单行 JSON 结果。"""
    return {
        "event_time": now_str,
        "app_name": rule.get("app_name", ""),
        "name": rule.get("name", ""),
        "ip": host_label,
        "status": status,
        "message": message,
        "deferred": deferred,
        "check_date": check_date,
        "file_count": len(files),
        "expected_count": _norm_expected(rule),
        "operator": _norm_operator(rule),
        "actual_files": [os.path.basename(f) for f in files],
        "actual_files_preview": _files_preview(files),
        "module": "file_check_monitor",
    }


def _prepare_context(rule: dict[str, Any], now: datetime) -> dict[str, Any]:
    """计算单条规则的检查上下文（日期、模式、完整 glob）。"""
    check_date = _rule_date(rule, now)
    # 配置写 null 时 .get(key, "") 会返回 None，后续 replace/isdir 直接抛
    # AttributeError/TypeError；这里统一兜底成空串，由 _rule_config_error 报缺项。
    pattern = _format_pattern(str(rule.get("pattern") or ""), check_date)
    check_dir = str(rule.get("check_dir") or "")
    return {
        "check_date": check_date,
        "check_dir": check_dir,
        "pattern": pattern,
        "full_pattern": os.path.join(check_dir, pattern),
        "label": "local",
    }


# ============================================================
# 规则执行
# ============================================================


def _collect_local(context: dict[str, Any]) -> tuple[list[str], str | None, str, str]:
    """本地规则：先判目录可达性，再 glob。

    OCR 批次二十七：删除从未被读取的 ``rule`` 参数（存储上下文已由
    ``context`` 提供），避免调用方误以为本函数会用到规则字段。
    """
    check_dir = context["check_dir"]
    if not os.path.isdir(check_dir):
        return [], "目录不可达: {}".format(check_dir), context["label"], context["check_date"]
    try:
        files, err = _check_local(context["full_pattern"])
    except OSError as exc:
        return [], "执行异常: {}".format(exc), context["label"], context["check_date"]
    return files, err, context["label"], context["check_date"]


def _collect_remote(
    remote_groups: dict[str, list[tuple[int, dict[str, Any]]]],
    collected: dict[int, tuple[list[str], str | None, str, str]],
    json_mode: bool,
) -> None:
    """远程规则：同一 target 的多条规则合并成一次 Ansible 调用。

    性能（评审 P2-6）：同主机的规则已合并，但不同主机之间原先串行执行，
    每台 2~5s 的 ansible 启动开销会线性叠加。这里按主机并发，并发度取
    ``get_dynamic_parallel_count()``（有上限，避免打爆控制机）。
    """
    from modules.monitor.file_check_monitor.remote_batch import check_remote_batch

    def _run_one(
        target: str, items: list[tuple[int, dict[str, Any]]]
    ) -> list[tuple[int, tuple[list[str], str | None]]]:
        """跑一台主机，返回 [(规则下标, (文件列表, 错误))]。"""
        try:
            batch = check_remote_batch(target, items, quiet=json_mode)
        except Exception as exc:  # 单台异常不影响其他主机
            return [(index, ([], "执行异常: {}".format(exc))) for index, _ in items]
        return [(index, batch.get(index, ([], "未获取到远程输出"))) for index, _ in items]

    def _store(index: int, files: list[str], err: str | None, context: dict[str, Any]) -> None:
        """归位单条结果（目录不可达时补上可读目录名）。"""
        if err and "目录不可达" in err:
            err = "目录不可达: {}".format(context["check_dir"])
        collected[index] = (files, err, context["label"], context["check_date"])

    if len(remote_groups) == 1:
        # 单台主机无需线程开销
        for target, items in remote_groups.items():
            results = _run_one(target, items)
            for (index, (files, err)), (_idx, context) in zip(results, items, strict=False):
                _store(index, files, err, context)
        return

    from concurrent.futures import ThreadPoolExecutor, as_completed

    from common.utils import get_dynamic_parallel_count

    workers = max(1, min(len(remote_groups), get_dynamic_parallel_count()))
    if not json_mode:
        safe_print("[i] 远程检查 {} 台主机，并发 {}".format(len(remote_groups), workers))

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(_run_one, target, items): (target, items)
            for target, items in remote_groups.items()
        }
        for future in as_completed(futures):
            _target, items = futures[future]
            try:
                results = future.result()
            # 单主机采集异常不能中断整轮，转为该主机的失败结果。
            except Exception as exc:
                results = [(index, ([], "执行异常: {}".format(exc))) for index, _ in items]
            for (index, (files, err)), (_idx, context) in zip(results, items, strict=False):
                _store(index, files, err, context)


def _collect_results(
    rules: list[dict[str, Any]], now: datetime, json_mode: bool
) -> dict[int, tuple[list[str], str | None, str, str]]:
    """执行全部规则的采集阶段，返回 {下标: (文件, 错误, 标签, 检查日期)}。"""
    collected: dict[int, tuple[list[str], str | None, str, str]] = {}
    remote_groups: dict[str, list[tuple[int, dict[str, Any]]]] = {}

    for index, rule in enumerate(rules):
        context = _prepare_context(rule, now)
        try:
            target, host_label = _resolve_target(rule.get("target", ""))
        except ValueError as exc:
            collected[index] = (
                [],
                "target 解析失败: {}".format(exc),
                rule.get("target", ""),
                context["check_date"],
            )
            continue
        context["label"] = host_label

        if target is None:
            collected[index] = _collect_local(context)
        else:
            remote_groups.setdefault(target, []).append((index, context))

    if remote_groups:
        _collect_remote(remote_groups, collected, json_mode)
    return collected


def _build_row(
    rule: dict[str, Any],
    now: datetime,
    now_str: str,
    files: list[str],
    check_date: str,
    host_label: str,
) -> dict[str, Any]:
    """按文件数量判定，并处理「未到判定时刻」的降级。"""
    error = _rule_config_error(rule)
    if error:
        return _build_result_row(
            rule,
            now_str,
            host_label,
            files,
            STATUS_ENV_FAIL,
            "规则配置错误: {}".format(error),
            check_date,
        )

    status, message = _evaluate(rule, len(files))
    # OCR 批次二十七：延后判定只对「文件数不足」生效（文档承诺的语义）。
    # 原实现把所有比较失败都吞掉延后——重复分片（22+）、`!=`/`<=` 规则失败
    # 也会被静默降级；且 `!=` 语义上永远不该延后。补充方向判断：
    # 仅实际数量少于期望（`>`/`>=` 语义下即「尚未生成」）才延后。
    deferred = status != STATUS_OK and _is_deferred(rule, now) and len(files) < _norm_expected(rule)
    if deferred:
        # 未到判定时刻：不告警，但把当前数量写进 message，便于回溯
        message = "未到判定时刻（{} 前不判定）；当前文件数 {}，期望 {} {}".format(
            rule.get("not_before"), len(files), _norm_operator(rule), _norm_expected(rule)
        )
        status = STATUS_OK
    return _build_result_row(
        rule, now_str, host_label, files, status, message, check_date, deferred
    )


def _run_rules(
    rules: list[dict[str, Any]], now: datetime, now_str: str, json_mode: bool
) -> list[dict[str, Any]]:
    """执行全部规则并返回结果行（保持 config.json 中的规则顺序）。"""
    collected = _collect_results(rules, now, json_mode)

    rows: list[dict[str, Any]] = []
    for index, rule in enumerate(rules):
        files, err, host_label, check_date = collected[index]
        if err:
            row = _build_result_row(rule, now_str, host_label, [], STATUS_ENV_FAIL, err, check_date)
        else:
            row = _build_row(rule, now, now_str, files, check_date, host_label)
        rows.append(row)
        _print_row(row, json_mode)
    return rows


# ============================================================
# 输出
# ============================================================


def _print_row(row: dict[str, Any], json_mode: bool) -> None:
    """文本模式打印单行结果（JSON 模式下静默，避免污染 JSON 输出）。"""
    if json_mode:
        return
    tag = "待生成" if row.get("deferred") else label(row["status"])
    safe_print(
        "  [{}] {}: 文件数={} 期望={} {}".format(
            tag, row["name"], row["file_count"], row["expected_count"], row["message"]
        )
    )


def _finalize_results(
    fmt: "OutputFormatter", rows: list[dict[str, Any]], out_path: str, json_mode: bool
) -> None:
    """Publish file-check summary and exit with the matching status code."""
    abnormal = sum(1 for row in rows if row["status"] != STATUS_OK)
    fmt.set_data(
        {
            "total": len(rows),
            "abnormal": abnormal,
            "output_file": out_path,
            "checks": rows,
        }
    )
    if not json_mode:
        suffix = "" if abnormal == 0 else " (存在 {} 项异常)".format(abnormal)
        safe_print("[+] 监控完成" + suffix)
    if json_mode and abnormal > 0:
        # 评审 P3-8：走公开 API，不再直接改 formatter 的私有 _data
        fmt.add_error("存在 {} 项异常".format(abnormal))
    exit_code = fmt.output_result()
    sys.exit(1 if abnormal > 0 else exit_code)


# ============================================================
# 主入口
# ============================================================


@safe_main
def main() -> None:
    """主入口：解析参数、加载规则、执行检查、输出结果。"""
    parser = argparse.ArgumentParser(description="文件存在性监控")
    parser.add_argument("config", nargs="?", help="自定义配置文件路径（默认 config.json）")
    parser.add_argument(
        "--json", action="store_true", dest="json_mode", help="以 JSON 格式输出结果"
    )
    args = parser.parse_args()

    from common.output import create_formatter
    from modules.monitor.file_check_monitor.config import OUTPUT_RETENTION_DAYS

    fmt = create_formatter(json_mode=args.json_mode, command="check-files")

    # 入口取一次时间，全程复用（避免跨午夜不一致）
    now = datetime.now()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    # 输出文件仍按「昨天」归档（与 alert 模块的 glob 对齐）；
    # 每条规则实际匹配的日期由 date_days_ago 决定，写在结果的 check_date 字段
    date_str = (now - timedelta(days=1)).strftime("%Y%m%d")

    rules = _load_rules(
        resolve_config_path(
            args.config,
            module_file=__file__,
            label="规则配置文件",
            usage="xhm check-files <配置文件路径> [--json]",
            # 未指定时保留框架默认值（check_files.config_json → 模块目录 config.json），
            # 现有 cron 全都这么调，强制必填会直接打断监控
            required=False,
        )
    )
    fmt.info(
        "文件存在性监控开始: {} | 启用规则数: {} | 输出归档日期: {}".format(
            now_str, len(rules), date_str
        )
    )

    rows = _run_rules(rules, now, now_str, args.json_mode)
    from modules.monitor.file_check_monitor.output_store import (
        prune_outputs,
        write_results,
    )

    out_path = write_results(rows, date_str)
    prune_outputs(OUTPUT_RETENTION_DAYS)
    fmt.info("结果已写入: {}".format(out_path))
    _finalize_results(fmt, rows, out_path, args.json_mode)


if __name__ == "__main__":
    main()


# ============================================================
# cli.py 唯一路由自注册（评审 #2）：import 时注册；
# 脚本模式（python3 xxx.py）运行时由 __main__ guard 跳过
# ============================================================
if __name__ != "__main__":
    from common.entrypoint import register_module_entry

    register_module_entry("check-files")
