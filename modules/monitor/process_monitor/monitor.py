#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
monitor_new.py

- JAR:    按 jar* 分组监控，数据从 utils_new.get_monitoring_config()
- NGINX:  按 nginx* 分组监控，group_vars 公共，host_vars 可追加 nginx_extra
- REDIS:  按 redis* 分组监控，group_vars 公共，host_vars 可追加 redis_extra
- NACOS:  按 nacos* 分组监控，group_vars 公共，host_vars 可追加 nacos_extra
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
from typing import Any, Callable, Dict, List, Optional, Set

import common.utils as utils
from common.settings import get_output_encoding

safe_print = utils.safe_print
safe_main = utils.safe_main
ConfigParseError = utils.ConfigParseError


""" 一个集群一个 logger """
_cluster_loggers: dict[str, logging.Logger] = {}
""" 一个集群一份 temp """
_cluster_temp_lines: dict[str, list[str]] = {}


""" =============== 输出工具 =============== """


class OutputTypeFilter(logging.Filter):
    """自定义过滤器，用于区分控制台和文件输出"""

    def __init__(self, output_type: str) -> None:
        """init"""
        self.output_type = output_type

    def filter(self, record: logging.LogRecord) -> bool:
        """filter"""
        return record.__dict__.get("output_type") == self.output_type


def load_output_config() -> dict[str, Any]:
    """强制输出到当前脚本存放路径的 output 目录中"""

    script_dir = os.path.dirname(os.path.abspath(__file__))
    target_output_dir = os.path.join(script_dir, "output")

    from modules.monitor.process_monitor.config import SERVICES

    services = SERVICES
    output_subdirs = {name: info.get("prefix", name) for name, info in services.items()}

    return {
        "output_dir": target_output_dir,
        # 输出文件供运维 cat / 下游系统导入，统一按 GBK 写（framework.yaml 可配）
        "encoding": get_output_encoding(),
        "output_subdirs": output_subdirs,
    }


def setup_cluster_logger(
    logging_config: dict[str, Any],
    module_name: str,
    cluster_name: str,
    enable_console: bool,
    enable_file: bool,
) -> logging.Logger:
    """为每个集群初始化独立的 Logger 实例"""
    key = f"{module_name}:{cluster_name}"
    logger = logging.getLogger(f"MonitorLogger_{module_name}_{cluster_name}")
    logger.setLevel(logging.INFO)

    """ 清理旧的 handler """
    for h in logger.handlers[:]:
        h.close()
        logger.removeHandler(h)

    if enable_file:
        now_str = utils.format_timestamp("%Y-%m-%d_%H")
        output_root = logging_config["output_dir"]
        encoding = logging_config["encoding"]
        base_subdir = logging_config["output_subdirs"].get(module_name, module_name)
        cluster_dir = os.path.join(output_root, base_subdir, cluster_name)
        utils.ensure_dir(cluster_dir)
        filename = f"{cluster_name}_{now_str}.txt"
        filepath = os.path.join(cluster_dir, filename)

        fh = logging.FileHandler(filepath, mode="a", encoding=encoding)
        fh.setLevel(logging.INFO)
        fh.addFilter(OutputTypeFilter("file"))
        fh.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(fh)
        if enable_console:
            safe_print(f"[{module_name}] 日志文件: {filepath}")

    if enable_console:
        ch = logging.StreamHandler()
        ch.setLevel(logging.INFO)
        ch.addFilter(OutputTypeFilter("console"))
        ch.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(ch)

    _cluster_loggers[key] = logger
    return logger


def log_cluster_status(
    module_name: str,
    cluster_name: str,
    host_ip: str,
    app_name: str,
    status: bool,
    pid: str | None,
    port: Any,
    extra_info: str | None,
) -> None:
    """格式化并记录监控结果到文件和控制台（改为 JSON 格式）"""
    key = f"{module_name}:{cluster_name}"
    logger = _cluster_loggers.get(key)
    if not logger:
        return

    ts = utils.format_timestamp("%Y-%m-%d %H:%M:%S")
    status_flag = "1" if status else "0"

    # --- 核心修改：构建结构化字典 ---
    record_data = {
        "event_time": ts,
        "module": module_name,
        "cluster": cluster_name,
        "app_name": app_name,
        "ip": host_ip,
        "port": port,
        "status": status_flag,
        "pid": pid,
        "extra_info": extra_info,
    }
    # 将字典转为单行 JSON 字符串
    json_line = json.dumps(record_data, ensure_ascii=False)

    # 文件日志记录 JSON 串
    logger.info(json_line, extra={"output_type": "file"})

    # 控制台保持易读格式（无需修改）
    status_text = "运行中" if status else "未运行"
    msg = f"[{module_name}][{cluster_name}][{host_ip}] {app_name}: {status_text}"
    if pid and status:
        msg += f" (PID: {pid})"
    elif not status:
        msg += " (未找到进程)"
    if port is not None:
        msg += f", 端口({port})"
    if extra_info:
        msg += f", {extra_info}"
    logger.info(msg, extra={"output_type": "console"})

    # 存入临时列表，供最后写入 temp 文件
    _cluster_temp_lines.setdefault(key, []).append(json_line)


