#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DPZS 数据报表生成与结果推送（2026-10-15 历史快照，逻辑冻结）。

本文件是 dpzs.py + collect 子系统的合并体，仅作回溯参考：不参与构建、不被导入、
不在 mypy / coverage 的统计范围内；code_quality 从仓库根遍历时排除，显式指定其路径
仍会检查；ruff 仍会检查（排版随工具重写不算破坏逻辑冻结）。
其中 ``_build_collect_rows``（CC 19）与 ``process_data_by_collect``（D 29）的复杂度是
有意保留的，重构一份不运行的快照没有收益。改动请去 modules/report/dpzs_data/。
"""

import configparser
import datetime
import glob
import os
import socket
from typing import Any, Dict, List, Optional, Tuple

from common.push import LocalCopyChannel, PushManager, ScpChannel
from common.utils import (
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


def load_config(config_path):
    """
    加载 GBK 编码的配置文件。
    """
    config = configparser.ConfigParser()
    config.read_string(
        read_text_auto(config_path, encodings=("gbk", "utf-8", "gb18030", "latin-1"))
    )
    return config


def get_prefix(category, prefix_map):
    """
    根据业务大类映射前缀。
    """
    return prefix_map.get(category, "UNKNOWN")


def get_host_info():
    """
    获取主机名和内网 IP。

    评审 P2-13：公网 8.8.8.8 UDP 探测在内网会回落 127.0.0.1 并写入报表；
    优先使用配置 dpzs.local_ip 或环境变量 XHM_DPZS_LOCAL_IP，其次才探测。
    """
    hostname = socket.gethostname()
    from common.framework_config import get as get_config

    configured = os.environ.get("XHM_DPZS_LOCAL_IP") or get_config("dpzs", "local_ip", None)
    if configured:
        return hostname, str(configured)
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip_addr = s.getsockname()[0]
        s.close()
    except OSError:
        ip_addr = "127.0.0.1"
    return hostname, ip_addr


def _parse_3col(parts: List[str], cat_map: Dict, stats_category: Dict) -> None:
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


def _parse_4col(parts: List[str], stats_city: Dict, val_idx: int) -> None:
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


def _parse_line(line: str, cat_map: Dict, stats_city: Dict, stats_category: Dict) -> None:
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
    stats_city: Dict,
    city_map: Dict,
    cat_map: Dict,
    biz_name_map: Dict,
    ts_min: str,
    output_dir: str = "",
) -> List[str]:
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
    stats_category: Dict,
    cat_map: Dict,
    suffix_map: Dict,
    prefix_map: Dict,
    ts_min: str,
    ts_long: str,
    h_name: str,
    h_ip: str,
    output_dir: str = "",
) -> str:
    """写入格式二（指标文件），按 (prefix, suffix) 去重，避免同一大类重复输出"""
    file_name = "{}_{}_{}.tok".format(h_name, h_ip, ts_min)
    FILE_V2 = os.path.join(output_dir, file_name) if output_dir else file_name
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
    write_text(FILE_V2, "".join(v2_content), encoding="gbk")
    safe_print("已生成指标文件: " + FILE_V2)
    return FILE_V2


def _scan_result_files(src_dir: str) -> List[str]:
    """扫描目录下所有 *_result.txt 文件"""
    if not os.path.isdir(src_dir):
        safe_print("错误：源数据目录未找到: " + src_dir)
        return []
    result_files = sorted(glob.glob(os.path.join(src_dir, "*_result.txt")))
    if not result_files:
        safe_print("错误：目录 {} 下未找到 *_result.txt 文件".format(src_dir))
    return result_files


def _scan_csv_files(src_dir: str) -> List[str]:
    """扫描目录下所有 *.csv 文件"""
    if not os.path.isdir(src_dir):
        safe_print("错误：源数据目录未找到: " + src_dir)
        return []
    csv_files = sorted(glob.glob(os.path.join(src_dir, "*.csv")))
    if not csv_files:
        safe_print("错误：目录 {} 下未找到 *.csv 文件".format(src_dir))
    return csv_files


def _strip_quotes(s: str) -> str:
    """去除字符串两端的引号（单引号或双引号）"""
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return s[1:-1]
    return s


def _format_datetime(dt_str: str) -> str:
    """将日期时间字符串格式化为 YYYYMMDDHHMMSS 格式"""
    dt_str = _strip_quotes(dt_str.strip())
    # 支持多种输入格式
    for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"]:
        try:
            dt = datetime.datetime.strptime(dt_str, fmt)
            return dt.strftime("%Y%m%d%H%M%S")
        except ValueError:
            continue
    # 如果解析失败，返回原始字符串（去除引号）
    return dt_str.replace("-", "").replace(":", "").replace(" ", "").replace("/", "")


def _parse_csv_line(line: str) -> Optional[dict]:
    """解析CSV单行数据，提取 capability_code, success_count, chenggonglv, time_bucket_end"""
    parts = line.strip().split(",")
    if len(parts) < 6:
        return None

    # 检测是否为表头
    first = _strip_quotes(parts[0].strip())
    if first.lower() == "time_bucket_end":
        return None

    try:
        # 解析成功率，如果值小于 10 则认为是小数形式（如 0.99），需要乘以 100 转换为百分比
        raw_chenggonglv = float(_strip_quotes(parts[4].strip())) if parts[4].strip() else 0.0
        # 0.01 ~ 0.99 范围的值认为是小数形式，需要乘以 100
        chenggonglv = raw_chenggonglv * 100 if 0.01 <= raw_chenggonglv < 10.0 else raw_chenggonglv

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
        return None


def _write_format_v3(
    csv_data: List[dict], ts_min: str, ts_long: str, h_name: str, h_ip: str, output_dir: str = ""
) -> str:
    """写入格式三（CSV输入模式）：YX*HSH*{capability_code}|table|value|time"""
    file_name = "{}_nk_{}_{}.tok".format(h_name, h_ip, ts_min)
    FILE_V3 = os.path.join(output_dir, file_name) if output_dir else file_name
    if output_dir:
        ensure_dir(output_dir)

    v3_content = []
    for row in csv_data:
        capability_code = row["capability_code"]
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

    write_text(FILE_V3, "".join(v3_content), encoding="gbk")
    safe_print("已生成CSV模式指标文件: " + FILE_V3)
    return FILE_V3


def process_data_by_csv(src_dir: str, config_path: str) -> None:
    """扫描目录下所有 *.csv，直接提取字段生成指标文件"""
    csv_files = _scan_csv_files(src_dir)
    if not csv_files:
        return

    config = load_config(config_path)

    # 读取输出目录配置
    output_dir = ""
    if config.has_section("OUTPUT"):
        output_dir = dict(config.items("OUTPUT")).get("output_dir", "").strip()

    csv_data = []
    for f in csv_files:
        safe_print("正在解析CSV: " + os.path.basename(f))
        content = read_text_auto(f)
        for line in content.splitlines():
            parsed = _parse_csv_line(line)
            if parsed:
                csv_data.append(parsed)

    safe_print("共解析 {} 个CSV文件，提取 {} 条记录".format(len(csv_files), len(csv_data)))

    now = datetime.datetime.now()
    ts_min = now.strftime("%Y%m%d%H%M")
    ts_long = now.strftime("%Y%m%d%H%M%S")
    h_name, h_ip = get_host_info()

    file_v3 = _write_format_v3(csv_data, ts_min, ts_long, h_name, h_ip, output_dir=output_dir)

    push_mgr = _build_push_manager(config)
    _push_report_files(push_mgr, [file_v3])


def _build_push_manager(config) -> PushManager:
    """根据 config.ini [PUSH] 段构建推送管理器。

    配置项：
      local_dir   - 本地推送目录
      remote_host - 远程主机 IP
      remote_user - 远程 SSH 用户（可选，默认使用框架配置的 ssh_user）
      remote_dir  - 远程推送目录
      file_mode   - 文件权限（八进制字符串，如 "755"）
    """
    push_cfg = dict(config.items("PUSH")) if config.has_section("PUSH") else {}
    local_dir = push_cfg.get("local_dir", "").strip()
    remote_host = push_cfg.get("remote_host", "").strip()
    remote_user = push_cfg.get("remote_user", "").strip()
    remote_dir = push_cfg.get("remote_dir", "").strip()
    mode_str = push_cfg.get("file_mode", "755").strip()
    try:
        file_mode = int(mode_str, 8) if mode_str else None
    except ValueError:
        safe_print("[!] 警告: file_mode 配置无效 ({}), 使用默认 755".format(mode_str))
        file_mode = 0o755

    channels = []
    if local_dir:
        channels.append(LocalCopyChannel(local_dir, file_mode=file_mode))
    if remote_host and remote_dir:
        channels.append(
            ScpChannel(remote_host, remote_dir, file_mode=file_mode, user=remote_user or None)
        )
    if not channels:
        safe_print("[!] 警告: [PUSH] 配置为空，跳过推送")
    return PushManager(channels)


def _push_report_files(mgr: PushManager, files: List[str]) -> None:
    """将生成的报表文件通过 PushManager 推送到指定渠道。

    分发规则：
      .tok 文件 → 仅推送到本地渠道（local）
      .txt 文件 → 仅推送到远程渠道（scp）
    """
    if not files:
        return
    for f in files:
        if not f:
            continue
        ext = os.path.splitext(f)[1].lower()
        if ext == ".tok":
            # tok 文件仅推送本地目录
            if mgr.get_channel("local"):
                mgr.push_to("local", f)
            else:
                safe_print("[!] 警告: 未配置 local 渠道，跳过 tok 推送: " + f)
        elif ext == ".txt":
            # txt 文件仅推送远程主机
            if mgr.get_channel("scp"):
                mgr.push_to("scp", f)
            else:
                safe_print("[!] 警告: 未配置 scp 渠道，跳过 txt 推送: " + f)
        else:
            # 其他类型默认推送所有渠道
            mgr.push_all(f)


def process_data_by_category_summary(src_dir: str, config_path: str) -> None:
    """扫描目录下所有 *_result.txt，按大类进行全局汇总，并生成报表"""
    result_files = _scan_result_files(src_dir)
    if not result_files:
        return

    config = load_config(config_path)
    city_map = dict(config.items("CITY_MAP"))
    cat_map = dict(config.items("CAT_MAP"))
    prefix_map = dict(config.items("PREFIX_MAP"))
    biz_name_map = dict(config.items("BIZ_NAME_MAP"))
    suffix_map = dict(config.items("SUFFIX_MAP"))

    # 读取输出目录配置（[OUTPUT] output_dir），为空则在当前目录生成
    output_dir = ""
    if config.has_section("OUTPUT"):
        output_dir = dict(config.items("OUTPUT")).get("output_dir", "").strip()

    stats_city: Dict[str, Any] = {}
    stats_category: Dict[str, Any] = {}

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

    # 配置权限并推送到指定目录（通过 PushManager 多渠道分发）
    push_mgr = _build_push_manager(config)
    _push_report_files(push_mgr, [*files_v1, file_v2])


# ===========================================================================
# [EXTENSION] 通用字段采集模式（新增，灰度验证中；验收通过后再替换原 csv/sql 推送逻辑）
#
# 定位：与数据源解耦的通用采集器 —— 输入任意「分隔符文本文件」（典型场景是 ato
# 监控文件，也适用于 CSV / ClickHouse 导出、其他监控产物等），按「列序号」自选
# 任意字段，每条记录展开为 N 行指标。一次运行把选中的任务全部写入**同一个**
# .tok 文件，用于收敛下游推送文件数量。
#
# 配置：采集任务以「键=值」写在独立配置文件 collect.ini 中（每个 [任务名] 段就是
# 一次采集；[DEFAULT] 段是所有任务共用的公共键；[COLLECT] enabled 选择默认执行
# 哪些任务）。配置文件路径见 framework.yaml → dpzs.collect.config_ini。
#
# 用法：
#     python3 dpzs.py --collect                   # 按 enabled 执行（未配置则执行全部任务）
#     python3 dpzs.py --collect --profile nk_csv   # 只执行某个任务
#     python3 dpzs.py --collect --list-profiles    # 列出所有任务
#   命令行 --src-file / --fields / ... 仍可作临时覆盖，优先级最高。
#
# 行格式（每条记录的每个采集字段各占一行）：
#     <prefix><key字段值>|<指标名>|<该字段值>|<时间戳>
# 示例（key 列为接口，采集 4 个字段）：
#     YX*HSH*realUsrAreaInfo|success_rate_table|100.00|20261015152000
#     YX*HSH*realUsrAreaInfo|failure_rate_table|0.00|20261015152000
#     YX*HSH*realUsrAreaInfo|process_volume_table|370|20261015152000
#     YX*HSH*realUsrAreaInfo|total_count|370|20261015152000
#
# 字段规格："<列序号(1基)>:<指标名>[:<类型>]"，类型 int / float2 / raw；
#   采集字段数量不限、可任意增删；key 列与时间列同样可自选。
#
# 与旧逻辑完全隔离：不触碰 *_result.txt / *.csv 解析与 _write_format_v1/v2/v3。
# ===========================================================================

_COLLECT_DEFAULT_FILE = "/projects/xhm/modules/monitor/ato_monitor.txt"
_COLLECT_DEFAULT_INI = "collect.ini"
_COLLECT_VALUE_TYPES = ("int", "float2", "raw")
_COLLECT_RESERVED_SECTIONS = ("collect", "default")
_COLLECT_FILENAME_DEFAULT = "{host}_{ip}_{ts}.tok"
# 采集源文件编码探测顺序：utf-8-sig 先行，自动剥掉 Windows 常见的 UTF-8 BOM
_COLLECT_SOURCE_ENCODINGS = ("utf-8-sig", "utf-8", "gbk", "gb18030", "latin-1")


def _parse_field_spec(spec: Any) -> Optional[Tuple[int, str, str]]:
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
        vtype = "int"
    return index, parts[1], vtype


def _format_field_value(raw: str, vtype: str) -> str:
    """按类型格式化采集字段的值。

    - ``raw`` 不校验，原样返回；
    - ``int`` / ``float2`` 值无法解析为数值时抛 ``ValueError``；
      是否因此报错由调用方按 ``strict_value`` 决定（宽容模式回退原值）。
    """
    value = _strip_quotes(str(raw or "").strip())
    if vtype == "raw":
        return value
    if vtype == "float2":
        return "{:.2f}".format(float(value))
    try:
        return str(int(value))
    except ValueError:
        return str(int(float(value)))


def _parse_field_time(raw: str) -> Optional[str]:
    """严格解析源文件的时间列，返回 ``YYYYMMDDHHMMSS``；无法解析返回 ``None``。

    与 ``_format_datetime`` 的区别：本函数解析失败返回 ``None`` 而不是退回
    「去符号」的近似结果，由调用方据此判为数据异常并报错。
    """
    text = _strip_quotes(str(raw or "").strip())
    if not text:
        return None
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
    if len(text) == 14 and text.isdigit():
        return text
    return None


def _collect_config_path(args: Any) -> str:
    """解析采集任务配置文件路径（CLI > framework.yaml dpzs.collect.config_ini > 内置默认）。"""
    cli_value = getattr(args, "collect_config", None)
    if cli_value:
        return str(cli_value)
    from common.framework_config import get as get_config

    section = get_config("dpzs", "collect", {})
    if isinstance(section, dict):
        configured = section.get("config_ini")
        if configured:
            return str(configured)
    return _COLLECT_DEFAULT_INI


def _collect_locate_file(path: str) -> Optional[str]:
    """定位配置文件：先按给定路径，再回退到本模块所在目录（crontab 场景）。"""
    if os.path.isfile(path):
        return path
    candidate = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
    return candidate if os.path.isfile(candidate) else None


def _load_collect_profiles(
    path: str,
) -> Tuple[Dict[str, str], Dict[str, Dict[str, str]], Dict[str, Dict[str, str]]]:
    """读取采集任务配置文件（INI，键=值）。

    Args:
        path: 配置文件路径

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

    collect_cfg: Dict[str, str] = {}
    if parser.has_section("COLLECT"):
        collect_cfg = {
            k: (v or "").strip() for k, v in parser.items("COLLECT") if k not in parser.defaults()
        }

    jobs: Dict[str, Dict[str, str]] = {}
    renames: Dict[str, Dict[str, str]] = {}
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


