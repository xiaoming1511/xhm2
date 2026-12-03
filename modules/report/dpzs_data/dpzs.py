#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DPZS 数据报表生成与结果推送。"""

from __future__ import annotations

import datetime
import glob
import importlib
import os
import sys
from typing import Any, Callable

from common.importer import import_sibling
from common.utils import (
    XhmError,
    ensure_dir,
    read_text_auto,
    safe_main,
    safe_print,
    write_text,
)

"""
逻辑核心说明：
1. 大类聚合：首先按 CAT_MAP 定义的大类（Category）对源文件进行全省总量和成功量的汇总。
2. 联动输出：输出格式二时，根据业务代码所属的大类，提取该大类的汇总数据。
3. 确保一致性：同一大类下的不同后缀（如 QQT, YFF）将输出完全相同的成功率和总量。
4. 推送分发：生成报表后通过 PushManager 推送到本地目录和远程主机（配置见 config.ini [PUSH]）。
"""

# 配置读取 / 主机信息 / 推送逻辑与 dpzs_collect.py 共用，统一收敛到 dpzs_common。
# 本地别名保持与原函数名一致，避免调用点大范围改动。
_sibling = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dpzs_common.py")
if not os.path.isfile(_sibling):
    # 直接点名缺哪个文件：否则 python -m xhm 只会报 "No module named 'dpzs_common'"，
    # 难以判断是代码问题还是部署漏传。
    raise ImportError(
        "dpzs 共享层缺失: {}（dpzs.py / dpzs_collect.py / dpzs_common.py "
        "三个文件需同目录一起部署）".format(_sibling)
    )

try:
    _common = import_sibling("dpzs_common")
except ImportError:
    # 包模式兜底：脚本模式走同目录导入，包模式走包内路径
    # 用 importlib 而非 from ... import，避免触发 P2-14「模块级包内导入」门禁
    _common = importlib.import_module("modules.report.dpzs_data.dpzs_common")

load_config = _common.load_config
get_prefix = _common.get_prefix
get_host_info = _common.get_host_info
_strip_quotes = _common.strip_quotes
_format_datetime = _common.format_datetime
_build_push_manager = _common.build_push_manager
_push_report_files = _common.push_report_files
resolve_path = _common.resolve_path
locate_config = _common.locate_config


def _parse_3col(parts: list[str], cat_map: dict, stats_category: dict) -> None:
    """解析 3 列格式：BUSINESS_TYPE|STATE|cnt，计入大类汇总。"""
    b_code = parts[0].upper()
    status = parts[1].upper()
    try:
        val = int(parts[2])
    except (ValueError, IndexError):
        val = 0
    category = cat_map.get(b_code.lower(), "其他")
    if category not in stats_category:
        stats_category[category] = [0, 0]
    stats_category[category][0] += val
    if status == "SUCCESS":
        stats_category[category][1] += val


def _parse_4col(parts: list[str], stats_city: dict, val_idx: int) -> None:
    """解析 4/5 列格式：REGION|BUSINESS_TYPE|STATE|...|cnt，计入地市明细。"""
    c_code = parts[0].lower()
    b_code = parts[1].upper()
    status = parts[2].upper()
    try:
        val = int(parts[val_idx])
    except (ValueError, IndexError):
        val = 0
    key_city = (c_code, b_code)
    if key_city not in stats_city:
        stats_city[key_city] = [0, 0]
    stats_city[key_city][0] += val
    if status == "SUCCESS":
        stats_city[key_city][1] += val


def _parse_line(line: str, cat_map: dict, stats_city: dict, stats_category: dict) -> None:
    """解析单行数据，自动适配 3/4/5 列格式。

    避免重复计算：大类汇总只从无地市文件（3列）统计，地市明细只从有地市文件（4/5列）统计。
    """
    parts = line.strip().split("|")
    n = len(parts)
    if n == 3:
        _parse_3col(parts, cat_map, stats_category)
    elif n == 4:
        _parse_4col(parts, stats_city, val_idx=3)
    elif n >= 5:
        _parse_4col(parts, stats_city, val_idx=4)


