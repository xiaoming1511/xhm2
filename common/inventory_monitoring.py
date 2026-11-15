#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Monitoring helpers extracted from inventory utilities."""

from __future__ import annotations

import datetime
import os
import re
import shlex
from typing import Any, Dict, List, Optional, Set, Tuple, cast

# 批量探测的分段标记与端口提取（batch_probe_host 使用）
_MARK_PROC = "@@XHM_PROC@@"
_MARK_PORT = "@@XHM_PORT@@"
_PORT_RE = re.compile(r":(\d+)\s")


def check_remote_process(
    host: str,
    process_name: str,
    user: Optional[str] = None,
    exact: bool = False,
) -> Tuple[bool, List[str]]:
    """Return whether the remote process exists and its PID list.

    ``exact=True`` 用 ``pgrep -x`` 精确匹配进程名（comm），适用于进程名就是
    二进制名的服务（如 nginx）；``exact=False``（默认）用 ``pgrep -f`` 匹配
    完整命令行，适用于 java 应用名、redis-server 这类进程名与 comm 不一致的场景。

    注意：``pgrep -f nginx`` 会把 ``nginx-prometheus-exporter`` 这类命令行里
    带 nginx 的进程一起匹配进来，导致“没起 nginx 却显示进程在跑”。
    """
    from common import inventory_utils as inv_utils

    utils = inv_utils._lazy_import_utils()
    if not host or not process_name:
        return False, []
    # 用 shlex.quote 取代黑名单过滤（评审 P3-8）：原来的
    # re.sub(r"[;'\"|&$()]", "", ...) 只挡了这几个字符，漏掉反引号、换行、
    # 重定向符与通配符；其中换行能直接逃出单引号，把后面的内容变成新命令。
    # quote 后整段作为单个 shell 词传入，引号/换行/空白都会被安全包裹。
    quoted_name = shlex.quote(str(process_name).strip())
    _ok, out = utils.run_remote_command(
        host,
        "pgrep {} {}".format("-x" if exact else "-f", quoted_name),
        inv_utils._resolve_user(user),
    )
    pids = [x for x in out.splitlines() if x.strip().isdigit()]
    return bool(pids), pids