""" =============== 批量探测与并发（评审 P2-⑥） =============== """

# 单轮并发的最大主机数：再高对目标机的 sshd / 控制机 fd 都不友好
_MAX_PROBE_WORKERS = 8


def _probe_workers(count: int) -> int:
    """本轮探测的并发度（受机器负载与上限约束）。"""
    if count <= 1:
        return 1
    try:
        base = int(utils.get_dynamic_parallel_count())
    except (AttributeError, OSError, TypeError, ValueError):
        base = 2
    return max(1, min(count, base, _MAX_PROBE_WORKERS))


def _probe_hosts(
    items: list[tuple[str, dict[str, str]]],
    probe_fn: Callable[..., Any],
    label: str,
    executor: Any = None,
) -> list[Any]:
    """并发探测多台主机，结果顺序与 ``items`` 一致。

    只并行「采集」阶段，日志仍按原顺序串行输出，避免多主机输出交织。

    评审 P2-6：``--all`` 时 6 个服务组原本各建一个线程池、组间串行，
    墙钟时间等于各组耗时之和。传入 ``executor`` 后所有组共用一个池，
    省掉了每组建池的开销。

    OCR 批次二十七：如实修正注释——共享池只省建池开销，并不会让组间
    真正并行：``list(executor.map(...))`` 会阻塞到当前组全部完成，
    ``_monitor_all_services`` 又逐组调用本函数，各组探测实际仍串行。
    总墙钟时间仍约等于各组耗时之和。

    Args:
        items: [(ip, inventory_item), ...]
        probe_fn: 单主机探测函数 ``(ip, item) -> probe``
        label: 出错时用于提示的集群标识
        executor: 可选的共享线程池；None 时为本轮单独建池

    Returns:
        与 items 等长的 probe 列表；单台异常时该位置为 None
    """
    if not items:
        return []

    def _safe(ip: str, item: dict[str, str]) -> Any:
        try:
            return probe_fn(ip, item)
        except Exception as exc:  # 单台失败不影响整轮
            safe_print("[!] [{}] {} 探测异常: {}".format(label, ip, exc))
            return None

    def _run(pair: tuple[str, dict[str, str]]) -> Any:
        return _safe(*pair)

    if executor is not None:
        return list(executor.map(_run, items))

    workers = _probe_workers(len(items))
    if workers <= 1:
        return [_safe(ip, item) for ip, item in items]

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=workers) as own:
        return list(own.map(_run, items))


""" =============== JAR 监控 =============== """


def _probe_jar_host(ip: str, jar_clusters: dict[str, Any]) -> dict[str, Any] | None:
    """采集一台主机上所有 JAR 服务的进程与端口（一次 SSH）。"""
    node_info = jar_clusters.get(ip)
    if not node_info:
        return None
    service_port_map = node_info.get("service_port_map", {}) or {}
    names = [str(n).strip() for n in service_port_map if str(n).strip()]
    ports: list[int] = []
    for value in service_port_map.values():
        ports.extend(utils.normalize_ports(value))
    return utils.batch_probe_host(
        ip,
        fuzzy_names=list(dict.fromkeys(names)),
        ports=list(dict.fromkeys(ports)),
    )


def _probe_generic_host(
    ip: str, item: dict[str, str], module_type: str, cluster_name: str
) -> dict[str, Any]:
    """采集一个通用集群节点的进程与端口（一次 SSH）。"""
    layered = utils.build_layered_service_config(module_type, cluster_name, item.get("name"))
    process_name = layered["process_name"]
    return utils.batch_probe_host(
        ip,
        matches={process_name: layered.get("process_match")},
        ports=layered["ports"],
    )


