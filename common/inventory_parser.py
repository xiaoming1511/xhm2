#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Ansible 清单解析器（YAML 为主，兼容旧 ini 文本格式）。

清单文件统一为 ``hosts.yml``（``hosts.ini`` 已废除，不再作为候选文件名）。
解析器仍保留 ini 文本解析函数（``parse_host_entry`` 等），用于兼容旧数据与
一次性校验脚本；新部署只维护 YAML 一份，避免两份清单逐组逐机手工对齐。
"""
from __future__ import annotations

import logging
import os
import re
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

HostGroups = Dict[str, List[Dict[str, str]]]

INVENTORY_FILE_NAMES: Tuple[str, ...] = ("hosts.yml", "hosts.yaml")

# `_yaml_group_nodes` 的文件级缓存：同一进程里 enabled 判定与分组解析各需要
# 一次完整的 yaml.safe_load，原实现等于把整份清单解析两遍（实测 PyYAML 纯
# Python 解析 6.4KB 约 15ms，两次 30ms；本机没装 libyaml 时无法更快）。
# 键包含 (mtime_ns, size)，清单改写后自动失效；多线程下最坏只是重复解析一次。
_YAML_NODES_CACHE: Dict[str, Tuple[Tuple[int, int], Dict[str, Any]]] = {}
_YAML_NODES_LOCK = threading.Lock()


def parse_group_header(line: str) -> Optional[str]:
    """解析 inventory 分组头如 [jar_a] 并返回组名。"""
    if line.startswith("[") and line.endswith("]"):
        return line[1:-1].strip()
    return None


def parse_host_entry(parts: List[str]) -> Tuple[str, str]:
    """解析一行主机条目为 (name, ansible_host IP)。"""
    name = parts[0]
    ip = name
    for item in parts[1:]:
        if item.startswith("ansible_host="):
            ip = item.split("=", 1)[1]
            break
    return name, ip


def split_group_name(group: str) -> Tuple[str, str]:
    """拆分组名与后缀（如 jar_a -> ('jar', 'a')）。"""
    if ":" in group:
        name, kind = group.split(":", 1)
        return name, kind
    return group, "hosts"


# 评审 L5：范围展开上限。jara[1:999999] 这类输入会把百万级主机名全部
# 展开进内存，随后还会逐个 SSH —— 一个笔误就能拖死控制机。
_MAX_EXPAND_HOSTS = 10000


def expand_host_pattern(name: str) -> List[str]:
    """展开主机范围模式（如 jara[1:3]）为具体主机名列表。"""
    match = re.match(r"^([^\[]+)\[(\d+):(\d+)\](.*)$", name)
    if not match:
        return [name]
    prefix, start_raw, end_raw, suffix = match.groups()
    start, end = int(start_raw), int(end_raw)
    if abs(end - start) + 1 > _MAX_EXPAND_HOSTS:
        raise ValueError(
            "主机范围展开数量过大（{} > {}）: {}".format(
                abs(end - start) + 1, _MAX_EXPAND_HOSTS, name))
    step = 1 if end >= start else -1
    if len(start_raw) == len(end_raw) and len(start_raw) > 1 and start_raw.startswith("0"):
        width = len(start_raw)
        return [
            "{}{}{}".format(prefix, str(i).zfill(width), suffix)
            for i in range(start, end + step, step)
        ]
    return [
        "{}{}{}".format(prefix, i, suffix)
        for i in range(start, end + step, step)
    ]


def dedupe_hosts(hosts: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """按 (name, ansible_host) 去重主机条目列表。"""
    seen = set()
    out = []
    for host in hosts:
        key = (host.get("name"), host.get("ansible_host"))
        if key in seen:
            continue
        seen.add(key)
        out.append(host)
    return out


def _add_host_entry(
    group: str,
    line: str,
    direct_groups: HostGroups,
    hosts_addr_map: Dict[str, str],
) -> None:
    """将一行主机条目追加到直接分组并处理范围展开。"""
    name, ip = parse_host_entry(line.split())
    for expanded_name in expand_host_pattern(name):
        expanded_ip = ip if ip != name else expanded_name
        direct_groups.setdefault(group, []).append({
            "name": expanded_name,
            "ansible_host": expanded_ip,
        })
        if "ansible_host=" in line:
            hosts_addr_map[expanded_name] = expanded_ip


def read_inventory_sections(file_path: str) -> Tuple[HostGroups, Dict[str, List[str]], Dict[str, str]]:
    """读取 hosts.ini 各分组及主机条目。"""
    direct_groups: HostGroups = {}
    child_groups: Dict[str, List[str]] = {}
    hosts_addr_map: Dict[str, str] = {}
    current: Optional[str] = None
    current_kind = "hosts"

    with open(file_path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith(("#", ";")):
                continue
            group = parse_group_header(line)
            if group is not None:
                current, current_kind = split_group_name(group)
                target = child_groups if current_kind == "children" else direct_groups
                target.setdefault(current, [])
                continue
            if current is None:
                continue
            if current_kind == "children":
                child_groups.setdefault(current, []).append(line.split()[0])
            else:
                _add_host_entry(current, line, direct_groups, hosts_addr_map)
    return direct_groups, child_groups, hosts_addr_map


def resolve_inventory_groups(
    direct_groups: HostGroups,
    child_groups: Dict[str, List[str]],
    hosts_addr_map: Dict[str, str],
) -> HostGroups:
    """解析 inventory 分组、聚合组与主机映射关系。"""
    def resolve_group(group: str, stack: Optional[List[str]] = None) -> List[Dict[str, str]]:
        """解析单个分组的层级结构与子组。"""
        stack = stack or []
        if group in stack:
            return []
        # OCR 批次二十六：resolve_group 原先无记忆化，菱形/深层嵌套 children
        # 图中同一子树会随路径数被重复解析与去重（工作量随深度指数增长）。
        # 每个子分组只解析一次并复用结果，保持线性复杂度。
        if group in _memo:
            return _memo[group]
        resolved = list(direct_groups.get(group, []))
        for child in child_groups.get(group, []):
            resolved.extend(resolve_group(child, [*stack, group]))
        normalized = []
        for item in resolved:
            name = item.get("name", "")
            ip = hosts_addr_map.get(name, item.get("ansible_host", name))
            normalized.append({"name": name, "ansible_host": ip})
        result = dedupe_hosts(normalized)
        _memo[group] = result
        return result
    _memo: Dict[str, List[Dict[str, str]]] = {}

    group_names = sorted(set(direct_groups.keys()) | set(child_groups.keys()))
    return {group: resolve_group(group) for group in group_names}


def resolve_inventory_file(base_dir: str) -> str:
    """返回清单文件路径（hosts.yml 优先，其次 hosts.yaml）。

    hosts.ini 已废除，不再参与选择：即使目录里还残留旧 ini，也不会被误当成
    生效清单。两者都不存在时返回 hosts.yml 路径，便于调用方在告警里指出
    期望位置（缺失时 Ansible 会报 ``Unable to parse ... as an inventory source``）。
    """
    for name in INVENTORY_FILE_NAMES:
        candidate = os.path.join(base_dir, name)
        if os.path.exists(candidate):
            return candidate
    return os.path.join(base_dir, INVENTORY_FILE_NAMES[0])


# ============ 清单格式注册表（扩展点） ============
#
# 一种格式 = 三个回调：``match``（能否处理该文件）、``read_sections``（分组/子组/
# 地址映射）与 ``read_enabled``（主机 enabled 标记）。原先「是不是 YAML」的判断
# 分散在 load_inventory_file / read_enabled_flags 两处、各自再 if/else 选实现，
# 想加第三种格式（如 JSON 清单）就得同时改这两个函数。现在只要
# register_inventory_format() 登记一次，两个入口都自动支持。
#
# 登记顺序即匹配优先级；``ini`` 作为兜底（match 恒真）排在最后。
InventorySectionsReader = Callable[
    [str], Tuple[HostGroups, Dict[str, List[str]], Dict[str, str]]]
InventoryEnabledReader = Callable[[str], Dict[str, bool]]
_FORMATS: Dict[str, Dict[str, Any]] = {}
_DEFAULT_FORMAT = "ini"


def register_inventory_format(name: str, *, match: Callable[[str], bool],
                              read_sections: InventorySectionsReader,
                              read_enabled: InventoryEnabledReader,
                              replace: bool = False) -> None:
    """登记一种清单格式。

    Args:
        name: 格式名（如 ``yaml`` / ``ini``），用于提示与自检
        match: ``match(file_path) -> bool``，按登记顺序取第一个命中的格式
        read_sections: 解析分组/子组/地址映射
        read_enabled: 解析主机 enabled 标记
        replace: 重名时是否覆盖（覆盖不会改变优先级顺序）

    Raises:
        ValueError: 参数非法或重名且 ``replace=False``
    """
    key = str(name or "").strip()
    if not key or not callable(match) or not callable(read_sections) \
            or not callable(read_enabled):
        raise ValueError(
            "register_inventory_format: 格式名、match、read_sections、read_enabled 都必须合法")
    if key in _FORMATS and not replace:
        raise ValueError(
            "register_inventory_format: 格式 {} 已登记（如需覆盖请传 replace=True）".format(key))
    _FORMATS[key] = {
        "match": match,
        "read_sections": read_sections,
        "read_enabled": read_enabled,
    }


def available_inventory_formats() -> List[str]:
    """返回已登记的清单格式名（按匹配优先级排序）。"""
    return list(_FORMATS)


def detect_inventory_format(file_path: str) -> str:
    """返回该清单文件的格式名；未命中任何格式时回退默认格式。"""
    for name, entry in _FORMATS.items():
        try:
            if entry["match"](file_path):
                return name
        except (TypeError, AttributeError):
            # 畸形路径（None 等）按不匹配处理，继续尝试下一种格式
            continue
    return _DEFAULT_FORMAT


def _format_entry(file_path: str) -> Dict[str, Any]:
    """取该文件对应的格式登记项（含兜底默认格式）。"""
    return _FORMATS[detect_inventory_format(file_path)]


def _is_yaml_inventory(file_path: str) -> bool:
    """按扩展名判断清单是否为 YAML 格式（兼容保留，内部走格式注册表）。"""
    return detect_inventory_format(file_path) == "yaml"


def _as_dict(value: Any) -> Dict[str, Any]:
    """把 None / 非字典值统一成空字典，减少调用方的分支判断。"""
    return value if isinstance(value, dict) else {}


def _yaml_group_nodes(file_path: str) -> Dict[str, Any]:
    """读取 hosts.yml，返回 ``all.children`` 节点表（空文件返回空字典）。

    带 (mtime_ns, size) 缓存：一份清单在一次进程生命周期内只解析一次。
    缓存内容是**只读**的解析结果，调用方只读取不修改（见 _enabled_flags_yaml
    与 read_inventory_sections_yaml）。
    """
    import yaml

    try:
        stat = os.stat(file_path)
        cache_key = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}

    with _YAML_NODES_LOCK:
        hit = _YAML_NODES_CACHE.get(file_path)
        if hit is not None and hit[0] == cache_key:
            return hit[1]

    with open(file_path, "r", encoding="utf-8") as handle:
        data = _as_dict(yaml.safe_load(handle))
    children = _as_dict(_as_dict(data.get("all")).get("children"))

    with _YAML_NODES_LOCK:
        _YAML_NODES_CACHE[file_path] = (cache_key, children)
    return children


def _yaml_host_entries(pattern: str, host_vars: Any,
                       default_ip: str) -> List[Tuple[str, str]]:
    """把一条 YAML 主机条目（可含范围写法）展开成 (主机名, 地址) 列表。"""
    ip = str(_as_dict(host_vars).get("ansible_host") or default_ip or pattern)
    names = expand_host_pattern(str(pattern))
    if ip == pattern:
        return [(name, name) for name in names]
    return [(name, ip) for name in names]


def read_inventory_sections_yaml(
    file_path: str,
) -> Tuple[HostGroups, Dict[str, List[str]], Dict[str, str]]:
    """读取 hosts.yml 各分组、子组与主机地址（结构对齐 ini 版）。

    只解析 ``all.children``，与 ansible 的 YAML inventory 规范一致；
    主机值可为空（范围写法 ``jara[1:8]:``），组 vars 的 ansible_host
    作为该组主机的默认地址。
    """
    direct_groups: HostGroups = {}
    child_groups: Dict[str, List[str]] = {}
    hosts_addr_map: Dict[str, str] = {}

    for group, node in _yaml_group_nodes(file_path).items():
        node = _as_dict(node)
        default_ip = str(_as_dict(node.get("vars")).get("ansible_host") or "")
        for pattern, host_vars in _as_dict(node.get("hosts")).items():
            for name, address in _yaml_host_entries(str(pattern), host_vars, default_ip):
                direct_groups.setdefault(group, []).append(
                    {"name": name, "ansible_host": address})
                if address != name:
                    hosts_addr_map[name] = address
        for child in _as_dict(node.get("children")):
            child_groups.setdefault(group, []).append(str(child))
    return direct_groups, child_groups, hosts_addr_map


def _as_bool(value: Any) -> bool:
    """把 YAML 的 true/false/"false"/0 统一转成布尔值。"""
    # OCR 批次二十六：显式处理 None——str(None) 是 "None"，不在 falsy 元组里，
    # 会导致 YAML 中 `enabled:`（null）被误判为启用。null 与空值口径保持一致。
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("false", "0", "no", "off", "")


def _enabled_flags_yaml(file_path: str) -> Dict[str, bool]:
    """从 hosts.yml 收集 enabled 标记（组 vars 为默认值，主机级覆盖）。"""
    flags: Dict[str, bool] = {}
    for _group, node in _yaml_group_nodes(file_path).items():
        node = _as_dict(node)
        group_enabled = _as_bool(_as_dict(node.get("vars")).get("enabled", True))
        for pattern, host_vars in _as_dict(node.get("hosts")).items():
            enabled = _as_bool(_as_dict(host_vars).get("enabled", group_enabled))
            try:
                names = expand_host_pattern(str(pattern))
            except ValueError:
                # OCR 批次二十五：单个畸形 pattern（如 jara[1:999999] 超过
                # 展开上限）不应中断整个 enabled 扫描——否则所有被显式
                # 禁用的主机都会被当成 enabled，监控误报一片。
                continue
            for name in names:
                flags[name] = enabled
    return flags


def _enabled_flags_ini(file_path: str) -> Dict[str, bool]:
    """从 hosts.ini 收集 enabled 标记（行为与原实现一致）。"""
    flags: Dict[str, bool] = {}
    with open(file_path, "r", encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if parse_group_header(line) is not None:
                continue
            parts = line.split()
            enabled = True
            for item in parts[1:]:
                if item.startswith("enabled="):
                    enabled = item.split("=", 1)[1].lower() != "false"
            flags[parts[0]] = enabled
    return flags


def read_enabled_flags(file_path: str) -> Dict[str, bool]:
    """读取主机 enabled 标记，自动适配已登记的清单格式。"""
    if not file_path or not os.path.exists(file_path):
        return {}
    return _format_entry(file_path)["read_enabled"](file_path)


def load_inventory_file(
    file_path: str,
    warn: Optional[Callable[[str], None]] = None,
) -> Tuple[HostGroups, List[str], Dict[str, str]]:
    """加载清单文件（按格式注册表自动识别），返回分组/主机/地址映射。"""
    if not os.path.exists(file_path):
        return {}, [], {}
    try:
        direct, children, addr_map = _format_entry(file_path)["read_sections"](file_path)
        hosts_by_group = resolve_inventory_groups(direct, children, addr_map)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        # OCR 批次二十八：只把预期失败（文件 IO / range 展开 / YAML 语法）
        # 降级为空清单；resolve_inventory_groups 里的 TypeError/AttributeError
        # 等程序错误不再被吞掉。且无论调用方是否传 warn 都会留痕。
        message = "[!] Ansible 清单读取失败 ({}): {}".format(file_path, exc)
        if warn:
            warn(message)
        else:
            logging.warning(message)
        return {}, [], {}

    all_hosts: List[str] = []
    # OCR 批次二十六：原实现用列表线性扫描去重，O(n²)；范围展开最多可达
    # _MAX_EXPAND_HOSTS 个主机，坏清单下是数亿次字符串比较。改用 set 做成员判断。
    seen_hosts = set()
    for hosts in hosts_by_group.values():
        for item in hosts:
            name = item.get("name")
            if name and name not in seen_hosts:
                seen_hosts.add(name)
                all_hosts.append(name)
    return hosts_by_group, all_hosts, addr_map


# 兼容旧名：历史脚本/crontab 可能仍按 load_hosts_ini_file 引用
load_hosts_ini_file = load_inventory_file


# ============ 内置格式登记（顺序即优先级） ============
# yaml 先匹配（扩展名 .yml/.yaml）；ini 作为兜底恒真，必须最后登记。
register_inventory_format(
    "yaml",
    match=lambda path: str(path or "").lower().endswith((".yml", ".yaml")),
    read_sections=read_inventory_sections_yaml,
    read_enabled=_enabled_flags_yaml,
)
register_inventory_format(
    "ini",
    match=lambda path: True,
    read_sections=read_inventory_sections,
    read_enabled=_enabled_flags_ini,
)
