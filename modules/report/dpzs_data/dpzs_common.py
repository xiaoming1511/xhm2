#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dpzs 报表共享基础层。

被 ``dpzs.py``（入口 + v1/v2/v3 格式）与 ``dpzs_collect.py``（采集模式）共同引用，
避免两侧各维护一份配置读取、主机信息探测与推送逻辑。

导入方式走 ``common.importer.import_sibling``，同时兼容两种运行模式：

- 包模式：``python -m xhm ...``（dpzs.py 作为包内模块加载）
- 脚本模式：``cd 本目录 && python3 dpzs.py``（crontab）
"""

from __future__ import annotations

import configparser
import datetime
import glob
import os
import socket
from typing import Callable

from common.exceptions import XhmError
from common.push import LocalCopyChannel, PushChannel, PushManager, ScpChannel
from common.utils import ensure_dir, read_text_auto, safe_print


def load_config(config_path: str) -> configparser.ConfigParser:
    """加载 config.ini（GBK 优先，自动回退其他编码）。

    OCR 批次二十七：关闭 BasicInterpolation——默认插值下 [PUSH]/[OUTPUT]
    等段里含 ``%`` 的值（路径/URL）会让 ``config.items(...)`` 抛
    InterpolationSyntaxError。与 dpzs_collect._load_collect_profiles 的
    interpolation=None 保持一致。
    """
    config = configparser.ConfigParser(interpolation=None)
    config.read_string(
        read_text_auto(config_path, encodings=("gbk", "utf-8", "gb18030", "latin-1"))
    )
    return config


def get_prefix(category: str, prefix_map: dict[str, str]) -> str:
    """根据业务大类映射前缀。"""
    return prefix_map.get(category, "UNKNOWN")


def get_host_info():
    """获取主机名和内网 IP。

    评审 P2-13：公网 8.8.8.8 UDP 探测在内网会回落 127.0.0.1 并写入报表；
    优先使用配置 dpzs.local_ip 或环境变量 XHM_DPZS_LOCAL_IP，其次才探测。
    """
    hostname = socket.gethostname()
    from modules.report.dpzs_data.config import LOCAL_IP

    configured = os.environ.get("XHM_DPZS_LOCAL_IP") or LOCAL_IP or None
    if configured:
        return hostname, str(configured)
    try:
        # OCR 批次二十七：改用 with 上下文管理——connect 抛 OSError（如内网
        # 无法路由到 8.8.8.8，正是本回退针对的场景）时原实现不关闭 socket，
        # 每次调用泄漏一个文件描述符。
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ip_addr = sock.getsockname()[0]
    except OSError:
        ip_addr = "127.0.0.1"
    return hostname, ip_addr


def strip_quotes(text: str) -> str:
    """去除字符串两端的引号（单引号或双引号）。"""
    if (text.startswith('"') and text.endswith('"')) or (
        text.startswith("'") and text.endswith("'")
    ):
        return text[1:-1]
    return text


def format_datetime(dt_str: str) -> str:
    """将日期时间字符串格式化为 YYYYMMDDHHMMSS（解析失败则去符号返回）。"""
    dt_str = strip_quotes(dt_str.strip())
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return datetime.datetime.strptime(dt_str, fmt).strftime("%Y%m%d%H%M%S")
        except ValueError:
            continue
    return dt_str.replace("-", "").replace(":", "").replace(" ", "").replace("/", "")


def get_output_dir(config: configparser.ConfigParser) -> str:
    """读取 config.ini ``[OUTPUT] output_dir``（原样返回，未配置为空串）。

    v1/v2/v3 与 collect 两代实现原先各写一遍同样三行；这里收敛后调用方
    再按需 ``resolve_path``（collect 会与任务级 output_dir 合并后再解析）。
    """
    if config.has_section("OUTPUT"):
        return dict(config.items("OUTPUT")).get("output_dir", "").strip()
    return ""


def output_file_path(output_dir: str, file_name: str) -> str:
    """按输出目录拼出文件路径；目录非空时先确保其存在。

    两代实现（v1/v2/v3 与 collect）的落盘逻辑一致，原先在 4 处重复。
    ``output_dir`` 为空表示写当前工作目录。``ensure_dir`` 幂等，重复调用安全。
    """
    if not output_dir:
        return file_name
    ensure_dir(output_dir)
    return os.path.join(output_dir, file_name)


def scan_input_files(src_dir: str, pattern: str) -> list[str]:
    """扫描 ``src_dir`` 下匹配 ``pattern`` 的文件（排序后返回）。

    原先 ``_scan_result_files`` / ``_scan_csv_files`` 两个函数只有 glob
    模式不同，错误文案与排序规则完全一致，合并到这里。找不到目录/文件时
    打印与旧实现相同的中文错误并返回空列表（由调用方决定是否抛业务异常）。
    """
    if not os.path.isdir(src_dir):
        safe_print("错误：源数据目录未找到: " + src_dir)
        return []
    files = sorted(glob.glob(os.path.join(src_dir, pattern)))
    if not files:
        safe_print("错误：目录 {} 下未找到 {} 文件".format(src_dir, pattern))
    return files


def locate_config(path: str) -> str:
    """定位配置文件：先按给定路径（绝对路径或相对 cwd），再回退到本模块目录。

    crontab 场景下 cwd 不可控，而 config.ini / collect.ini 与模块同目录，
    因此相对路径找不到时统一回退到模块所在目录（原 collect 逻辑的通用化）。
    """
    if not path:
        return path
    if os.path.isabs(path) or os.path.isfile(path):
        return path
    candidate = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
    return candidate if os.path.isfile(candidate) else path


def resolve_path(path: str) -> str:
    """解析配置里的路径：绝对路径原样返回，相对路径按仓库根展开。

    让 config.ini / collect.ini 里的路径不再写死 ``/projects/xhm`` 或
    ``/projects/xhm2``，切项目（软链指向变化）时无需改配置。
    """
    if not path:
        return path
    if os.path.isabs(path):
        return path
    from common.paths import get_repo_root

    return os.path.join(get_repo_root(), path)


def _framework_push_cfg() -> dict:
    """读取 framework.yaml ``dpzs.push``（OCR 批次三十一）。

    生产 IP/用户/目录已从 config.ini [PUSH] 收敛到框架配置；framework
    未配置 push 节时返回空 dict，由调用方回退 config.ini。
    """
    try:
        from common.framework_config import get as fc_get

        push = fc_get("dpzs", "push")
        if isinstance(push, dict):
            return {k: str(v).strip() if v is not None else "" for k, v in push.items()}
    except (ImportError, XhmError, OSError, ValueError, TypeError) as exc:
        safe_print(
            "[!] 警告: 读取 framework.yaml dpzs.push 失败（{}），回退 config.ini [PUSH]".format(exc)
        )
    return {}


def build_push_manager(config) -> PushManager:
    """根据 framework.yaml ``dpzs.push``（优先）或 config.ini [PUSH] 构建推送管理器。

    配置项：
      local_dir   - 本地推送目录
      remote_host - 远程主机 IP
      remote_user - 远程 SSH 用户（可选，默认使用框架配置的 ssh_user）
      remote_dir  - 远程推送目录
      file_mode   - 文件权限（八进制字符串，如 "644"）
    """
    push_cfg = _framework_push_cfg()
    if not push_cfg:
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

    channels: list[PushChannel] = []
    if local_dir:
        channels.append(LocalCopyChannel(local_dir, file_mode=file_mode))
    if remote_host and remote_dir:
        channels.append(
            ScpChannel(remote_host, remote_dir, file_mode=file_mode, user=remote_user or None)
        )
    if not channels:
        safe_print("[!] 警告: [PUSH] 配置为空，跳过推送")
    return PushManager(channels)


# ============================================================
# 推送路由登记表（新增报表文件类型不必改本文件的推送逻辑）
# ============================================================

#: 一条推送路由：拿到管理器与文件路径，自行决定推哪个渠道
PushRoute = Callable[[PushManager, str], None]

#: 兜底路由的键（未单独登记的扩展名都走它）
DEFAULT_PUSH_ROUTE_KEY = "*"

#: 扩展名（含点、小写）或 ``*`` → 路由
_PUSH_ROUTES: dict[str, PushRoute] = {}


def _normalize_ext(ext: str) -> str:
    """把 ``tok`` / ``.TOK`` / ``*`` 统一成路由键。"""
    text = str(ext or "").strip().lower()
    if not text or text == DEFAULT_PUSH_ROUTE_KEY:
        return DEFAULT_PUSH_ROUTE_KEY
    return text if text.startswith(".") else "." + text


def _route_single_channel(channel: str, label: str) -> PushRoute:
    """生成「只推某个渠道，渠道未配置则告警跳过」的路由。"""

    def route(mgr: PushManager, path: str) -> None:
        if mgr.get_channel(channel):
            mgr.push_to(channel, path)
        else:
            safe_print("[!] 警告: 未配置 {} 渠道，跳过 {} 推送: {}".format(channel, label, path))

    return route


def _route_all_channels(mgr: PushManager, path: str) -> None:
    """兜底路由：推送所有已配置渠道。"""
    mgr.push_all(path)


def register_push_route(ext: str, route: PushRoute, *, replace: bool = False) -> PushRoute:
    """登记一个扩展名的推送路由。

    Args:
        ext: 扩展名，``".json"`` / ``"json"`` / ``"*"``（``*`` = 兜底路由）
        route: ``route(manager, path)``，自己决定推哪个渠道
        replace: 已有同名登记时是否覆盖（默认报错）

    Raises:
        ValueError: 扩展名为空、路由不可调用或重复登记
        TypeError: ``route`` 不是可调用对象
    """
    key = _normalize_ext(ext)
    if not callable(route):
        raise TypeError("推送路由必须可调用，收到 {!r}".format(route))
    if key in _PUSH_ROUTES and not replace:
        raise ValueError("推送路由 {!r} 已登记，如需覆盖请传 replace=True".format(key))
    _PUSH_ROUTES[key] = route
    return route


def get_push_route(ext: str) -> PushRoute:
    """取扩展名对应的路由；未登记则回退兜底路由（未登记兜底则为「推所有渠道」）。"""
    key = _normalize_ext(ext)
    return _PUSH_ROUTES.get(key) or _PUSH_ROUTES.get(DEFAULT_PUSH_ROUTE_KEY, _route_all_channels)


def available_push_routes() -> list[str]:
    """已登记的推送路由键（``*`` 排在最前）。"""
    return sorted(_PUSH_ROUTES, key=lambda k: (k != DEFAULT_PUSH_ROUTE_KEY, k))


def route_report_file(mgr: PushManager, path: str) -> None:
    """按扩展名选出路由并推送单个文件。"""
    if not path:
        return
    ext = os.path.splitext(path)[1]
    get_push_route(ext)(mgr, path)


def push_report_files(mgr: PushManager, files) -> None:
    """推送生成的报表文件。

    分发规则来自推送路由登记表（见 ``register_push_route``），默认：

      .tok 文件 → 仅推送到本地渠道（local）
      .txt 文件 → 仅推送到远程渠道（scp）
      其他类型  → 推送所有渠道

    新增一种报表文件要单独指定渠道时，在模块内
    ``register_push_route(".json", 自定义路由)`` 即可，本函数不用改。
    """
    if not files:
        return
    for path in files:
        route_report_file(mgr, path)


register_push_route(".tok", _route_single_channel("local", "tok"))
register_push_route(".txt", _route_single_channel("scp", "txt"))
register_push_route(DEFAULT_PUSH_ROUTE_KEY, _route_all_channels)