def _monitor_jar_service(
    ip: str,
    service_name: str,
    port: Any,
    cluster_name: str,
    pid_msg: str | None,
    default_user: str,
    module_type: str = "jar",
    probe: dict[str, Any] | None = None,
) -> None:
    """监控单个 JAR 服务：进程与端口检查并记录状态（monitor_jar_cluster 辅助）。

    ``port`` 支持单个端口、端口列表或 None。同名应用声明多个端口
    （如 gateway 双实例 7010/7011）时由 ``_load_role_apps`` 合并成列表，
    这里逐个检查、全部监听才算通过。

    评审 P2-⑥：进程与端口状态来自 :func:`_probe_jar_host` 的一次批量 SSH
    结果（``probe``）；未传 probe 时退回单服务直连，保持兼容。
    """
    if probe is None:
        ok, pids = utils.check_remote_process(ip, service_name, default_user)
        listening: set[int] | None = None
    else:
        pids = probe.get("processes", {}).get(service_name, [])
        ok = bool(pids)
        listening = probe.get("listening", set())
    pid_msg = ", ".join(pids) if pids else pid_msg
    # 同一应用可能被多个角色组重复声明、端口也可能写重（7010,7010），
    # 去重后每个端口只探测一次，避免同一条记录重复出现。
    ports = list(dict.fromkeys(utils.normalize_ports(port)))
    if not ports:
        port_ok = True
        port_text = "未配置（跳过）"
    else:
        if listening is None:
            port_results = [
                (item, utils.check_remote_port(ip, item, user=default_user)) for item in ports
            ]
        else:
            port_results = [(item, item in listening) for item in ports]
        port_ok = all(result for _, result in port_results)
        port_text = ", ".join(
            "{}:{}".format(item, "监听" if result else "未监听") for item, result in port_results
        )
    # OCR 批次二十七：进程文案跟随真实探测结果——原实现无论 ok 与否都写
    # 「进程: 运行中」，探测无 PID 时记录自相矛盾，误导看日志的人与下游
    # 解析 extra_info 的告警启发式。
    proc_text = "进程: 运行中" if ok else "进程: 未运行"
    extra = "{}, 端口: {}".format(proc_text, port_text)
    final = ok and port_ok
    log_cluster_status(module_type, cluster_name, ip, service_name, final, pid_msg, port, extra)


def _cluster_console_info(logger: logging.Logger | None, message: str) -> None:
    """Enable-console 条件下向集群 logger 输出 info（monitor_jar_cluster 辅助）。"""
    if logger:
        logger.info(message, extra={"output_type": "console"})


def _resolve_cluster_ip(item: dict[str, str]) -> str | None:
    """解析集群主机 IP（ansible_host 优先，失败返回 None）。"""
    ip = item.get("ansible_host") or item.get("name")
    return ip if ip else None


def _pending_hosts(
    group_hosts: list[dict[str, str]], skip_ips: set[str] | None = None
) -> list[tuple[str, dict[str, str]]]:
    """筛出本次真正要监控的主机（monitor_*_cluster 辅助）。

    ``skip_ips`` 记录本次运行已监控过的 IP：``hosts.ini`` 里聚合父组
    （如 ``jar``）与子组（``jar_a`` / ``jar_b``）成员完全重叠，若不按
    主机去重，同一台主机、同一批应用会被重复监控多遍。
    """
    pending: list[tuple[str, dict[str, str]]] = []
    for item in group_hosts:
        ip = _resolve_cluster_ip(item)
        if not ip:
            continue
        if skip_ips is not None and ip in skip_ips:
            continue
        pending.append((ip, item))
    return pending


def _monitor_jar_node(
    cluster_name: str,
    ip: str,
    jar_clusters: dict[str, Any],
    logger: logging.Logger | None,
    default_user: str,
    module_type: str = "jar",
    probe: dict[str, Any] | None = None,
) -> None:
    """监控单个 JAR 节点（monitor_jar_cluster 辅助）。

    单个应用只输出一条记录：同名应用被多个角色组声明时
    ``service_port_map`` 已是「应用名 -> 端口/端口列表」，这里再按应用名
    做一次兜底去重，保证不会对同一台主机的同一应用重复探测。

    ``probe`` 是该主机的一次批量探测结果（进程 + 端口快照）。
    """
    node_info = jar_clusters.get(ip)
    if not node_info:
        _cluster_console_info(
            logger, f"[{module_type}][{cluster_name}] {ip} 不在 {module_type}_clusters 中，跳过"
        )
        return
    service_port_map = node_info.get("service_port_map", {}) or {}
    handled: set[str] = set()
    for raw_name, port in service_port_map.items():
        service_name = str(raw_name or "").strip()
        if not service_name or service_name in handled:
            continue
        handled.add(service_name)
        _monitor_jar_service(
            ip, service_name, port, cluster_name, None, default_user, module_type, probe=probe
        )


def monitor_jar_cluster(
    cluster_name: str,
    group_hosts: list[dict[str, str]],
    jar_clusters: dict[str, Any],
    default_user: str,
    logging_config: dict[str, Any],
    enable_console: bool,
    enable_file: bool,
    module_type: str = "jar",
    skip_ips: set[str] | None = None,
    executor: Any = None,
) -> None:
    """针对 JAR 应用（service_port_map 策略）的监控逻辑"""
    pending = _pending_hosts(group_hosts, skip_ips)
    if not pending:
        # 整组主机都已在更细粒度的组里监控过：不建 logger、不写空文件
        return
    setup_cluster_logger(logging_config, module_type, cluster_name, enable_console, enable_file)
    logger = _cluster_loggers.get(f"{module_type}:{cluster_name}") if enable_console else None
    if logger:
        logger.info(f"{module_type.upper()} 集群: {cluster_name}", extra={"output_type": "console"})

    # 先并发采集（每台主机一次 SSH），再按原顺序输出
    probes = _probe_hosts(
        pending,
        lambda ip, _item: _probe_jar_host(ip, jar_clusters),
        cluster_name,
        executor=executor,
    )
    for (ip, _item), probe in zip(pending, probes, strict=False):
        _monitor_jar_node(
            cluster_name, ip, jar_clusters, logger, default_user, module_type, probe=probe
        )
        if skip_ips is not None:
            skip_ips.add(ip)

    if logger:
        logger.info("", extra={"output_type": "console"})