def batch_probe_host(
    host: str,
    exact_names: Optional[List[str]] = None,
    fuzzy_names: Optional[List[str]] = None,
    ports: Optional[List[int]] = None,
    user: Optional[str] = None,
) -> Dict[str, Any]:
    """一次 SSH 采集一台主机上多个进程与监听端口（评审 P2-⑥）。

    原实现每个应用一次 ``pgrep``、每个端口一次 ``ss``，10 台×10 应用×2 端口
    约 300 次串行 SSH。这里把「同一主机」的探测合并成一条远程脚本：
    批量 ``pgrep`` + 一次 ``ss/netstat`` 快照，Python 侧解析。

    远端脚本用 ``printf`` 输出分段标记；进程名经 ``shlex.quote`` 引用后
    拼进 ``for n in ...`` 列表（不参与代码解析），与 pgrep 的匹配语义一致。

    Args:
        host: 目标主机
        exact_names: 用 ``pgrep -x`` 精确匹配（comm）的进程名
        fuzzy_names: 用 ``pgrep -f`` 匹配完整命令行的进程名
        ports: 需要判断监听状态的端口列表；给定时 ``listening`` 只保留
            这些端口（空/None 时返回全部监听端口，行为兼容）
        user: SSH 用户

    Returns:
        ``{"ok": bool, "processes": {name: [pid, ...]}, "listening": set(int)}``；
        ``ok=False`` 表示本轮 SSH 失败，调用方按「进程不存在」处理。
    """
    from common import inventory_utils as inv_utils

    utils = inv_utils._lazy_import_utils()
    exact_names = [n for n in (exact_names or []) if n]
    fuzzy_names = [n for n in (fuzzy_names or []) if n]
    # OCR 批次二十八：ports 原先只在函数内规范化却从未参与后续逻辑（纯死工
    # 作），docstring 又暗示会按端口过滤，误导调用方。现按文档语义真正生效：
    # 非空时把解析出的 listening 收窄到请求端口；空/None 保持全量快照不变。
    requested_ports = {int(p) for p in (ports or [])}

    def _quote_all(names: List[str]) -> str:
        return " ".join(shlex.quote(n) for n in names)

    script: List[str] = [
        "printf '%s\\n' {!r}".format(_MARK_PROC),
    ]
    if exact_names:
        script.append(
            "for n in {}; do printf 'E\\t%s\\t' \"$n\"; "
            "pgrep -x \"$n\" 2>/dev/null | tr '\\n' ','; printf '\\n'; done".format(
                _quote_all(exact_names)))
    if fuzzy_names:
        script.append(
            "for n in {}; do printf 'F\\t%s\\t' \"$n\"; "
            "pgrep -f \"$n\" 2>/dev/null | tr '\\n' ','; printf '\\n'; done".format(
                _quote_all(fuzzy_names)))
    script.append("printf '%s\\n' {!r}".format(_MARK_PORT))
    script.append("(ss -lnt 2>/dev/null || netstat -lnt 2>/dev/null) 2>/dev/null")
    command = "; ".join(script)

    ok, output = utils.run_remote_command(host, command, inv_utils._resolve_user(user))
    result: Dict[str, Any] = {"ok": ok, "processes": {}, "listening": set()}
    if not ok:
        return result
    # OCR：SSH 成功但无任何可用输出（ss 与 netstat 都失败、shell 异常）
    # 时 ok=True 会让调用方把「探测不到」当「未运行」，且不再回退逐项
    # 探测——所有 nginx 主机被误判 inactive。无 marker 视为探测不可用。
    if not output or (_MARK_PROC not in output and _MARK_PORT not in output):
        result["ok"] = False
        return result

    section = "proc"
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line == _MARK_PORT:
            section = "port"
            continue
        if line == _MARK_PROC or not line:
            continue
        if section == "proc":
            parts = line.split("\t")
            if len(parts) >= 2:
                name = parts[1]
                pids_text = parts[2] if len(parts) > 2 else ""
                result["processes"][name] = [
                    pid for pid in pids_text.split(",") if pid.strip().isdigit()]
        else:
            match = _PORT_RE.search(line)
            if match:
                result["listening"].add(int(match.group(1)))
    if requested_ports:
        result["listening"] &= requested_ports
    return result


def check_remote_port(
    host: str,
    port: Optional[int],
    user: Optional[str] = None,
) -> bool:
    """Return whether the remote port is listening.

    单端口场景的兼容接口；多端口/多服务请用 :func:`batch_probe_host`，
    避免每个端口各开一次 SSH。
    """
    from common import inventory_utils as inv_utils

    utils = inv_utils._lazy_import_utils()
    if port is None:
        return False
    # OCR 批次二十六：port 注解只是 Optional[int]，若调用方传入未校验的
    # YAML 字符串，shell 元字符会被拼进远端命令在目标主机执行。先强制转
    # int 复核（非法值抛 ValueError 中止），再拼命令。
    port = int(port)
    resolved_user = inv_utils._resolve_user(user)
    ok, out = utils.run_remote_command(
        host,
        "ss -l -n -t | grep ':{} '".format(port),
        resolved_user,
    )
    if ok and out.strip():
        return True
    ok_ns, out_ns = utils.run_remote_command(
        host,
        "netstat -lnt | grep ':{} '".format(port),
        resolved_user,
    )
    return ok_ns and bool(out_ns.strip())