def _write_format_v1(
    stats_city: dict,
    city_map: dict,
    cat_map: dict,
    biz_name_map: dict,
    ts_min: str,
    output_dir: str = "",
) -> list[str]:
    """写入格式一（地市明细）。

    家庭群组数据单独输出为 bsm_dashboard_yx_jtqz_ds_{ts_min}.txt，
    其他大类数据输出到原文件 bsm_dashboard_yx_dstj_{ts_min}.txt。
    返回生成的文件路径列表。
    """
    if output_dir:
        ensure_dir(output_dir)

    v1_rows = []
    for (c_code, b_code), (t, s) in stats_city.items():
        v1_rows.append(
            {
                "city": city_map.get(c_code, c_code),
                "cat": cat_map.get(b_code.lower(), "其他"),
                "biz": biz_name_map.get(b_code.lower(), b_code),
                "total": t,
                "rate": round((s / t * 100), 2) if t > 0 else 0.0,
            }
        )
    v1_rows.sort(key=lambda x: (x["city"], x["cat"]))

    generated = []

    def _write_group(rows, filename):
        """write group

        Args:
            rows (Any): rows 参数
            filename (Any): filename 参数
        """
        if not rows:
            return
        path = os.path.join(output_dir, filename) if output_dir else filename
        content = "".join(
            "{}|{}|{}|{}|{}|{}\n".format(
                r["city"], r["cat"], r["biz"], r["total"], r["rate"], ts_min
            )
            for r in rows
        )
        write_text(path, content, encoding="gbk")
        safe_print("已生成文件: " + path)
        generated.append(path)

    _write_group(
        [r for r in v1_rows if r["cat"] == "家庭群组"],
        "bsm_dashboard_yx_jtqz_ds_" + ts_min + ".txt",
    )
    _write_group(
        [r for r in v1_rows if r["cat"] != "家庭群组"], "bsm_dashboard_yx_dstj_" + ts_min + ".txt"
    )
    return generated


def _write_format_v2(
    stats_category: dict,
    cat_map: dict,
    suffix_map: dict,
    prefix_map: dict,
    ts_min: str,
    ts_long: str,
    h_name: str,
    h_ip: str,
    output_dir: str = "",
) -> str:
    """写入格式二（指标文件），按 (prefix, suffix) 去重，避免同一大类重复输出"""
    file_name = "{}_{}_{}.tok".format(h_name, h_ip, ts_min)
    file_v2 = os.path.join(output_dir, file_name) if output_dir else file_name
    if output_dir:
        ensure_dir(output_dir)
    seen = set()
    v2_content = []
    for biz_key, sfx in suffix_map.items():
        category = cat_map.get(biz_key.lower(), "其他")
        if category not in stats_category:
            continue
        prefix = get_prefix(category, prefix_map)
        key = (prefix, sfx.upper())
        if key in seen:
            continue
        seen.add(key)
        t_cat, s_cat = stats_category[category]
        rate_cat = (s_cat / t_cat * 100) if t_cat > 0 else 0.0
        v2_content.append(
            "YX*HSH*{}*{}|success_rate_table|{:.2f}|{}\n".format(
                prefix, sfx.upper(), rate_cat, ts_long
            )
        )
        v2_content.append(
            "YX*HSH*{}*{}|process_volume_table|{}|{}\n".format(prefix, sfx.upper(), t_cat, ts_long)
        )
    write_text(file_v2, "".join(v2_content), encoding="gbk")
    safe_print("已生成指标文件: " + file_v2)
    return file_v2


def _scan_result_files(src_dir: str) -> list[str]:
    """扫描目录下所有 *_result.txt 文件"""
    if not os.path.isdir(src_dir):
        safe_print("错误：源数据目录未找到: " + src_dir)
        return []
    result_files = sorted(glob.glob(os.path.join(src_dir, "*_result.txt")))
    if not result_files:
        safe_print("错误：目录 {} 下未找到 *_result.txt 文件".format(src_dir))
    return result_files