""" =============== 通用集群监控逻辑 (Nginx/Redis/Nacos) =============== """


def _monitor_generic_node(
    module_type: str,
    cluster_name: str,
    ip: str,
    item: dict[str, str],
    default_user: str,
    probe: dict[str, Any] | None = None,
) -> None:
    """监控单个通用集群节点（monitor_generic_cluster 辅助）。

    ``probe`` 为该主机的一次批量探测结果；未传时退回逐个直连（兼容旧调用）。
    """
    host_name = item.get("name")
    if not ip:
        return
    layered = utils.build_layered_service_config(module_type, cluster_name, host_name)
    process_name = layered["process_name"]
    ports = layered["ports"]

    if probe is None:
        ok, pids = utils.check_remote_process(
            ip, process_name, default_user, match=layered.get("process_match")
        )
        listening: set[int] | None = None
    else:
        pids = probe.get("processes", {}).get(process_name, [])
        ok = bool(pids)
        listening = probe.get("listening", set())
    pid_msg = ", ".join(pids) if pids else None

    if not ok:
        if not ports:
            log_cluster_status(
                module_type, cluster_name, ip, process_name, False, None, None, "进程不存在"
            )
        else:
            for p in ports:
                log_cluster_status(
                    module_type,
                    cluster_name,
                    ip,
                    f"{process_name}-{p}",
                    False,
                    None,
                    p,
                    "进程不存在",
                )
        return

    if not ports:
        log_cluster_status(
            module_type,
            cluster_name,
            ip,
            process_name,
            True,
            pid_msg,
            None,
            "进程: 运行中, 端口: 不检测",
        )
    else:
        for p in ports:
            if listening is None:
                port_ok = utils.check_remote_port(ip, p, user=default_user)
            else:
                port_ok = p in listening
            extra = f"进程: 运行中, 端口: {'监听' if port_ok else '未监听'}"
            log_cluster_status(
                module_type, cluster_name, ip, f"{process_name}-{p}", port_ok, pid_msg, p, extra
            )


def monitor_generic_cluster(
    module_type: str,
    cluster_name: str,
    group_hosts: list[dict[str, str]],
    default_user: str,
    logging_config: dict[str, Any],
    enable_console: bool,
    enable_file: bool,
    skip_ips: set[str] | None = None,
    executor: Any = None,
) -> None:
    """统一处理基于进程名和端口列表的集群监控"""
    pending = _pending_hosts(group_hosts, skip_ips)
    if not pending:
        return
    setup_cluster_logger(logging_config, module_type, cluster_name, enable_console, enable_file)
    logger = _cluster_loggers.get(f"{module_type}:{cluster_name}")
    if enable_console and logger:
        logger.info(f"{module_type.upper()} 集群: {cluster_name}", extra={"output_type": "console"})

    probes = _probe_hosts(
        pending,
        lambda ip, item: _probe_generic_host(ip, item, module_type, cluster_name),
        cluster_name,
        executor=executor,
    )
    for (ip, item), probe in zip(pending, probes, strict=False):
        _monitor_generic_node(module_type, cluster_name, ip, item, default_user, probe=probe)
        if skip_ips is not None:
            skip_ips.add(ip)

    if enable_console and logger:
        logger.info("", extra={"output_type": "console"})


""" =============== 监控策略注册表（扩展点） =============== """

# 默认策略：按「进程名 + 端口列表」的通用监控（nginx/redis/nacos 都走它）
DEFAULT_STRATEGY = "layered_config"

# 策略名 -> 集群监控函数。
# handler 统一签名：handler(context, service_name, group_name, hosts, skip_ips)
#   context 见 _build_monitor_context()，handler 只需按需取自己关心的键。
# **新增一种监控策略时只调用 register_monitor_strategy() 登记**，不需要改
# _monitor_specified_services / _monitor_all_services 里的分发逻辑——此前两处
# 各写一份 `if strategy == "service_port_map" ... else ...`，新增策略必然漏改一处。
MonitorStrategy = Callable[
    [Dict[str, Any], str, str, List[Dict[str, str]], Optional[Set[str]]], None
]
_MONITOR_STRATEGIES: dict[str, MonitorStrategy] = {}


