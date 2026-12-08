#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Inventory 构造辅助函数（评审 P2-7/#9：为 inventory_utils 控制文件行数。

从 common/inventory_utils 拆出的小型纯函数，供旧监控配置构建与主机解析复用。
"""

from __future__ import annotations

import sys
from typing import Any, Collection, Sequence


def expand_group_hosts(group_items: list[dict[str, str]]) -> list[str]:
    """展开主机组列表为具体 IP 列表。"""
    expanded: list[str] = []
    for item in group_items:
        ip = item.get("ansible_host") or item.get("name")
        if ip:
            expanded.append(ip)
    return expanded


def is_app_host(
    inventory_name: str, hosts_enabled: dict[str, Any], app_host_names: Collection[str]
) -> bool:
    """判断主机是否为已启用的应用主机（按组归属判定，取代名字前缀）。

    ``app_host_names`` 为归属于任一 ``service_port_map`` 策略服务组的主机名集合，
    由 ``collect_app_host_names`` 依据已注册服务的前缀配置动态收集，
    新增应用服务类型时无需改代码。
    """
    if inventory_name not in app_host_names:
        return False
    return hosts_enabled.get(inventory_name) is not False


def app_service_prefixes() -> list[str]:
    """返回所有 ``service_port_map`` 策略服务的前缀（应用主机判定依据）。

    新增应用类服务类型只要在 ``framework.yaml`` 注册为
    ``strategy: service_port_map``，其同名前缀分组即自动纳入应用主机判定。
    """
    try:
        from common.framework_config import get_services

        services = get_services() or {}
    except (ImportError, OSError, ValueError, TypeError) as exc:
        # OCR 批次二十五：静默降级会让 public 等非 jar 前缀的应用主机
        # 在监控配置里整体消失且无人察觉，必须至少留一条告警。
        print(
            "[!] 读取 monitor.services 失败，应用主机判定回退到 jar 组: {}".format(exc),
            file=sys.stderr,
        )
        services = {}
    prefixes: list[str] = []
    for name, meta in services.items():
        # OCR 批次二十五：get_services 只做了 cast 未校验结构，非映射值
        # （如 `jar: service_port_map`）会让 (meta or {}).get 抛 AttributeError
        meta = meta if isinstance(meta, dict) else {}
        if meta.get("strategy") == "service_port_map":
            prefixes.append(meta.get("prefix") or name)
    if not prefixes:
        prefixes = ["jar"]
    return prefixes


def collect_app_host_names(
    hosts_by_group: dict[str, list[dict[str, str]]], prefixes: Sequence[str]
) -> set[str]:
    """收集归属于任一应用服务前缀分组的主机名集合。"""
    names: set[str] = set()
    for group, items in (hosts_by_group or {}).items():
        if any(group.startswith(prefix) for prefix in prefixes):
            for item in items:
                name = item.get("name")
                if name:
                    names.add(name)
    return names


def build_legacy_header(jar_group_vars: dict[str, Any], default_user: str) -> dict[str, Any]:
    """构造旧监控配置头部（含 jar_clusters 占位）。"""
    return {
        "default_user": default_user,
        "deploy_base": jar_group_vars.get("deploy_base"),
        "log_base": jar_group_vars.get("log_base"),
        "start_script_name": jar_group_vars.get("start_script_name"),
        "jar_clusters": {},
    }


def find_host_in_groups(
    host: str,
    hosts_by_group: dict[str, list[dict[str, str]]],
) -> str | None:
    """在所有主机组中按名字查找并返回其 ansible_host。"""
    for entries in hosts_by_group.values():
        match = next((item for item in entries if item.get("name") == host), None)
        if match and match.get("ansible_host") != host:
            return match.get("ansible_host")
    return None