def _collect_cli_overrides(args: Any) -> Dict[str, Any]:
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


def _merged_job_settings(job: Dict[str, Any], overrides: Dict[str, Any]) -> Dict[str, Any]:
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


def _parse_specs(raw_specs: List[Any]) -> List[Tuple[int, str, str]]:
    """解析字段规格列表，忽略非法项并告警。"""
    specs: List[Tuple[int, str, str]] = []
    for raw in raw_specs:
        parsed = _parse_field_spec(raw)
        if parsed is None:
            safe_print("[!] 警告: 忽略非法字段规格: {}".format(raw))
            continue
        specs.append(parsed)
    return specs


def _build_collect_rows(
    content: str,
    opts: Dict[str, Any],
    specs: List[Tuple[int, str, str]],
    renames: Optional[Dict[str, str]] = None,
    source: str = "",
) -> Tuple[List[str], List[str]]:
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

    rows: List[str] = []
    timestamps: List[str] = []
    errors: List[str] = []
    for lineno, raw_line in enumerate(content.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(separator)]

        if len(parts) < need_cols:
            # 精确指出是哪个字段/列取不到（便于定位字段序号误配）
            missing = [
                "{}(第{}列)".format(name, index) for index, name, _ in specs if index > len(parts)
            ]
            if key_field > len(parts):
                missing.append("key_field(第{}列)".format(key_field))
            if time_field > len(parts):
                missing.append("time_field(第{}列)".format(time_field))
            errors.append(
                "第 {} 行 列数不足（实际 {} 列）: 取不到 {}".format(
                    lineno, len(parts), "、".join(missing)
                )
            )
            continue

        ts = _parse_field_time(parts[time_field - 1])
        if ts is None:
            errors.append(
                "第 {} 行 第 {} 列（time_field）不是合法时间: {}".format(
                    lineno, time_field, parts[time_field - 1][:30]
                )
            )
            continue

        key = _strip_quotes(parts[key_field - 1])
        if not key:
            errors.append("第 {} 行 第 {} 列（key_field）为空".format(lineno, key_field))
            continue

        if renames:
            # 接口名重命名（大小写不敏感，未命中保持原名）
            key = renames.get(key.lower(), key)
        timestamps.append(ts)
        for index, name, vtype in specs:
            raw_value = parts[index - 1]
            try:
                value = _format_field_value(raw_value, vtype)
            except ValueError:
                if strict:
                    errors.append(
                        "第 {} 行 第 {} 列（{}）值非法: {}".format(
                            lineno, index, name, raw_value[:20]
                        )
                    )
                    continue
                value = raw_value  # 宽容模式：原样输出
            rows.append("{}{}|{}|{}|{}\n".format(prefix, key, name, value, ts))

    if errors:
        detail = "；".join(errors[:5])
        if len(errors) > 5:
            detail += "；…共 {} 处".format(len(errors))
        from common.exceptions import ValidationError

        raise ValidationError("采集源数据异常（{}）: {}".format(source or "未知文件", detail))
    return rows, timestamps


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


