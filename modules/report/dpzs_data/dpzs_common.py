#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dpzs 报表共享基础层。

被 ``dpzs.py``（入口 + v1/v2/v3 格式）与 ``dpzs_collect.py``（采集模式）共同引用，
避免两侧各维护一份配置读取、主机信息探测与推送逻辑。

导入方式走 ``common.importer.import_sibling``，同时兼容两种运行模式：

- 包模式：``python -m xhm ...``（dpzs.py 作为包内模块加载）
- 脚本模式：``cd 本目录 && python3 dpzs.py``（crontab）
"""

import configparser
import datetime
import os
import socket
from typing import Dict

from common.push import LocalCopyChannel, PushManager, ScpChannel
from common.utils import read_text_auto, safe_print


def load_config(config_path: str) -> configparser.ConfigParser:
    """加载 config.ini（GBK 优先，自动回退其他编码）。

    OCR 批次二十七：关闭 BasicInterpolation——默认插值下 [PUSH]/[OUTPUT]
    等段里含 ``%`` 的值（路径/URL）会让 ``config.items(...)`` 抛
    InterpolationSyntaxError。与 dpzs_collect._load_collect_profiles 的
    interpolation=None 保持一致。
    """
    config = configparser.ConfigParser(interpolation=None)
    config.read_string(read_text_auto(
        config_path, encodings=("gbk", "utf-8", "gb18030", "latin-1")))
    return config


def get_prefix(category: str, prefix_map: Dict[str, str]) -> str:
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
            sock.connect(('8.8.8.8', 80))
            ip_addr = sock.getsockname()[0]
    except OSError:
        ip_addr = "127.0.0.1"
    return hostname, ip_addr


def strip_quotes(text: str) -> str:
    """去除字符串两端的引号（单引号或双引号）。"""
    if (text.startswith('"') and text.endswith('"')) or \
            (text.startswith("'") and text.endswith("'")):
        return text[1:-1]
    return text


def format_datetime(dt_str: str) -> str:
    """将日期时间字符串格式化为 YYYYMMDDHHMMSS（解析失败则去符号返回）。"""
    dt_str = strip_quotes(dt_str.strip())
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M',
                '%Y/%m/%d %H:%M:%S', '%Y/%m/%d %H:%M'):
        try:
            return datetime.datetime.strptime(dt_str, fmt).strftime('%Y%m%d%H%M%S')
        except ValueError:
            continue
    return dt_str.replace('-', '').replace(':', '').replace(' ', '').replace('/', '')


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
            return {k: str(v).strip() if v is not None else ""
                    for k, v in push.items()}
    except Exception as exc:
        safe_print("[!] 警告: 读取 framework.yaml dpzs.push 失败（{}），回退 config.ini [PUSH]".format(exc))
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
        push_cfg = dict(config.items('PUSH')) if config.has_section('PUSH') else {}
    local_dir = push_cfg.get('local_dir', '').strip()
    remote_host = push_cfg.get('remote_host', '').strip()
    remote_user = push_cfg.get('remote_user', '').strip()
    remote_dir = push_cfg.get('remote_dir', '').strip()
    mode_str = push_cfg.get('file_mode', '755').strip()
    try:
        file_mode = int(mode_str, 8) if mode_str else None
    except ValueError:
        safe_print("[!] 警告: file_mode 配置无效 ({}), 使用默认 755".format(mode_str))
        file_mode = 0o755

    channels = []
    if local_dir:
        channels.append(LocalCopyChannel(local_dir, file_mode=file_mode))
    if remote_host and remote_dir:
        channels.append(ScpChannel(remote_host, remote_dir,
                                  file_mode=file_mode, user=remote_user or None))
    if not channels:
        safe_print("[!] 警告: [PUSH] 配置为空，跳过推送")
    return PushManager(channels)


def push_report_files(mgr: PushManager, files) -> None:
    """推送生成的报表文件。

    分发规则：
      .tok 文件 → 仅推送到本地渠道（local）
      .txt 文件 → 仅推送到远程渠道（scp）
      其他类型  → 推送所有渠道
    """
    if not files:
        return
    for path in files:
        if not path:
            continue
        ext = os.path.splitext(path)[1].lower()
        if ext == ".tok":
            if mgr.get_channel("local"):
                mgr.push_to("local", path)
            else:
                safe_print("[!] 警告: 未配置 local 渠道，跳过 tok 推送: " + path)
        elif ext == ".txt":
            if mgr.get_channel("scp"):
                mgr.push_to("scp", path)
            else:
                safe_print("[!] 警告: 未配置 scp 渠道，跳过 txt 推送: " + path)
        else:
            mgr.push_all(path)