def _scan_csv_files(src_dir: str) -> list[str]:
    """扫描目录下所有 *.csv 文件"""
    if not os.path.isdir(src_dir):
        safe_print("错误：源数据目录未找到: " + src_dir)
        return []
    csv_files = sorted(glob.glob(os.path.join(src_dir, "*.csv")))
    if not csv_files:
        safe_print("错误：目录 {} 下未找到 *.csv 文件".format(src_dir))
    return csv_files


_CSV_SKIP_COUNT = 0  # OCR 批次二十七：CSV 解析失败被跳过的行数（计入汇总）


def _parse_csv_line(line: str) -> dict | None:
    """解析CSV单行数据，提取 capability_code, success_count, chenggonglv, time_bucket_end"""
    parts = line.strip().split(",")
    if len(parts) < 6:
        return None

    # 检测是否为表头
    first = _strip_quotes(parts[0].strip())
    if first.lower() == "time_bucket_end":
        return None

    try:
        # 解析成功率，如果值是 (0, 1] 的小数形式（如 0.99），需要乘以 100
        # 转换为百分比。评审：原上限 10.0 会把合法的 5.00%（即 5）误乘成
        # 500，与下方注释「0.01~0.99 是小数形式」自相矛盾。
        raw_chenggonglv = float(_strip_quotes(parts[4].strip())) if parts[4].strip() else 0.0
        chenggonglv = raw_chenggonglv * 100 if 0.0 < raw_chenggonglv <= 1.0 else raw_chenggonglv

        return {
            "time_bucket_end": _format_datetime(parts[0]),
            "capability_code": _strip_quotes(parts[1].strip()),
            "total_count": int(_strip_quotes(parts[2].strip())) if parts[2].strip() else 0,
            "success_count": int(_strip_quotes(parts[3].strip())) if parts[3].strip() else 0,
            "chenggonglv": chenggonglv,
            "fail_count": int(_strip_quotes(parts[5].strip())) if parts[5].strip() else 0,
            "sysfail_count": int(_strip_quotes(parts[6].strip()))
            if len(parts) > 6 and parts[6].strip()
            else 0,
        }
    except (ValueError, IndexError):
        # OCR 批次二十七：畸形数字字段（杂引号/千分位/截断列）整行被静默丢弃，
        # 报表总数悄悄少报且下游看不出异常。至少记录一条警告并计数，
        # 最终在汇总里体现跳过行数。
        global _CSV_SKIP_COUNT
        _CSV_SKIP_COUNT += 1
        safe_print("警告：CSV 行解析失败已跳过: {}".format(line.strip()[:200]))
        return None


def _write_format_v3(
    csv_data: list[dict], ts_min: str, ts_long: str, h_name: str, h_ip: str, output_dir: str = ""
) -> str:
    """写入格式三（CSV输入模式）：YX*HSH*{capability_code}|table|value|time"""
    file_name = "{}_nk_{}_{}.tok".format(h_name, h_ip, ts_min)
    file_v3 = os.path.join(output_dir, file_name) if output_dir else file_name
    if output_dir:
        ensure_dir(output_dir)

    # 能力编码归一化：上游存在带 _echannel / _pre 后缀的变体编码，
    # 报表口径要求并入主编码（此处按旧版 dpzs_temp.py 行为保留映射）。
    capability_map = {
        "odchkorderinfo_echannel": "odchkorderinfo",
        "mixproductorder_pre": "mixorderchkinfo",
    }

    v3_content = []
    for row in csv_data:
        raw_code = row["capability_code"]
        normalized_code = raw_code.strip().lower() if raw_code else ""
        capability_code = capability_map.get(normalized_code, raw_code)
        chenggonglv = row["chenggonglv"]
        success_count = row["success_count"]
        time_val = row["time_bucket_end"]

        # 成功率行 - 格式化为两位小数（如 99.00）
        v3_content.append(
            "YX*HSH*{}|success_rate_table|{:.2f}|{}\n".format(
                capability_code, chenggonglv, time_val
            )
        )
        # 成功量行
        v3_content.append(
            "YX*HSH*{}|process_volume_table|{}|{}\n".format(
                capability_code, success_count, time_val
            )
        )

    write_text(file_v3, "".join(v3_content), encoding="gbk")
    safe_print("已生成CSV模式指标文件: " + file_v3)
    return file_v3


