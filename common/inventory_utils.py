#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Ansible inventory parsing and monitoring config helpers."""

from __future__ import annotations

import os
import re
import sys
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple

import common.inventory_helpers as inventory_helpers
from common.inventory_parser import resolve_inventory_file


def _lazy_import_utils():
    """Import ``common.utils`` lazily to avoid circular imports."""
    from common import utils
    return utils


try:
    from common.framework_config import (
        get as _fc_get,
    )
    from common.framework_config import (
        get_encodings as _fc_enc,
    )
    from common.framework_config import (
        get_ssh_user as _fc_ssh,
    )
except ImportError:
    def _fc_get(section, key=None, default=None):
        """Fallback config getter used before the config layer is ready."""
        return default

    def _fc_ssh():
        """Fallback SSH user used before the config layer is ready."""
        return "wasadmin"

    def _fc_enc():
        """Fallback text encodings used before the config layer is ready."""
        return ("utf-8", "gbk", "gb18030", "latin-1")


def _resolve_inventory_base() -> str:
    """Resolve the active inventory base path.

    委托 ``common.paths.get_inventory_base``：布局探测（向上找 framework.yaml）
    与「本地优先、配置兜底」的策略统一在 paths 一处维护，避免各模块各算一套
    层级推导——此前本函数自行 ``dirname`` 两次，扁平布局下会多跳一层。
    """
    from common.paths import get_inventory_base
    return get_inventory_base()


ANSIBLE_INVENTORY_BASE: str = _resolve_inventory_base()
# 清单统一为 YAML（hosts.ini 已废除）：目录里即使残留 ini 也不会被选中，
# 避免旧清单覆盖新清单导致解析出过期的主机表。
ANSIBLE_INVENTORY_FILE: str = resolve_inventory_file(ANSIBLE_INVENTORY_BASE)
ANSIBLE_GROUP_VARS_DIR: str = os.path.join(ANSIBLE_INVENTORY_BASE, "group_vars")
ANSIBLE_HOST_VARS_DIR: str = os.path.join(ANSIBLE_INVENTORY_BASE, "host_vars")
ANSIBLE_ALL_GROUP_VARS_FILE: str = os.path.join(ANSIBLE_GROUP_VARS_DIR, "all.yml")
ANSIBLE_JAR_GROUP_VARS_FILE: str = os.path.join(ANSIBLE_GROUP_VARS_DIR, "jar.yml")
ANSIBLE_LOG_GROUP_VARS_FILE: str = os.path.join(ANSIBLE_GROUP_VARS_DIR, "log.yml")

DEFAULT_USER: str = _fc_ssh()
DEFAULT_SUBNET: str = os.getenv(
    "DEFAULT_SUBNET",
    _fc_get("network", "default_subnet", "10.108.232."),
)
DEFAULT_TEXT_ENCODINGS: Sequence[str] = _fc_enc()

_raw_inventory_cache: Optional[Dict[str, Any]] = None
_config_cache: Optional[Dict[str, Any]] = None
_aliases_cache: Optional[Dict[str, List[str]]] = None
# OCR 批次二十八：改用 RLock——refresh_runtime_config 需在持锁状态下
# 原子更新路径全局量并清缓存（clear_config_cache 会再次拿同一把锁），
# 不可重入的 Lock 会自死锁。
_inventory_lock = threading.RLock()


def _set_inventory_paths(base_path: str) -> None:
    """Update module-level inventory path constants."""
    global ANSIBLE_INVENTORY_BASE, ANSIBLE_INVENTORY_FILE
    global ANSIBLE_GROUP_VARS_DIR, ANSIBLE_HOST_VARS_DIR
    global ANSIBLE_ALL_GROUP_VARS_FILE, ANSIBLE_JAR_GROUP_VARS_FILE
    global ANSIBLE_LOG_GROUP_VARS_FILE

    ANSIBLE_INVENTORY_BASE = base_path
    ANSIBLE_INVENTORY_FILE = resolve_inventory_file(base_path)
    ANSIBLE_GROUP_VARS_DIR = os.path.join(base_path, "group_vars")
    ANSIBLE_HOST_VARS_DIR = os.path.join(base_path, "host_vars")
    ANSIBLE_ALL_GROUP_VARS_FILE = os.path.join(ANSIBLE_GROUP_VARS_DIR, "all.yml")
    ANSIBLE_JAR_GROUP_VARS_FILE = os.path.join(ANSIBLE_GROUP_VARS_DIR, "jar.yml")
    ANSIBLE_LOG_GROUP_VARS_FILE = os.path.join(ANSIBLE_GROUP_VARS_DIR, "log.yml")