def register_monitor_strategy(
    name: str, handler: MonitorStrategy, *, replace: bool = False
) -> None:
    """登记一种集群监控策略。

    Args:
        name: 策略名（配置里 ``monitor.services.<服务>.strategy`` 的取值）
        handler: 处理函数，签名 ``(context, service_name, group_name, hosts, skip_ips)``
        replace: 重名时是否覆盖

    Raises:
        ValueError: 名字/处理函数非法，或重名且 ``replace=False``
    """
    key = str(name or "").strip()
    if not key or not callable(handler):
        raise ValueError("register_monitor_strategy: 策略名与处理函数都必须合法")
    if key in _MONITOR_STRATEGIES and not replace:
        raise ValueError(
            "register_monitor_strategy: 策略 {} 已登记（如需覆盖请传 replace=True）".format(key)
        )
    _MONITOR_STRATEGIES[key] = handler


def available_monitor_strategies() -> list[str]:
    """返回已登记的监控策略名（排序后）。"""
    return sorted(_MONITOR_STRATEGIES)


def _build_monitor_context(
    cfg: dict[str, Any],
    default_user: str,
    logging_config: dict[str, Any],
    enable_console: bool,
    enable_file: bool,
    executor: Any = None,
) -> dict[str, Any]:
    """打包各策略共用的运行上下文（策略处理函数按需取用）。"""
    return {
        "jar_clusters": cfg.get("jar_clusters", {}) or {},
        "default_user": default_user,
        "logging_config": logging_config,
        "enable_console": enable_console,
        "enable_file": enable_file,
        "executor": executor,
    }


def _service_strategy(meta: dict[str, Any]) -> str:
    """取服务配置里的策略名，未声明/未知时回退默认策略。"""
    strategy = str(meta.get("strategy") or DEFAULT_STRATEGY).strip()
    return strategy


def _run_cluster_strategy(
    context: dict[str, Any],
    service_name: str,
    group_name: str,
    hosts: list[dict[str, str]],
    skip_ips: set[str] | None = None,
    strategy: str | None = None,
) -> None:
    """按策略名分发一次集群监控；未知策略回退默认策略并提示。"""
    name = strategy or DEFAULT_STRATEGY
    handler = _MONITOR_STRATEGIES.get(name)
    if handler is None:
        safe_print(
            "[!] 未知监控策略 {}（服务 {}），回退默认策略 {}".format(
                name, service_name, DEFAULT_STRATEGY
            )
        )
        handler = _MONITOR_STRATEGIES[DEFAULT_STRATEGY]
    handler(context, service_name, group_name, hosts, skip_ips)


def _strategy_generic(
    context: dict[str, Any],
    service_name: str,
    group_name: str,
    hosts: list[dict[str, str]],
    skip_ips: set[str] | None,
) -> None:
    """默认策略适配器：通用集群监控。"""
    monitor_generic_cluster(
        service_name,
        group_name,
        hosts,
        context["default_user"],
        context["logging_config"],
        context["enable_console"],
        context["enable_file"],
        skip_ips,
        executor=context["executor"],
    )


def _strategy_service_port_map(
    context: dict[str, Any],
    service_name: str,
    group_name: str,
    hosts: list[dict[str, str]],
    skip_ips: set[str] | None,
) -> None:
    """service_port_map 策略适配器：JAR 应用监控。"""
    monitor_jar_cluster(
        group_name,
        hosts,
        context["jar_clusters"],
        context["default_user"],
        context["logging_config"],
        context["enable_console"],
        context["enable_file"],
        service_name,
        skip_ips,
        executor=context["executor"],
    )


register_monitor_strategy(DEFAULT_STRATEGY, _strategy_generic)
register_monitor_strategy("service_port_map", _strategy_service_port_map)


""" =============== 主入口 =============== """


def _group_host_sets(
    group_names: list[str], hosts_by_group: dict[str, list[dict[str, str]]]
) -> dict[str, frozenset[str]]:
    """把每个组的主机解析成 IP 集合并丢弃空 IP。"""
    return {
        name: frozenset(
            ip
            for ip in (_resolve_cluster_ip(item) for item in (hosts_by_group.get(name) or []))
            if ip
        )
        for name in group_names
    }


def _is_aggregate_parent(
    name: str, host_sets: dict[str, frozenset[str]], group_names: list[str]
) -> bool:
    """判断 ``name`` 是否为「被另一个匹配组完全包含」的聚合父组。"""
    return any(
        # OCR 批次二十七：子集测试必须跳过空集合——空集是任何非空集合的
        # 真子集，只要存在一个匹配前缀的空组，所有非空候选都会被误判成
        # 「父组」而被剔除，回退分支又按清单顺序把聚合父组（如 jar）加回，
        # 重新引入本函数要消除的重复监控。
        host_sets[other]
        and other != name
        and (
            host_sets[other] < host_sets[name]  # 真子集：name 是父组
            or (host_sets[other] == host_sets[name] and other < name)  # 同集合：按名字留一个
        )
        for other in group_names
    )