def _write_format_collect(rows: List[str], file_name: str, output_dir: str = "") -> str:
    """写出采集指标文件（``file_name`` 由 ``_build_collect_filename`` 按模板拼装），返回文件路径。"""
    file_path = os.path.join(output_dir, file_name) if output_dir else file_name
    if output_dir:
        ensure_dir(output_dir)
    write_text(file_path, "".join(rows), encoding="gbk")
    safe_print("已生成采集指标文件: " + file_path)
    return file_path


def process_data_by_collect(args: Any, config_path: str) -> None:
    """[EXTENSION] 通用字段采集主流程：读任务配置 → 逐任务展开行 → 合并写单个 tok → 推送。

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

    collect_cfg: Dict[str, str] = {}
    jobs: Dict[str, Dict[str, str]] = {}
    renames_map: Dict[str, Dict[str, str]] = {}
    if located:
        collect_cfg, jobs, renames_map = _load_collect_profiles(located)
        safe_print("[*] 采集配置: {}（共 {} 个任务）".format(located, len(jobs)))
    elif overrides.get("file") and overrides.get("fields"):
        # 无配置文件时允许纯命令行临时采集（兼容旧用法）
        safe_print("[!] 警告: 未找到采集配置文件 {}，按命令行参数执行单次采集".format(prof_path))
        jobs = {"cli": {}}
    else:
        safe_print(
            "[!] 错误: 未找到采集配置文件 {}，且未通过命令行指定 --src-file/--fields".format(
                prof_path
            )
        )
        return

    if not jobs:
        safe_print("[!] 错误: 采集配置文件中没有任何任务段（[任务名]）")
        return

    enabled = [s.strip() for s in (collect_cfg.get("enabled") or "").split(",") if s.strip()]

    if getattr(args, "list_profiles", False):
        for name, job in jobs.items():
            safe_print(
                "  - {:<16} file={} fields={}".format(
                    name, job.get("file", ""), job.get("fields", "")
                )
            )
        return

    # 选择要执行的任务
    if profile:
        if profile not in jobs:
            safe_print(
                "[!] 错误: 任务不存在: {}（可选: {}）".format(profile, ", ".join(jobs.keys()))
            )
            return
        selected = [profile]
    elif enabled:
        selected = [n for n in enabled if n in jobs]
        missing = [n for n in enabled if n not in jobs]
        if missing:
            safe_print("[!] 警告: 配置中启用的任务不存在，已忽略: " + ", ".join(missing))
    else:
        selected = list(jobs.keys())
    if not selected:
        safe_print("[!] 错误: 没有可执行的任务")
        return

    # 文件名时间戳取「脚本实际执行时间」（与旧 --csv 行为一致）；
    # 行内末段的时间戳仍取自源数据的时间列，两者用途不同。
    ts_min = datetime.datetime.now().strftime("%Y%m%d%H%M")
    h_name, h_ip = get_host_info()

    # config.ini 用于 [OUTPUT]（默认输出目录兜底）与 [PUSH]；缺失时降级（写当前目录、不推送）
    config = configparser.ConfigParser()
    if os.path.isfile(config_path):
        config = load_config(config_path)
    else:
        safe_print("[!] 警告: 未找到 config.ini（{}），跳过 OUTPUT/PUSH 配置".format(config_path))
    config_out_dir = ""
    if config.has_section("OUTPUT"):
        config_out_dir = dict(config.items("OUTPUT")).get("output_dir", "").strip()

    # 每个任务各自写一个文件，靠模板里的 {task}（或任务段独立 filename）区分
    generated: List[str] = []
    total_rows = 0
    for name in selected:
        opts = _merged_job_settings(jobs[name], overrides)
        specs = _parse_specs(opts["specs_raw"])
        if not specs:
            safe_print("[!] 警告: 任务 {} 未配置有效采集字段，跳过".format(name))
            continue
        data_file = opts["file"]
        if not os.path.isfile(data_file):
            from common.exceptions import ValidationError

            raise ValidationError("任务 {} 源文件不存在: {}".format(name, data_file))
        rows, ts_list = _build_collect_rows(
            read_text_auto(data_file, encodings=_COLLECT_SOURCE_ENCODINGS),
            opts,
            specs,
            renames_map.get(name, {}),
            source=data_file,
        )
        safe_print(
            "[*] 任务 {}: {} 条记录 × {} 个字段 = {} 行".format(
                name, len(ts_list), len(specs), len(rows)
            )
        )
        if not rows:
            safe_print("[!] 警告: 任务 {} 无数据行，未生成文件".format(name))
            continue
        total_rows += len(rows)
        file_name = _build_collect_filename(opts["filename"], h_name, h_ip, ts_min, name)
        # 输出目录：collect.ini 的 output_dir（任务段 > [DEFAULT]）优先，其次 config.ini [OUTPUT]
        out_dir = str(opts.get("output_dir", "") or "").strip() or config_out_dir
        generated.append(_write_format_collect(rows, file_name, output_dir=out_dir))

    if not generated:
        safe_print("[!] 警告: 所选任务均未产出数据，未生成文件")
        return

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
    # --- [EXTENSION] 通用字段采集模式参数（新增，与上面旧模式并存；验收通过后再替换旧逻辑）---
    parser.add_argument(
        "--collect",
        action="store_true",
        dest="collect_mode",
        help="[EXTENSION] 通用字段采集模式：执行采集配置文件里的任务",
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
        from common.framework_config import get as get_config

        args.config = str(get_config("dpzs", "config_ini", "config.ini") or "config.ini")
    fmt = create_formatter(json_mode=args.json_mode, command="dpzs")

    fmt.info(
        "处理数据目录: {} -> 配置: {} [CSV模式: {}] [采集模式: {}]".format(
            args.src_dir, args.config, args.csv_mode, args.collect_mode
        )
    )

    if args.collect_mode:
        process_data_by_collect(args, args.config)
    elif args.csv_mode:
        process_data_by_csv(args.src_dir, args.config)
    else:
        process_data_by_category_summary(args.src_dir, args.config)

    fmt.success(
        "报表生成完成",
        data={
            "src_dir": args.src_dir,
            "config": args.config,
            "csv_mode": args.csv_mode,
            "collect_mode": args.collect_mode,
        },
    )
    fmt.output_result()


if __name__ == "__main__":
    main()