def _sync_utils_module() -> None:
    """Keep re-exported inventory constants aligned in ``common.utils``."""
    utils_module = sys.modules.get("common.utils")
    if utils_module is None:
        return
    for name in (
        "ANSIBLE_INVENTORY_BASE",
        "ANSIBLE_INVENTORY_FILE",
        "ANSIBLE_GROUP_VARS_DIR",
        "ANSIBLE_HOST_VARS_DIR",
        "ANSIBLE_ALL_GROUP_VARS_FILE",
        "ANSIBLE_JAR_GROUP_VARS_FILE",
        "ANSIBLE_LOG_GROUP_VARS_FILE",
        "DEFAULT_USER",
        "DEFAULT_SUBNET",
        "DEFAULT_TEXT_ENCODINGS",
    ):
        setattr(utils_module, name, globals()[name])


def refresh_runtime_config() -> None:
    """Refresh inventory-related runtime configuration from the latest config."""
    global DEFAULT_USER, DEFAULT_SUBNET, DEFAULT_TEXT_ENCODINGS

    # OCR 批次二十八：路径全局量、默认值与缓存失效必须在同一临界区内完成。
    # 原实现路径全局量在锁外更新、clear_config_cache 在锁内重置，并发刷新
    # 可能发布新路径却带着旧缓存，或旧缓存无限存活。
    with _inventory_lock:
        _set_inventory_paths(_resolve_inventory_base())
        DEFAULT_USER = _fc_ssh()
        DEFAULT_SUBNET = os.getenv(
            "DEFAULT_SUBNET", _fc_get("network", "default_subnet", "10.108.232."))
        DEFAULT_TEXT_ENCODINGS = _fc_enc()
        clear_config_cache()
        _sync_utils_module()


def set_inventory_base(base_path: str) -> None:
    """Override the inventory base path for the current process."""
    os.environ["ANSIBLE_INVENTORY_BASE"] = base_path
    refresh_runtime_config()


def _resolve_user(user: Optional[str]) -> str:
    """Return the effective SSH user for inventory-driven checks."""
    return user or DEFAULT_USER

def _yaml_load(path: str) -> dict:
    """Read YAML safely and return an empty dict on error."""
    utils = _lazy_import_utils()
    if not os.path.exists(path):
        utils.safe_print("[!] YAML 文件不存在: {}".format(path))
        return {}
    try:
        import yaml

        with open(path, "r", encoding="utf-8") as handle:
            return yaml.safe_load(handle) or {}
    except Exception as exc:
        utils.safe_print("[!] YAML 解析失败 ({}): {}".format(path, exc))
        return {}

def load_ansible_aliases(file_path: Optional[str] = None) -> Dict[str, List[str]]:
    """Parse inventory groups into host alias lists."""
    from common.inventory_parser import load_inventory_file

    global _aliases_cache
    utils = _lazy_import_utils()
    target_file = file_path or ANSIBLE_INVENTORY_FILE
    # OCR 批次七：缓存读写与 clear_config_cache 的重置共用 _inventory_lock，
    # 否则并发刷新可能发布新路径却带着旧缓存，或旧缓存无限存活。
    # 返回拷贝，避免调用方原地修改污染缓存。
    if file_path is None:
        with _inventory_lock:
            if _aliases_cache is not None:
                return dict(_aliases_cache)
    hosts_by_group, _, _ = load_inventory_file(target_file, warn=utils.safe_print)
    aliases = {
        group: [item.get("name") or item.get("ansible_host") for item in hosts]
        for group, hosts in hosts_by_group.items()
    }
    if file_path is None:
        with _inventory_lock:
            _aliases_cache = aliases
    return aliases