def _add_uncovered_groups(
    keep: list[str], group_names: list[str], host_sets: dict[str, frozenset[str]]
) -> None:
    """把含子组覆盖不到主机的父组按清单顺序补回 ``keep``。"""
    covered: set[str] = set()
    for name in keep:
        covered |= host_sets[name]
    for name in group_names:
        if name in keep or not host_sets[name]:
            continue
        if host_sets[name] - covered:
            keep.append(name)
            covered |= host_sets[name]


def _select_finest_groups(
    group_names: list[str], hosts_by_group: dict[str, list[dict[str, str]]]
) -> list[str]:
    """从匹配到的组里剔除「聚合父组」，只保留最细粒度的组。

    ``hosts.ini`` 同时存在 ``[jar:children]``（49 台）与 ``[jar_a]`` / ``[jar_b]``，
    解析后 ``jar`` 的成员等于 ``jar_a + jar_b``。按前缀匹配会把父子组都选中，
    同一台主机因此被监控 2~3 遍。这里丢掉「成员被另一个匹配组完全包含」的父组。

    父组若含有子组覆盖不到的成员（清单写错或子组拆分不全），父组仍然保留，
    由 :func:`_pending_hosts` 按 IP 去重，既不多跑也不漏主机。
    """
    host_sets = _group_host_sets(group_names, hosts_by_group)

    keep = [
        name
        for name in group_names
        if host_sets[name] and not _is_aggregate_parent(name, host_sets, group_names)
    ]

    _add_uncovered_groups(keep, group_names, host_sets)

    return [name for name in group_names if name in keep]


def _monitor_specified_services(
    specified_services: dict[str, str],
    services: dict[str, Any],
    hosts_by_group: dict[str, list[dict[str, str]]],
    cfg: dict[str, Any],
    default_user: str,
    logging_config: dict[str, Any],
    enable_console: bool,
    enable_file: bool,
    executor: Any = None,
) -> list[str]:
    """监控指定的服务；返回清单里不存在的集群名（由调用方收尾后统一报错）。

    评审：无效显式目标（``-jar typo``）此前被静默跳过，``nothing_selected``
    保持为空，命令 exit 0 但什么都没监控——与 ``--all`` 分支修过的静默失败
    同类。这里不再吞掉，交由 ``main()`` 在临时文件落盘、logger 关闭后抛出。
    """
    context = _build_monitor_context(
        cfg, default_user, logging_config, enable_console, enable_file, executor
    )
    missing: list[str] = []
    for svc_name, cluster_name in specified_services.items():
        if cluster_name not in hosts_by_group:
            missing.append("{}:{}".format(svc_name, cluster_name))
            continue
        strategy = _service_strategy(services[svc_name])
        _run_cluster_strategy(
            context, svc_name, cluster_name, hosts_by_group[cluster_name], None, strategy
        )
    return missing


def _monitor_all_services(
    services: dict[str, Any],
    hosts_by_group: dict[str, list[dict[str, str]]],
    cfg: dict[str, Any],
    default_user: str,
    logging_config: dict[str, Any],
    enable_console: bool,
    enable_file: bool,
    executor: Any = None,
) -> None:
    """监控所有服务（聚合父组自动剔除，同一主机同一服务只监控一次）"""
    context = _build_monitor_context(
        cfg, default_user, logging_config, enable_console, enable_file, executor
    )

    # 每个服务先选出最细粒度组；再按 hosts.ini 原有顺序展开，输出顺序与以前一致
    selected: dict[str, str] = {}
    for svc_name, meta in services.items():
        prefix = meta.get("prefix", svc_name)
        candidates = [g for g in hosts_by_group if g.startswith(prefix)]
        for group_name in _select_finest_groups(candidates, hosts_by_group):
            selected.setdefault(group_name, svc_name)

    if not selected:
        # --all 但清单里没有任何分组能对上 monitor.services 的 prefix。
        # 原实现这里直接走完循环、输出空结果、exit 0 —— 清单分组改名或
        # framework.yaml 服务表写错后，cron 永远显示「监控正常」。
        raise utils.ValidationError(
            "清单中没有任何分组与 monitor.services 声明的服务匹配；本次未监控"
            "任何主机。请检查 hosts.yml 的分组名（形如 jar_<集群>）与"
            "framework.yaml 的 monitor.services.prefix。"
        )

    seen_ips: dict[str, set[str]] = {}
    for g, hosts in hosts_by_group.items():
        matched_svc = selected.get(g)
        if matched_svc is None:
            continue

        skip_ips = seen_ips.setdefault(matched_svc, set())
        _run_cluster_strategy(
            context, matched_svc, g, hosts, skip_ips, _service_strategy(services[matched_svc])
        )