def normalize_ports(value: Any) -> List[int]:
    """Normalize a port value into a list of integers."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [int(v) for v in value if str(v).strip().isdigit()]
    if isinstance(value, str):
        return [int(p) for p in value.split(",") if p.strip().isdigit()]
    try:
        return [int(value)]
    except Exception:
        return []


def _merge_host_extra_ports(host_cfg: Dict[str, Any], service: str,
                            ports: List[int]) -> None:
    """合并主机独立配置中的额外端口（build_layered_service_config 辅助）。"""
    extra_key = "{}_extra".format(service)
    if not host_cfg.get(extra_key):
        return
    for item in host_cfg[extra_key]:
        ports.extend(normalize_ports(item.get("ports") or item.get("port")))


def _read_group_vars(name: str) -> Dict[str, Any]:
    """按需读取 group_vars/<name>.yml；文件不存在时返回空字典且不告警。"""
    from common import inventory_utils as inv_utils

    path = os.path.join(inv_utils.ANSIBLE_GROUP_VARS_DIR, "{}.yml".format(name))
    if not os.path.exists(path):
        return {}
    return inv_utils._yaml_load(path) or {}


def _layered_group_cfg(service: str, group_name: str) -> Dict[str, Any]:
    """按层合并 group_vars：服务级 <service>.yml ← 集群级 <group>.yml。

    集群级（如 nginx_a.yml）覆盖服务级（如 nginx.yml），未覆盖的键继续继承。
    这样同一服务在主备集群上端口/进程名不同时，无需在代码里特判。
    """
    merged = dict(_read_group_vars(service))
    merged.update(_read_group_vars(group_name))
    return merged


def build_layered_service_config(service: str, group_name: str, host_name: str) -> dict:
    """Merge group and host overrides for a monitored service."""
    from common import inventory_utils as inv_utils

    raw = inv_utils.get_raw_inventory()
    # OCR：or 短路——raw 清单里有该组（jar/log/all 等常见组）时会跳过
    # _layered_group_cfg，service 级默认（process_name/ports 等）被静默
    # 跳过。先构建分层配置，再用 raw 组变量覆盖。
    group_cfg = _layered_group_cfg(service, group_name)
    raw_group = raw.get("group_vars", {}).get(group_name) or {}
    if isinstance(raw_group, dict):
        group_cfg = dict(group_cfg)
        group_cfg.update(raw_group)
    host_cfg = raw.get("host_vars", {}).get(host_name) or {}
    ports = normalize_ports(group_cfg.get("ports") or group_cfg.get("port"))
    _merge_host_extra_ports(host_cfg, service, ports)
    return {
        "service": service,
        "process_name": group_cfg.get("process_name") or service,
        # exact=按进程名精确匹配（nginx 这类二进制名）；cmdline=匹配完整命令行（默认）
        "process_match": str(group_cfg.get("process_match") or "cmdline"),
        "ports": sorted(set(ports)),
        "group_vars": group_cfg,
        "host_vars": host_cfg,
    }


def parse_compact_datetime(
    time_str: str,
    fmt: str = "%Y%m%d%H%M",
) -> Optional[datetime.datetime]:
    """Parse a compact timestamp such as 202310101200."""
    try:
        if len(time_str) == len(datetime.datetime.now().strftime(fmt)):
            return datetime.datetime.strptime(time_str, fmt)
    except Exception:
        pass
    return None


def format_compact_minute(raw_time: Any) -> str:
    """Format a compact minute string into YYYY-mm-dd HH:MM."""
    text = str(raw_time)
    if len(text) == 12 and text.isdigit():
        return "{}-{}-{} {}:{}".format(
            text[:4], text[4:6], text[6:8], text[8:10], text[10:12]
        )
    return text


def validate_config(
    config: Optional[Dict[str, Any]] = None,
    strict: bool = False,
) -> bool:
    """Validate the legacy monitoring configuration shape."""
    from common import inventory_utils as inv_utils

    # OCR：config 显式传 {} 时 `config or ...` 会当作未提供、绕过校验；
    # jar_clusters 显式 null / list / 条目非 dict 时 .values()/.get() 抛
    # AttributeError 而非返回 False。统一守卫。
    cfg = config if config is not None else inv_utils.get_monitoring_config()
    jars = cfg.get("jar_clusters") if isinstance(cfg, dict) else None
    if not isinstance(jars, dict):
        return not strict
    if not jars and strict:
        return False
    return all(
        isinstance(v, dict) and isinstance(v.get("service_port_map"), dict)
        for v in jars.values()
    )


def _check_host_active(
    host_item: Dict[str, str],
    group: str,
    check_ports: bool,
) -> Optional[str]:
    """Return the active environment suffix for one nginx host."""
    host_name = host_item.get("name") or ""
    ip = host_item.get("ansible_host") or host_name

    layered = build_layered_service_config("nginx", group, host_name)
    process_name = layered.get("process_name", "nginx")
    ports = layered.get("ports", [])

    # 评审（性能）：原实现 1 次 pgrep + 每端口最多 2 次 SSH（ss 失败退 netstat），
    # 一台机 2 个端口就是 5 次连接。改用 batch_probe_host，一台机只建 1 次 SSH。
    probe = batch_probe_host(
        ip,
        exact_names=[process_name] if layered.get("process_match") == "exact" else None,
        fuzzy_names=[process_name] if layered.get("process_match") != "exact" else None,
        ports=list(ports or []) if check_ports else [],
    )
    if probe.get("ok"):
        proc_ok = bool(probe.get("processes", {}).get(process_name))
        if not proc_ok:
            return None
        if check_ports and ports:
            listening = probe.get("listening", set())
            if not any(int(p) in listening for p in ports):
                return None
        return group.split("_")[-1]

    # 批量探测失败时回退到逐项探测，保持原有语义
    proc_ok, _ = check_remote_process(
        ip, process_name, exact=(layered.get("process_match") == "exact"))
    if not proc_ok:
        return None

    if check_ports and ports:
        port_ok = any(check_remote_port(ip, port) for port in ports)
        if not port_ok:
            return None

    return group.split("_")[-1]


def detect_active_env_suffixes(
    labels: Optional[List[str]] = None,
    check_ports: bool = True,
) -> List[str]:
    """Scan nginx groups and return active environment suffixes."""
    from common import inventory_utils as inv_utils

    raw = inv_utils.get_raw_inventory()
    hosts_by_group = raw.get("hosts_by_group", {})

    if labels is not None:
        nginx_subgroups = [
            "nginx_{}".format(lbl)
            for lbl in labels
            if "nginx_{}".format(lbl) in hosts_by_group
        ]
    else:
        nginx_subgroups = [
            group
            for group in hosts_by_group
            if "_" in group and group.lower().startswith("nginx_")
        ]

    active_suffixes: Set[str] = set()
    for group in nginx_subgroups:
        for host_item in hosts_by_group.get(group, []):
            suffix = _check_host_active(host_item, group, check_ports)
            if suffix is not None:
                active_suffixes.add(suffix)
                break

    return sorted(active_suffixes)


def get_active_cluster_jar_hosts() -> List[str]:
    """通过 nginx 进程状态判断活跃集群，返回对应 JAR 主机 IP 列表。"""
    from common import inventory_utils as inv_utils

    active_suffixes = detect_active_env_suffixes()
    if not active_suffixes:
        raise ValueError("未检测到活跃的 nginx 集群")
    if len(active_suffixes) > 1:
        # OCR：suffix 决定返回哪个 jar_<suffix> 主机列表——多环境同时
        # 活跃时静默取第一个会让调用方操作错误集群且毫无信号。
        # 至少显式告警；如有确定性依据（如配置指定），应在此扩展。
        from common.utils import safe_print
        safe_print("[!] 检测到多个活跃环境 {}，默认取第一个: {}"
                   .format(",".join(active_suffixes), active_suffixes[0]))

    active_cluster = active_suffixes[0]
    raw = inv_utils.get_raw_inventory()
    jar_hosts = inv_utils.expand_target_hosts("jar_{}".format(active_cluster), raw)
    if not jar_hosts:
        raise ValueError("活跃集群 {} 无 JAR 主机".format(active_cluster))
    return cast(List[str], jar_hosts)