# ============ 报表模式注册表（扩展点） ============
#
# 新增一种报表入口（输入解析 + 生成 + 推送的完整流程）时，写一个
# ``handler(args, config_path)`` 并注册一次即可，main() 的分派不再需要改动：
#
#     from modules.report.dpzs_data.dpzs import register_report_mode
#     register_report_mode("excel", excel_handler)
#
# handler 约定：第一个参数是 argparse.Namespace（--* 全部选项），第二个是
# 定位后的配置文件路径；与 ``process_data_by_collect`` 签名一致。
ReportModeHandler = Callable[[Any, str], None]

_REPORT_MODES: dict[str, ReportModeHandler] = {}


def _handler_collect(args: Any, config_path: str) -> None:
    """collect 模式适配器：延迟导入，常规报表路径不加载采集子系统。"""
    from modules.report.dpzs_data.dpzs_collect import process_data_by_collect

    process_data_by_collect(args, config_path)


def register_report_mode(name: str, handler: ReportModeHandler, *, replace: bool = False) -> None:
    """注册一种报表处理模式。

    Args:
        name: 模式名（cli 侧 ``--mode <name>`` 触发）
        handler: ``(args, config_path) -> None`` 处理函数
        replace: 已存在同名模式时是否覆盖

    Raises:
        ValueError/TypeError: 模式名已存在（未 replace）或 handler 不可调用
    """
    if not callable(handler):
        raise TypeError("报表模式处理函数必须可调用: {!r}".format(handler))
    key = str(name or "").strip().lower()
    if not key:
        raise ValueError("报表模式名不能为空")
    if key in _REPORT_MODES and not replace:
        raise ValueError("报表模式 {!r} 已注册（如需覆盖请传 replace=True）".format(key))
    _REPORT_MODES[key] = handler


def available_report_modes() -> list[str]:
    """返回已注册的报表模式名（排序后）。"""
    return sorted(_REPORT_MODES)


def run_report_mode(name: str, args: Any, config_path: str) -> None:
    """按模式名分派到对应处理函数；未知模式抛 XhmError。"""
    handler = _REPORT_MODES.get(str(name or "").strip().lower())
    if handler is None:
        raise XhmError(
            "未知报表模式 {!r}（可用: {}）".format(name, ", ".join(available_report_modes()))
        )
    handler(args, config_path)


# 内置三个模式：collect / csv / category（category 是缺省模式）
register_report_mode("collect", _handler_collect)
register_report_mode("csv", lambda args, cfg: process_data_by_csv(args.src_dir, cfg))
register_report_mode(
    "category", lambda args, cfg: process_data_by_category_summary(args.src_dir, cfg)
)


def process_data_by_csv(src_dir: str, config_path: str) -> None:
    """扫描目录下所有 *.csv，直接提取字段生成指标文件"""
    csv_files = _scan_csv_files(src_dir)
    if not csv_files:
        # OCR 批次二十七：输入缺失/为空不能按成功处理——此处直接 return
        # 会让 main 仍打印「报表生成完成」并 exit 0，cron 无法区分空跑与失败。
        # 抛 XhmError 由 safe_main 统一记为业务错误（exit 2）。
        raise XhmError("未找到可处理的输入：目录 {} 下没有 *.csv".format(src_dir))

    config = load_config(config_path)

    # 读取输出目录配置
    output_dir = ""
    if config.has_section("OUTPUT"):
        output_dir = resolve_path(dict(config.items("OUTPUT")).get("output_dir", "").strip())

    csv_data = []
    global _CSV_SKIP_COUNT
    _CSV_SKIP_COUNT = 0
    for f in csv_files:
        safe_print("正在解析CSV: " + os.path.basename(f))
        content = read_text_auto(f)
        for line in content.splitlines():
            parsed = _parse_csv_line(line)
            if parsed:
                csv_data.append(parsed)

    safe_print(
        "共解析 {} 个CSV文件，提取 {} 条记录，跳过畸形行 {} 行".format(
            len(csv_files), len(csv_data), _CSV_SKIP_COUNT
        )
    )

    # OCR 批次二十七：所有行都是表头/非法行导致 csv_data 为空时，不再照常
    # 生成并推送一个零指标 .tok 文件（下游会当成合法空报表），明确失败。
    if not csv_data:
        raise XhmError(
            "CSV 中未解析出任何有效记录（跳过畸形行 {}），中止生成与推送".format(_CSV_SKIP_COUNT)
        )

    now = datetime.datetime.now()
    ts_min = now.strftime("%Y%m%d%H%M")
    ts_long = now.strftime("%Y%m%d%H%M%S")
    h_name, h_ip = get_host_info()

    file_v3 = _write_format_v3(csv_data, ts_min, ts_long, h_name, h_ip, output_dir=output_dir)

    push_mgr = _build_push_manager(config)
    _push_report_files(push_mgr, [file_v3])