def _write_temp_results(logging_config: dict[str, Any], enable_console: bool = True) -> None:
    """写入临时结果

    评审 P2-3：``alert`` 的规则 glob 是 ``jar_*/jar_*.txt``，会同时命中本函数
    写出的 ``<module>_temp.txt``。原实现用 ``write_lines``（先截断再写），
    告警恰好在写入窗口扫描时会读到半行 JSON → 解析失败 → 该条漏报。
    与 ``output_store.write_results`` 口径统一，改走 ``atomic_write_lines``。

    评审：``--json`` 模式下控制台被禁用（``enable_console = args.console and
    not args.json_mode``），机器可读 payload 由 ``fmt.output_result()`` 统一
    输出；本函数若无条件 ``safe_print`` 会在 payload 前混入原始文本行，破坏
    下游 JSON 解析，因此按 ``enable_console`` 门控。
    """
    output_root = logging_config["output_dir"]
    # 评审 P2-12：输出编码统一走配置（原 gbk 写死，与同模块 utf-8 日志混用）
    encoding = str(logging_config.get("encoding") or "utf-8")
    for key, lines in _cluster_temp_lines.items():
        if not lines:
            continue
        module_name, cluster_name = key.split(":", 1)
        base_subdir = logging_config["output_subdirs"].get(module_name, module_name)
        cluster_dir = os.path.join(output_root, base_subdir, cluster_name)
        utils.ensure_dir(cluster_dir)
        temp_path = os.path.join(cluster_dir, "{}_temp.txt".format(module_name))
        utils.atomic_write_lines(temp_path, [line + "\n" for line in lines], encoding=encoding)
        if enable_console:
            safe_print("{}/{} 实时结果已写入: {}".format(module_name, cluster_name, temp_path))


def _close_cluster_loggers() -> None:
    """关闭并移除本轮建立的所有 handler（评审 P3-15）。

    ``FileHandler`` 常开直到进程退出，一次 ``--all`` 会按集群数累积句柄；
    同进程反复调用 ``main()``（测试/调度器内联调用）时更会持续增长。
    所有结果此时都已落盘，收尾关闭是安全的。
    """
    for logger in list(_cluster_loggers.values()):
        for handler in logger.handlers[:]:
            try:
                handler.flush()
                handler.close()
            except (OSError, ValueError):
                pass
            logger.removeHandler(handler)
    _cluster_loggers.clear()


def _setup_parser(service_names: list[str]) -> argparse.Namespace:
    """设置命令行参数"""
    parser = argparse.ArgumentParser(description="按集群监控服务")
    for svc_name in service_names:
        parser.add_argument(
            "-{}".format(svc_name),
            metavar="{}集群名".format(svc_name),
            help="监控指定 {} 集群".format(svc_name),
        )
    parser.add_argument(
        "--cluster",
        "-c",
        metavar="集群标识",
        help="监控指定集群的所有服务（如 a 或 b），自动展开为 -jar jar_a -nacos nacos_a 等",
    )
    parser.add_argument("--all", action="store_true", help="监控所有集群")
    parser.add_argument("--no-console", "-no", action="store_false", dest="console")
    parser.add_argument("--with-log", action="store_true", help="写日志文件")
    parser.add_argument("--inventory", "-i", type=str, help="指定 inventory 目录")
    parser.add_argument(
        "--json", action="store_true", dest="json_mode", help="以 JSON 格式输出结果"
    )
    parser.set_defaults(console=True)
    return parser.parse_args()


def _resolve_requested_services(
    args: argparse.Namespace,
    service_names: list[str],
    services: dict[str, Any],
    hosts_by_group: dict[str, list[dict[str, str]]],
) -> dict[str, str]:
    """Resolve explicit service selections from CLI arguments."""
    specified_services: dict[str, str] = {}
    for svc_name in list(services.keys()):
        value = getattr(args, svc_name, None)
        if value:
            specified_services[svc_name] = value
    if not args.cluster:
        return specified_services

    cluster_suffix = args.cluster.lower().strip()
    for svc_name in service_names:
        group_name = "{}_{}".format(svc_name, cluster_suffix)
        if group_name in hosts_by_group and svc_name not in specified_services:
            specified_services[svc_name] = group_name
    return specified_services


def _warn_nothing_selected(fmt: Any, args: argparse.Namespace) -> str:
    """未匹配到任何监控目标时明确告警，并返回用于中止的错误信息。

    只 warning 不返回错误的话，cron 看到的仍然是 exit 0 —— 「清单分组改名后
    一台主机都没监控」与「全部主机正常」在退出码上完全一样，这属于监控静默
    失效。调用方负责在收尾（写临时结果、关闭 logger）之后抛出。
    """
    if args.cluster:
        message = (
            "inventory 中未找到集群 {} 对应的分组（形如 jar_{}）；"
            "本次未监控任何主机，请检查清单格式（hosts.ini / hosts.yml）"
            "与分组名。".format(args.cluster, args.cluster)
        )
    else:
        message = "未指定监控目标（--all / -jar xxx / --cluster x）；本次未监控任何主机。"
    fmt.warning(message)
    return message