def _parse_group_header(line: str) -> Optional[str]:
    """Parse an inventory section header like ``[jar_a]``."""
    if line.startswith("[") and line.endswith("]"):
        return line[1:-1].strip()
    return None


def _parse_host_entry(parts: List[str]) -> Tuple[str, str, bool]:
    """Parse one hosts.ini entry into name, IP and enabled flag."""
    name = parts[0]
    ip = name
    enabled = True
    for item in parts[1:]:
        if item.startswith("ansible_host="):
            ip = item.split("=", 1)[1]
        elif item.startswith("enabled="):
            enabled = item.split("=", 1)[1].lower() != "false"
    return name, ip, enabled

def _load_inventory() -> Tuple[Dict[str, List[Dict[str, str]]],
                               List[str], Dict[str, str], Dict[str, bool]]:
    """读取清单文件（hosts.yml），保留主机 enabled 标记。"""
    from common.inventory_parser import load_inventory_file, read_enabled_flags

    utils = _lazy_import_utils()
    if not os.path.exists(ANSIBLE_INVENTORY_FILE):
        utils.safe_print(
            "[!] 未找到 Ansible 清单: {}（清单目录需存在 hosts.yml；"
            "清单缺失会让监控/部署/远程操作解析出 0 台主机）".format(
                ANSIBLE_INVENTORY_FILE))
        return {}, [], {}, {}

    try:
        hosts_enabled = read_enabled_flags(ANSIBLE_INVENTORY_FILE)
    except Exception as exc:
        utils.safe_print(
            "[!] Ansible enabled flags read failed ({}): {}".format(
                ANSIBLE_INVENTORY_FILE, exc
            )
        )
        hosts_enabled = {}

    hosts_by_group, all_hosts, hosts_addr_map = load_inventory_file(
        ANSIBLE_INVENTORY_FILE,
        warn=utils.safe_print,
    )
    if not hosts_by_group:
        utils.safe_print(
            "[!] Ansible 清单解析出 0 个分组: {}（请检查文件格式）".format(
                ANSIBLE_INVENTORY_FILE))
    return hosts_by_group, all_hosts, hosts_addr_map, hosts_enabled

def get_raw_inventory() -> Dict[str, Any]:
    """Return cached raw inventory data in a thread-safe way."""
    global _raw_inventory_cache
    if _raw_inventory_cache is not None:
        return _raw_inventory_cache

    with _inventory_lock:
        if _raw_inventory_cache is not None:
            return _raw_inventory_cache

        hosts_by_group, all_hosts, hosts_addr_map, hosts_enabled = _load_inventory()
        host_var_files = (
            os.listdir(ANSIBLE_HOST_VARS_DIR)
            if os.path.isdir(ANSIBLE_HOST_VARS_DIR)
            else []
        )
        _raw_inventory_cache = {
            "hosts_by_group": hosts_by_group,
            "hosts": all_hosts,
            "hosts_addr_map": hosts_addr_map,
            "hosts_enabled": hosts_enabled,
            "group_vars": {
                "all": _yaml_load(ANSIBLE_ALL_GROUP_VARS_FILE),
                "jar": _yaml_load(ANSIBLE_JAR_GROUP_VARS_FILE),
                "log": _yaml_load(ANSIBLE_LOG_GROUP_VARS_FILE),
            },
            "host_vars": {
                file_name[:-4]: _yaml_load(os.path.join(ANSIBLE_HOST_VARS_DIR, file_name))
                for file_name in host_var_files
                if file_name.endswith(".yml")
            },
        }
        return _raw_inventory_cache