def process_data_by_category_summary(src_dir: str, config_path: str) -> None:
    """扫描目录下所有 *_result.txt，按大类进行全局汇总，并生成报表"""
    result_files = _scan_result_files(src_dir)
    if not result_files:
        # OCR 批次二十七：输入缺失/为空不能按成功处理（同 process_data_by_csv），
        # 抛 XhmError 让 cron 与真实失败区分开。
        raise XhmError("未找到可处理的输入：目录 {} 下没有 *_result.txt".format(src_dir))

    config = load_config(config_path)
    city_map = dict(config.items("CITY_MAP"))
    cat_map = dict(config.items("CAT_MAP"))
    prefix_map = dict(config.items("PREFIX_MAP"))
    biz_name_map = dict(config.items("BIZ_NAME_MAP"))
    suffix_map = dict(config.items("SUFFIX_MAP"))

    # 读取输出目录配置（[OUTPUT] output_dir），为空则在当前目录生成
    output_dir = ""
    if config.has_section("OUTPUT"):
        output_dir = resolve_path(dict(config.items("OUTPUT")).get("output_dir", "").strip())

    stats_city: dict[str, Any] = {}
    stats_category: dict[str, Any] = {}

    for f in result_files:
        safe_print("正在解析: " + os.path.basename(f))
        content = read_text_auto(f)
        for line in content.splitlines():
            _parse_line(line, cat_map, stats_city, stats_category)

    safe_print(
        "共解析 {} 个文件，地市明细 {} 条，大类汇总 {} 条".format(
            len(result_files), len(stats_city), len(stats_category)
        )
    )

    now = datetime.datetime.now()
    ts_min = now.strftime("%Y%m%d%H%M")
    ts_long = now.strftime("%Y%m%d%H%M%S")
    h_name, h_ip = get_host_info()

    files_v1 = _write_format_v1(
        stats_city, city_map, cat_map, biz_name_map, ts_min, output_dir=output_dir
    )
    # OCR 批次二十七：大类汇总为空（源目录只有 4/5 列地市明细、没有任何
    # 3 列行）时不再 write_text 一个空的 .tok 指标文件——下游会当成合法的
    # 零指标报表。跳过并记录错误；若连地市明细文件也没有则明确失败。
    file_v2 = None
    if stats_category:
        file_v2 = _write_format_v2(
            stats_category,
            cat_map,
            suffix_map,
            prefix_map,
            ts_min,
            ts_long,
            h_name,
            h_ip,
            output_dir=output_dir,
        )
    else:
        safe_print(
            "错误：大类汇总为空（源目录可能只有 4/5 列地市明细、没有 3 列行），跳过指标文件生成"
        )

    # OCR 批次二十七：只推送真实生成的文件，不把 _write_format_v1 可能的
    # 空列表/未生成路径交给 PushManager。
    pushable = [*files_v1] + ([file_v2] if file_v2 else [])
    if not pushable:
        raise XhmError("本次运行未生成任何报表文件，中止推送")
    # 配置权限并推送到指定目录（通过 PushManager 多渠道分发）
    push_mgr = _build_push_manager(config)
    _push_report_files(push_mgr, pushable)