def _collect_results() -> list[dict[str, Any]]:
    """Collect all JSON monitoring results from in-memory temp buffers."""
    all_results: list[dict[str, Any]] = []
    for lines in _cluster_temp_lines.values():
        for line in lines:
            with contextlib.suppress(json.JSONDecodeError):
                all_results.append(json.loads(line))
    return all_results


def _prepare_monitor_context(
    args: argparse.Namespace,
) -> tuple[dict[str, Any], dict[str, Any], str, bool, bool, dict[str, Any]]:
    """解析参数并准备监控上下文（main 辅助）。

    OCR 批次二十七：删除从未被读取的 ``services`` / ``service_names`` / ``fmt``
    形参（函数体内只读 ``args`` 与模块级 ``utils``），避免调用方误以为
    这些参数会生效。
    """
    if args.inventory:
        utils.set_inventory_base(args.inventory)
    cfg = utils.get_monitoring_config()
    if not utils.validate_config(cfg, strict=False):
        raise ConfigParseError("监控配置验证失败")
    logging_config = load_output_config()
    default_user = cfg.get("default_user", "wasadmin")
    enable_console = bool(args.console and not args.json_mode)
    enable_file = bool(args.with_log or not enable_console or args.all)
    raw = utils.get_raw_inventory()
    hosts_by_group = raw.get("hosts_by_group", {}) or {}
    return (cfg, logging_config, default_user, enable_console, enable_file, hosts_by_group)


@safe_main
def main() -> None:
    """命令行解析与监控任务分发"""
    from common.output import create_formatter
    from modules.monitor.process_monitor.config import SERVICES

    services = SERVICES
    service_names = list(services.keys())

    # 评审：同进程二次调用 main()（测试/调度器内联/重入）时，上一轮的
    # JSON 行必须清空，否则 _write_temp_results 会把旧结果重写进本轮的
    # <module>_temp.txt，_collect_results 也会把陈旧记录交给 fmt.success。
    # 注意不能在 _close_cluster_loggers() 里清——收尾后 _collect_results
    # 与 fmt.success 仍依赖这份数据。
    _cluster_temp_lines.clear()

    args = _setup_parser(service_names)
    fmt = create_formatter(json_mode=args.json_mode, command="monitor")

    (cfg, logging_config, default_user, enable_console, enable_file, hosts_by_group) = (
        _prepare_monitor_context(args)
    )

    fmt.info("开始监控，时间：{}".format(utils.format_timestamp("%Y-%m-%d %H:%M:%S")))

    specified_services = _resolve_requested_services(args, service_names, services, hosts_by_group)

    # 评审 P2-6：整个监控过程共用一个线程池。原实现每组各建一个、组间串行，
    # --all 的墙钟时间等于各组探测耗时之和；共用后总并发仍由
    # _MAX_PROBE_WORKERS 封顶。
    # OCR 批次二十七：如实修正注释——executor.map 按组阻塞，组与组之间
    # 实际仍是串行执行，共享池只省掉每组建池的开销，不提供组间并行。
    from concurrent.futures import ThreadPoolExecutor

    nothing_selected = ""
    missing_targets: list[str] = []
    with ThreadPoolExecutor(max_workers=_MAX_PROBE_WORKERS) as executor:
        if args.all and not specified_services:
            _monitor_all_services(
                services,
                hosts_by_group,
                cfg,
                default_user,
                logging_config,
                enable_console,
                enable_file,
                executor=executor,
            )
        elif specified_services:
            missing_targets = _monitor_specified_services(
                specified_services,
                services,
                hosts_by_group,
                cfg,
                default_user,
                logging_config,
                enable_console,
                enable_file,
                executor=executor,
            )
        else:
            nothing_selected = _warn_nothing_selected(fmt, args)

    _write_temp_results(logging_config, enable_console=enable_console)
    _close_cluster_loggers()

    # 收尾之后再抛：保证 logger 已关闭、临时结果已落盘，同时让退出码非零
    if nothing_selected:
        raise utils.ValidationError(nothing_selected)
    if missing_targets:
        raise utils.ValidationError(
            "以下显式指定的集群在清单中不存在（未监控任何目标）: {}".format(
                ", ".join(missing_targets)
            )
        )

    # 收集所有监控结果（依赖 _cluster_temp_lines，与 logger 无关）
    all_results = _collect_results()
    fmt.success(
        "监控完成", data={"results": all_results, "temp_files": list(_cluster_temp_lines.keys())}
    )
    fmt.output_result()


if __name__ == "__main__":
    main()


# ============================================================
# cli.py 唯一路由自注册（评审 #2）：import 时注册；
# 脚本模式（python3 xxx.py）运行时由 __main__ guard 跳过
# ============================================================
if __name__ != "__main__":
    from common.entrypoint import register_module_entry

    register_module_entry("monitor")
