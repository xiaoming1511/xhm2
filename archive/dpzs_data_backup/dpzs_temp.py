#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import configparser
import datetime
import glob
import os
import socket
from typing import Dict, List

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
    """
    hostname = socket.gethostname()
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


def _parse_csv_line(line: str) -> dict:
    """解析CSV单行数据，提取 capability_code, success_count, chenggonglv, time_bucket_end"""
    parts = line.strip().split(",")
    if len(parts) < 6:
        return None

    # 检测是否为表头
    first = _strip_quotes(parts[0].strip())
    if first.lower() == "time_bucket_end":
        return None

    try:
        cap_code = _strip_quotes(parts[1].strip())

        # 解析成功率，如果值小于 10 则认为是小数形式（如 0.99），需要乘以 100 转换为百分比
        raw_chenggonglv = float(_strip_quotes(parts[4].strip())) if parts[4].strip() else 0.0
        # 0.01 ~ 0.99 范围的值认为是小数形式，需要乘以 100
        chenggonglv = raw_chenggonglv * 100 if 0.01 <= raw_chenggonglv < 10.0 else raw_chenggonglv

        return {
            "time_bucket_end": _format_datetime(parts[0]),
            "capability_code": cap_code,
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

    stats_city = {}
    stats_category = {}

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


@safe_main
def main():
    """main"""
    import argparse

    from common.output import create_formatter

    parser = argparse.ArgumentParser(description="报表数据处理")
    parser.add_argument(
        "--src-dir",
        default="/projects/xhm/dpzs_data",
        help="源数据目录（扫描 *_result.txt 或 *.csv）",
    )
    parser.add_argument("--config", default="config.ini", help="配置文件")
    parser.add_argument(
        "--json", action="store_true", dest="json_mode", help="以 JSON 格式输出结果"
    )
    parser.add_argument(
        "--csv",
        action="store_true",
        dest="csv_mode",
        help="CSV输入模式：直接提取 chenggonglv 和 success_count 字段",
    )
    args = parser.parse_args()
    fmt = create_formatter(json_mode=args.json_mode, command="dpzs")

    fmt.info(
        "处理数据目录: {} -> 配置: {} [CSV模式: {}]".format(
            args.src_dir, args.config, args.csv_mode
        )
    )

    if args.csv_mode:
        process_data_by_csv(args.src_dir, args.config)
    else:
        process_data_by_category_summary(args.src_dir, args.config)

    fmt.success(
        "报表生成完成",
        data={"src_dir": args.src_dir, "config": args.config, "csv_mode": args.csv_mode},
    )
    fmt.output_result()


if __name__ == "__main__":
    main()