def expand_target_hosts(
    target: str,
    raw_inventory: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Expand a target alias or group into concrete IPs."""
    raw = raw_inventory or get_raw_inventory()
    hosts_addr_map = raw.get("hosts_addr_map", {}) or {}
    hosts_by_group = raw.get("hosts_by_group", {}) or {}

    if target in hosts_addr_map:
        return [hosts_addr_map[target]]
    if target in hosts_by_group:
        return inventory_helpers.expand_group_hosts(hosts_by_group[target])
    return [target]


def discover_role_group_names() -> List[str]:
    """Discover role group names from ``group_vars/role_*.yml``.

    Replaces the previously hard-coded whitelist. Adding a new role now means
    adding one ``group_vars/role_xxx.yml`` file -- no code change required.
    """
    try:
        file_names = os.listdir(ANSIBLE_GROUP_VARS_DIR)
    except OSError:
        return []
    return sorted(
        os.path.splitext(file_name)[0]
        for file_name in file_names
        if file_name.startswith("role_") and file_name.endswith(".yml")
    )


def _load_role_apps(role_group_names: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """Load app-port mappings from role group vars.

    ``service_port_map`` values are normally ``int``. When the same app name is
    declared more than once with different ports (e.g. two gateway instances
    listening on 7010 and 7011), the ports are merged into a ``list`` so that
    every instance is monitored instead of only the last one declared.
    """
    role_apps: Dict[str, Dict[str, Any]] = {}
    for role_group in role_group_names:
        group_vars = _yaml_load(
            os.path.join(ANSIBLE_GROUP_VARS_DIR, "{}.yml".format(role_group))
        )
        apps: Dict[str, Any] = {}
        for app in (group_vars.get("apps_base") or []):
            name = app.get("name")
            if not name:
                continue
            port = app.get("port")
            if name not in apps:
                apps[name] = port
                continue
            # 同名应用再次声明：合并端口，不丢弃
            existing = apps[name]
            if existing == port:
                continue
            merged = list(existing) if isinstance(existing, list) else [existing]
            # OCR 批次二十六：合并前过滤 None 端口——应用声明一次但未给 port
            # （或 port: ~）时，merged 会带上 None 混入 service_port_map，
            # 下游监控把它当成非法目标而不是忽略。
            merged = [item for item in merged if item is not None]
            if port is not None and port not in merged:
                merged.append(port)
            apps[name] = merged
        role_apps[role_group] = apps
    return role_apps


def _build_host_roles(role_group_names: Sequence[str]) -> Dict[str, List[str]]:
    """Build host-to-role mappings from inventory aliases."""
    aliases = load_ansible_aliases()
    host_roles: Dict[str, List[str]] = {}

    for role_group in role_group_names:
        for group_name, hosts in aliases.items():
            if group_name == role_group or group_name.startswith(role_group + "_"):
                for host in hosts:
                    host_roles.setdefault(host, []).append(role_group)
    return host_roles


def _build_service_port_map(
    inventory_name: str,
    host_roles: Dict[str, List[str]],
    role_apps: Dict[str, Dict[str, Any]],
    host_vars: Dict[str, Any],
) -> Dict[str, Any]:
    """Merge role apps and host-specific extra apps for one host."""
    service_port_map: Dict[str, Any] = {}
    for role_group in host_roles.get(inventory_name, []):
        service_port_map.update(role_apps.get(role_group, {}))
    for app in (host_vars.get(inventory_name) or {}).get("apps_extra") or []:
        if app.get("name"):
            service_port_map[app.get("name")] = app.get("port")
    return service_port_map


def _build_legacy_header(jar_group_vars: Dict[str, Any]) -> Dict[str, Any]:
    """构造 legacy 配置头部。"""
    return inventory_helpers.build_legacy_header(jar_group_vars, DEFAULT_USER)


def _build_legacy_from_raw(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Convert raw inventory into the legacy monitoring config shape."""
    jar_group_vars = raw.get("group_vars", {}).get("jar", {}) or {}
    host_vars = raw.get("host_vars", {}) or {}
    hosts = raw.get("hosts", []) or []
    hosts_addr_map = raw.get("hosts_addr_map", {}) or {}
    hosts_enabled = raw.get("hosts_enabled", {}) or {}
    hosts_by_group = raw.get("hosts_by_group", {}) or {}
    role_group_names = discover_role_group_names()
    role_apps = _load_role_apps(role_group_names)
    host_roles = _build_host_roles(role_group_names)
    app_host_names = inventory_helpers.collect_app_host_names(
        hosts_by_group, inventory_helpers.app_service_prefixes())

    legacy = _build_legacy_header(jar_group_vars)

    for inventory_name in hosts:
        if not inventory_helpers.is_app_host(inventory_name, hosts_enabled,
                                              app_host_names):
            continue
        ip = hosts_addr_map.get(inventory_name, inventory_name)
        legacy["jar_clusters"][ip] = {
            "service_port_map": _build_service_port_map(
                inventory_name,
                host_roles,
                role_apps,
                host_vars,
            )
        }
    return legacy


def get_monitoring_config() -> Dict[str, Any]:
    """Return cached legacy monitoring config derived from inventory.

    返回的是缓存的同一引用：调用方不得原地修改（OCR 批次二十八）。
    """
    global _config_cache
    # OCR 批次二十八：缓存的读取与发布同样纳入 _inventory_lock，
    # 并发首次构建时 double-check，避免重复构建或发布被刷新丢弃的旧值。
    with _inventory_lock:
        if _config_cache is not None:
            return _config_cache

        raw = get_raw_inventory()
        legacy = _build_legacy_from_raw(raw)
        legacy["group_vars_log"] = raw.get("group_vars", {}).get("log", {}) or {}
        _config_cache = legacy
        return _config_cache


def clear_config_cache() -> None:
    """Clear cached inventory and monitoring config."""
    global _aliases_cache, _config_cache, _raw_inventory_cache
    with _inventory_lock:
        _aliases_cache = None
        _config_cache = None
        _raw_inventory_cache = None


def is_valid_ip(ip: str) -> bool:
    """Return whether a string is a valid IPv4 address.

    评审 L4：原实现只用 ``int()`` 判断数值范围，``" 1"``、``"+5"``、``"010"``
    乃至全角数字都能通过，随后被当作 SSH 目标或网段后缀使用。
    这里要求每段是**规范十进制**（无符号、无前导零、无空白）。
    OCR 批次二十六：删除 docstring 中「优先用 ipaddress 标准库复核」的表述——
    实现是纯手工校验，从未调用 ipaddress，避免夸大保证。
    """
    try:
        parts = str(ip).split(".")
        if len(parts) != 4:
            return False
        for part in parts:
            # isascii + isdigit：排除全角数字（int() 会接受 "１"）
            if not (part.isascii() and part.isdigit()):
                return False
            if len(part) > 1 and part[0] == "0":
                return False
            if not 0 <= int(part) <= 255:
                return False
        return True
    except Exception:
        return False


def _find_host_in_groups(host: str,
                         hosts_by_group: Dict[str, List[Dict[str, str]]]) -> Optional[str]:
    """在所有主机组中按名字查找并返回其 ansible_host。"""
    return inventory_helpers.find_host_in_groups(host, hosts_by_group)


def _lookup_host_ip(host: str, hosts_addr_map: Dict[str, str],
                    hosts_by_group: Dict[str, List[Dict[str, str]]],
                    host_vars: Dict[str, Any]) -> Optional[str]:
    """Look up one inventory host and return its concrete IP when known."""
    direct_ip = hosts_addr_map.get(host)
    if direct_ip:
        return direct_ip
    host_config = host_vars.get(host, {}) or {}
    if isinstance(host_config, dict) and host_config.get("ansible_host"):
        return str(host_config["ansible_host"])
    return _find_host_in_groups(host, hosts_by_group)


def _resolve_host_ip(host: str, hosts_addr_map: Dict[str, str],
                     hosts_by_group: Dict[str, List[Dict[str, str]]],
                     host_vars: Dict[str, Any]) -> str:
    """Resolve a host alias to its IP, checking addr_map → hosts_by_group → host_vars.

    Also handles zero-padded pattern mismatches (e.g. jara09 → jara9) so that
    a range like ``jara[09:12]`` correctly resolves to host ``jara9`` when no
    ``jara09`` entry exists in inventory.
    """
    resolved = _lookup_host_ip(host, hosts_addr_map, hosts_by_group, host_vars)
    if resolved:
        return resolved
    match = re.match(r"^(.+?)0(\d)$", host)
    if match:
        candidate = match.group(1) + match.group(2)
        resolved = _lookup_host_ip(
            candidate, hosts_addr_map, hosts_by_group, host_vars
        )
        if resolved:
            return resolved
    return host


def _append_alias_hosts(
    output: List[str],
    hosts: List[str],
    hosts_addr_map: Dict[str, str],
    hosts_by_group: Dict[str, List[Dict[str, str]]],
    host_vars: Dict[str, Any],
) -> None:
    """Append alias hosts resolved to IPs when possible."""
    for host in hosts:
        output.append(_resolve_host_ip(host, hosts_addr_map, hosts_by_group, host_vars))


def _resolve_ip_part(
    part: str,
    ansible_aliases: Dict[str, List[str]],
    hosts_addr_map: Dict[str, str],
    hosts_by_group: Dict[str, List[Dict[str, str]]],
    host_vars: Dict[str, Any],
    base: str,
) -> List[str]:
    """Resolve one comma-delimited target token into IP values."""
    from common.inventory_parser import expand_host_pattern

    if part in ansible_aliases:
        values: List[str] = []
        _append_alias_hosts(values, ansible_aliases[part], hosts_addr_map,
                            hosts_by_group, host_vars)
        return values
    if part in hosts_addr_map:
        return [hosts_addr_map[part]]
    if re.match(r"^\d+-\d+$", part):
        start, end = map(int, part.split("-"))
        # 评审 L5：限制展开数量，避免 1-1000000 之类输入把内存打满
        if end - start + 1 > 10000:
            raise ValueError("主机范围展开数量过大: {}".format(part))
        return ["{}{}".format(base, number) for number in range(start, end + 1)]
    if re.match(r"^[^\[]+\[\d+:\d+\].*$", part):
        return [_resolve_host_ip(host, hosts_addr_map, hosts_by_group, host_vars)
                for host in expand_host_pattern(part)]
    # OCR 批次二十六：part.isdigit() 会接受非 ASCII 数字（全角 "１２３"、
    # 阿拉伯-印度数字等），被直接拼到 base 上生成畸形目标（如
    # 10.108.232.１２３），绕过 is_valid_ip 刻意设置的 ASCII/前导零防线。
    # 这里同样要求 ASCII 数字。
    if part.isascii() and part.isdigit():
        return ["{}{}".format(base, part)]
    if "." in part and is_valid_ip(part):
        return [part]
    # 单个主机别名（非组、非范围）：尝试解析
    resolved = _resolve_host_ip(part, hosts_addr_map, hosts_by_group, host_vars)
    if resolved != part:
        return [resolved]
    return []


def parse_ips(ip_input: str) -> List[str]:
    """Parse host input supporting groups, ranges, aliases and short IPs."""
    if not ip_input or not ip_input.strip():
        raise ValueError("IP 输入不能为空")
    inventory = get_raw_inventory()
    ansible_aliases = load_ansible_aliases()
    hosts_addr_map = inventory.get("hosts_addr_map", {})
    hosts_by_group = inventory.get("hosts_by_group", {})
    host_vars = inventory.get("host_vars", {})
    base = DEFAULT_SUBNET.rstrip(".") + "."
    output: List[str] = []
    for part in [item.strip() for item in ip_input.split(",") if item.strip()]:
        output.extend(_resolve_ip_part(part, ansible_aliases, hosts_addr_map,
                                       hosts_by_group, host_vars, base))
    seen = set()
    deduped: List[str] = []
    for item in output:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return deduped


# 兼容旧名：common/utils.py 等历史引用仍可用 _load_hosts_ini
_load_hosts_ini = _load_inventory

# 配置热更新钩子登记（见 common/runtime_refresh.py）：reload_config() 只遍历
# 登记表，不再由 framework_config 写死模块名——新增带快照的模块在自己的文件
# 里加这一行即可，底层文件无需再改。
from common.runtime_refresh import register_refresh_hook  # noqa: E402

register_refresh_hook("common.inventory_utils", refresh_runtime_config)