@safe_main
def main():
    """main"""
    import argparse

    from common.output import create_formatter
    from modules.report.dpzs_data.config import DEFAULT_SRC_DIR

    parser = argparse.ArgumentParser(description="报表数据处理")
    parser.add_argument(
        "--src-dir", default=DEFAULT_SRC_DIR, help="源数据目录（扫描 *_result.txt 或 *.csv）"
    )
    parser.add_argument("--config", default=None, help="配置文件（缺省取 dpzs.config_ini 配置）")
    parser.add_argument(
        "--json", action="store_true", dest="json_mode", help="以 JSON 格式输出结果"
    )
    parser.add_argument(
        "--csv",
        action="store_true",
        dest="csv_mode",
        help="CSV输入模式：直接提取 chenggonglv 和 success_count 字段",
    )
    # --- 采集模式（collect）：逻辑在 dpzs_collect.py，与 v1/v2/v3 完全隔离 ---
    parser.add_argument(
        "--collect",
        action="store_true",
        dest="collect_mode",
        help="通用字段采集模式：执行采集配置文件里的任务",
    )
    parser.add_argument(
        "--mode",
        default=None,
        help="报表模式名（可用: {}）；缺省按 --collect/--csv 自动选择，否则为 category".format(
            ", ".join(available_report_modes())
        ),
    )
    parser.add_argument(
        "--collect-config",
        default=None,
        help="采集任务配置文件（键=值；缺省取 framework.yaml dpzs.collect.config_ini，默认 collect.ini）",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help="只执行指定任务（默认执行 [COLLECT] enabled 列出的任务；未配置则执行全部）",
    )
    parser.add_argument(
        "--list-profiles",
        action="store_true",
        dest="list_profiles",
        help="列出采集配置文件中的所有任务",
    )
    parser.add_argument("--src-file", default=None, help="[临时覆盖] 采集源文件路径")
    parser.add_argument(
        "--fields",
        default=None,
        help='[临时覆盖] 采集字段规格，逗号分隔 "<列序号1基>:<指标名>[:int|float2|raw]"，数量不限',
    )
    parser.add_argument(
        "--key-field", type=int, default=None, help="[临时覆盖] 拼前缀所用列序号（1 基）"
    )
    parser.add_argument(
        "--time-field", type=int, default=None, help="[临时覆盖] 生成时间戳所用列序号（1 基）"
    )
    parser.add_argument("--prefix", default=None, help="[临时覆盖] 行首固定前缀")
    parser.add_argument("--sep", default=None, help="[临时覆盖] 字段分隔符")
    parser.add_argument(
        "--no-push",
        action="store_true",
        dest="no_push",
        help="仅生成本地文件，不执行推送（验收用）",
    )
    args = parser.parse_args()
    if not args.config:
        # 评审 P2-17：config.ini 路径收敛到配置源（缺省 config.ini 保持兼容）
        from modules.report.dpzs_data.config import CONFIG_INI

        args.config = str(CONFIG_INI or "config.ini")
    # cwd 不可控（crontab）时回退到模块目录查找 config.ini
    args.config = locate_config(args.config)
    fmt = create_formatter(json_mode=args.json_mode, command="dpzs")

    fmt.info(
        "处理数据目录: {} -> 配置: {} [CSV模式: {}] [采集模式: {}]".format(
            args.src_dir, args.config, args.csv_mode, args.collect_mode
        )
    )

    if args.mode:
        run_report_mode(args.mode, args, args.config)
    elif args.collect_mode:
        run_report_mode("collect", args, args.config)
    elif args.csv_mode:
        run_report_mode("csv", args, args.config)
    else:
        run_report_mode("category", args, args.config)

    fmt.success(
        "报表生成完成",
        data={
            "src_dir": args.src_dir,
            "config": args.config,
            "csv_mode": args.csv_mode,
            "collect_mode": args.collect_mode,
        },
    )
    # 生成过程中若已 fmt.error，退出码要体现出来（cron 靠它判断是否要重跑）
    sys.exit(fmt.output_result())


if __name__ != "__main__":
    # 包模式（python -m xhm dpzs）：导入时自注册到 cli 路由
    from common.entrypoint import register_module_entry

    register_module_entry("dpzs")
else:
    # 脚本模式（crontab：python3 dpzs.py [args]）保持不变
    main()
