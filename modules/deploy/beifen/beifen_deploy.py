#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""JAR 部署核心逻辑：路由分发、并行传输、SSH 预检。

[EXTENSION]: 新增部署策略（如滚动更新、金丝雀发布）时扩展 _deploy_by_jar
使用方式: 在 _deploy_by_jar 中新增部署模式分支
"""

from __future__ import annotations

import os
import shlex
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Tuple, cast

from common.importer import lazy_module
from common.utils import (
    ANSIBLE_GROUP_VARS_DIR,
    _yaml_load,
    discover_role_group_names,
    load_ansible_aliases,
    run_remote_command,
    safe_print,
)


def _get_default_deploy_base() -> str:
    """惰性读取默认部署基目录（兼容脚本模式，评审 P2-14）。"""
    from modules.deploy.config import DEFAULT_DEPLOY_BASE

    return cast(str, DEFAULT_DEPLOY_BASE)


def _get_parallel_max_workers() -> int:
    """惰性读取并行部署最大工作数（兼容脚本模式，评审 P2-14）。"""
    from modules.deploy.config import PARALLEL_MAX_WORKERS

    return cast(int, PARALLEL_MAX_WORKERS)


# ---------------------------------------------------------------------------
# 动态导入 beifen_checksum（兼容包模式和脚本模式，评审 P2-8 样板收敛）
# ---------------------------------------------------------------------------
_checksum_mod = lazy_module("beifen_checksum")


def _get_checksum() -> Any:
    """get checksum"""
    return _checksum_mod.load()


def deploy_jar_to_remote(
    host_ip: str, remote_dir: str, local_jar_path: str, jar_filename: str, remote_user: str
) -> tuple[bool, str]:
    """deploy jar to remote

    Args:
        host_ip (Any): host_ip 参数
        remote_dir (Any): remote_dir 参数
        local_jar_path (Any): local_jar_path 参数
        jar_filename (Any): jar_filename 参数
        remote_user (Any): remote_user 参数
    """
    return cast(
        Tuple[bool, str],
        _get_checksum().deploy_jar_to_remote(
            host_ip, remote_dir, local_jar_path, jar_filename, remote_user
        ),
    )


def process_backup_and_md5_check(
    host_ip: str,
    remote_dir: str,
    jar_filename: str,
    local_path: str,
    remote_user: str,
    timestamp: str,
) -> str:
    """process backup and md5 check

    Args:
        host_ip (Any): host_ip 参数
        remote_dir (Any): remote_dir 参数
        jar_filename (Any): jar_filename 参数
        local_path (Any): local_path 参数
        remote_user (Any): remote_user 参数
        timestamp (Any): timestamp 参数
    """
    return cast(
        str,
        _get_checksum().process_backup_and_md5_check(
            host_ip, remote_dir, jar_filename, local_path, remote_user, timestamp
        ),
    )


# ---------------------------------------------------------------------------
# JAR 路由分发
# ---------------------------------------------------------------------------


def _apps_to_jars(apps: Any) -> list[str]:
    """从配置项中提取 JAR 名称列表。"""
    if not isinstance(apps, list):
        return []
    return [app["jar"] for app in apps if isinstance(app, dict) and app.get("jar")]


def _dedupe(values: list[str]) -> list[str]:
    """去重并保持原有顺序。"""
    seen = set()
    deduped: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            deduped.append(value)
    return deduped


def _as_bool(value: Any) -> bool:
    """将配置值转为 bool。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


# OCR 批次二十八：raw_inventory 参数从未被读取（映射纯由 discover_role_group_names
# 与 group_vars 文件构建），删除误导性签名参数。
def _build_role_jars_map() -> dict[str, list[str]]:
    """构建角色组 → JAR 列表映射（角色组名由 group_vars 目录发现）。

    与 ``inventory_utils.discover_role_group_names`` 共用同一份发现逻辑，
    新增角色只需新增 ``group_vars/role_xxx.yml``，不必改本文件。
    """
    role_jars: dict[str, list[str]] = {}
    for role_group in discover_role_group_names():
        group_vars = _yaml_load(os.path.join(ANSIBLE_GROUP_VARS_DIR, "{}.yml".format(role_group)))
        jars = _apps_to_jars(group_vars.get("apps_base", []) or [])
        if jars:
            role_jars[role_group] = jars
    return role_jars


def _get_scope_hostnames(
    target_ips: list[str], raw_inventory: dict[str, Any]
) -> tuple[set[str], dict[str, str]]:
    """获取范围内的主机名和 IP→主机名映射。"""
    hosts_addr_map = raw_inventory.get("hosts_addr_map", {}) or {}
    ip_to_hostname = {v: k for k, v in hosts_addr_map.items()}
    scope_hostnames = set()
    for ip in target_ips:
        hostname = ip_to_hostname.get(ip)
        if hostname:
            scope_hostnames.add(hostname)
    return scope_hostnames, hosts_addr_map


def _get_emergency_jars(raw_inventory: dict[str, Any]) -> set[str]:
    """获取紧急模式 JAR 集合。"""
    jar_group_vars = raw_inventory.get("group_vars", {}).get("jar", {}) or {}
    emergency_enabled = _as_bool(jar_group_vars.get("emergency_enabled", False))
    if not emergency_enabled:
        return set()
    apps = jar_group_vars.get("emergency_apps", []) or []
    return set(_apps_to_jars(apps))


def _build_role_host_map(
    role_jars: dict[str, list[str]],
    aliases_lookup: dict[str, list[str]],
    hosts_addr_map: dict[str, str],
    scope_hostnames: set[str],
    target_set: set[str],
) -> dict[str, list[str]]:
    """构建角色组 → 范围内主机 IP 映射。"""
    role_hosts: dict[str, list[str]] = {}
    for role_group in role_jars:
        role_hosts[role_group] = [
            hosts_addr_map[h]
            for h in aliases_lookup.get(role_group, [])
            if h in scope_hostnames and hosts_addr_map.get(h) in target_set
        ]
    return role_hosts


def _build_host_extra_jars(host_vars: dict[str, Any]) -> dict[str, list[str]]:
    """Build the per-host extra JAR routing map."""
    host_extra_jars: dict[str, list[str]] = {}
    for hostname, variables in host_vars.items():
        extra_jars = _apps_to_jars(variables.get("apps_extra", []) or [])
        if extra_jars:
            host_extra_jars[hostname] = extra_jars
    return host_extra_jars


def _match_jar_hosts(
    jar_name: str,
    role_jars: dict[str, list[str]],
    role_hosts: dict[str, list[str]],
    host_extra_jars: dict[str, list[str]],
    hosts_addr_map: dict[str, str],
    target_set: set[str],
) -> list[str]:
    """Resolve hosts assigned to one JAR through roles and host overrides."""
    matched: list[str] = []
    for role_group, jars in role_jars.items():
        if jar_name in jars:
            matched.extend(role_hosts.get(role_group, []))
    for hostname, extra_jars in host_extra_jars.items():
        host_ip = hosts_addr_map.get(hostname)
        if jar_name in extra_jars and host_ip in target_set:
            matched.append(host_ip)
    return _dedupe(matched)


# OCR 批次二十八：提升为公开 API——入口模块 beifen.py 需调用本函数，
# 原下划线私有命名使拆分模块边界依赖非公开接口，重构时易被误改。
def build_jar_hosts_map(
    target_ips: list[str],
    local_jars: list[str],
    raw_inventory: dict[str, Any],
) -> dict[str, list[str]]:
    """构建 JAR 文件名 → 目标主机 IP 列表的路由映射（beifen.py 入口调用）。"""
    target_set = set(target_ips)
    host_vars = raw_inventory.get("host_vars", {}) or {}
    # OCR 批次二十八：删除此处对 hosts_addr_map 的首次赋值——下一行
    # _get_scope_hostnames 会用同一个键重新计算并覆盖，首次赋值是死代码。
    emergency_jars = _get_emergency_jars(raw_inventory)

    scope_hostnames, hosts_addr_map = _get_scope_hostnames(target_ips, raw_inventory)
    role_jars = _build_role_jars_map()
    aliases_lookup = load_ansible_aliases()
    role_hosts = _build_role_host_map(
        role_jars, aliases_lookup, hosts_addr_map, scope_hostnames, target_set
    )

    host_extra_jars = _build_host_extra_jars(host_vars)

    jar_hosts: dict[str, list[str]] = {}
    for jar_name in local_jars:
        if jar_name in emergency_jars:
            jar_hosts[jar_name] = list(target_ips)
            continue
        matched = _match_jar_hosts(
            jar_name,
            role_jars,
            role_hosts,
            host_extra_jars,
            hosts_addr_map,
            target_set,
        )
        if matched:
            jar_hosts[jar_name] = matched
        else:
            safe_print("[!] {} 未匹配到目标主机，跳过".format(jar_name))
    return jar_hosts


# ---------------------------------------------------------------------------
# SSH 预检与并行部署
# ---------------------------------------------------------------------------


def _check_single_ssh(host_ip: str, remote_user: str) -> tuple[str, bool]:
    """检查单台主机的 SSH 连通性。"""
    ok, _ = run_remote_command(host_ip, "echo 'OK'", user=remote_user, timeout=10)
    return host_ip, ok


def _check_ssh_batch(host_ips: list[str], remote_user: str) -> dict[str, bool]:
    """并行检查 SSH 连通性。"""
    reachable: dict[str, bool] = {}
    safe_print("\n--- 检查 SSH 连通性 ---")
    with ThreadPoolExecutor(max_workers=_get_parallel_max_workers()) as executor:
        # OCR 批次二十六：future 异常时原先只记日志，失败的 host 身份丢失，
        # reachable 表里没有这台主机。把 future 映射到 IP，异常路径同样
        # 记 reachable[host_ip] = False，保证该主机仍被统计。
        futures = {executor.submit(_check_single_ssh, ip, remote_user): ip for ip in host_ips}
        for future in as_completed(futures):
            host_ip = futures[future]
            try:
                _host_ip, ok = future.result()
                reachable[host_ip] = ok
                safe_print(
                    "  [{}] {} SSH 连接{}".format(
                        "OK" if ok else "!!", host_ip, "成功" if ok else "失败，跳过"
                    )
                )
            # 单主机 SSH 检查异常不能中断整轮，按不可达记录后继续。
            except Exception as exc:
                reachable[host_ip] = False
                safe_print("[!] {} SSH 检查异常: {}".format(host_ip, exc))
    return reachable


def _restore_from_backup(host_ip: str, backup_file: str, target_file: str, remote_user: str) -> str:
    """上传失败后从备份恢复目标文件（评审 P1-10 / 本轮 P2-7）。

    上一版用 ``[ -f B ] && cp -f B T && echo OK || echo NO_BACKUP``，把
    **备份存在但 cp 失败**（磁盘满、权限、只读挂载）也归到 NO_BACKUP，
    于是日志让运维去「找备份」，而真实情况是备份还在、目标已被写坏。

    Args:
        host_ip: 目标主机
        backup_file: 备份文件绝对路径
        target_file: 目标文件绝对路径
        remote_user: SSH 用户

    Returns:
        "OK"             恢复成功
        "NO_BACKUP"      备份文件确实不存在
        "RESTORE_FAILED" 备份存在但恢复失败（或 SSH 不可达），需人工介入
    """
    ssh_cmd = (
        "if [ ! -f {b} ]; then echo NO_BACKUP; "
        "elif cp -f {b} {t}; then echo OK; "
        "else echo RESTORE_FAILED; fi"
    ).format(b=shlex.quote(backup_file), t=shlex.quote(target_file))
    ok, output = run_remote_command(host_ip, ssh_cmd, user=remote_user, timeout=60)
    if not ok:
        # 连不上时无法判断，按最坏情况报，避免掩盖损坏
        return "RESTORE_FAILED"
    if "NO_BACKUP" in output:
        return "NO_BACKUP"
    if "OK" in output:
        return "OK"
    return "RESTORE_FAILED"


def _deploy_single_to_host(
    host_ip: str,
    remote_dir: str,
    jar_name: str,
    local_path: str,
    remote_user: str,
    timestamp: str,
) -> tuple[str, str, str | None]:
    """向单台主机部署一个 JAR。返回 (状态, JAR名, 错误信息)."""
    # OCR 批次二十六：记录是否已完成备份——上传中途抛异常（scp 包装器异常、
    # 部分写入后崩溃）时，原实现的宽 except 直接返回 FAIL，不会尝试
    # _restore_from_backup，远端 JAR 可能已被截断/损坏且无恢复提示。
    backup_state: str | None = None
    try:
        result = process_backup_and_md5_check(
            host_ip, remote_dir, jar_name, local_path, remote_user, timestamp
        )
        if result == "ERROR":
            return ("FAIL", jar_name, "处理失败")
        if result == "SKIP":
            return ("SKIP", jar_name, None)
        if result == "BACKUP_DONE":
            backup_state = result
        ok, err = deploy_jar_to_remote(host_ip, remote_dir, local_path, jar_name, remote_user)
        if ok:
            return ("OK", jar_name, None)
        # 评审 P1-10：上传失败自动回滚（仅在确实备份过的情况下）
        note = ""
        if backup_state == "BACKUP_DONE":
            note = _restore_after_failed_upload(
                host_ip, remote_dir, jar_name, timestamp, remote_user
            )
        return ("FAIL", jar_name, (err or "") + note)
    # 单个 JAR 部署失败必须保留回滚机会，异常转为该 JAR 的失败结果。
    except Exception as exc:
        # OCR 批次二十六：异常路径同样尝试回滚，避免留下损坏的远端 JAR
        # 且无任何恢复尝试提示。
        note = ""
        if backup_state == "BACKUP_DONE":
            note = _restore_after_failed_upload(
                host_ip, remote_dir, jar_name, timestamp, remote_user
            )
        return ("FAIL", jar_name, str(exc) + note)


def _restore_after_failed_upload(
    host_ip: str,
    remote_dir: str,
    jar_name: str,
    timestamp: str,
    remote_user: str,
) -> str:
    """上传失败/异常后尝试从备份恢复，返回附加到错误信息的提示。"""
    remote_file_path = remote_dir.rstrip("/") + "/" + jar_name
    backup_file = remote_file_path + "_" + timestamp
    restored = _restore_from_backup(host_ip, backup_file, remote_file_path, remote_user)
    if restored == "OK":
        return "；已回滚到备份版本"
    if restored == "NO_BACKUP":
        return "；备份文件不存在，目标文件可能已被写坏，需人工核对"
    return "；备份存在但回滚失败（磁盘满/权限/只读挂载），jar 可能处于损坏状态，需立即人工处理"


def _count_result(
    status: str, msg: str | None, jar_name: str, host_ip: str, success: int, skip: int, fail: int
) -> tuple[int, int, int]:
    """按部署结果统计 success/skip/fail 并输出（_deploy_single_jar_distribution 辅助）。"""
    if status == "OK":
        safe_print("  [OK] {} -> {} 上传成功".format(jar_name, host_ip))
        return success + 1, skip, fail
    if status == "SKIP":
        safe_print("  [--] {} -> {} MD5 一致，跳过".format(jar_name, host_ip))
        return success, skip + 1, fail
    safe_print("  [!!] {} -> {} {}".format(jar_name, host_ip, msg or "部署失败"))
    return success, skip, fail + 1


def _deploy_single_jar_distribution(
    jar_name: str,
    host_ips: list[str],
    update_dir: str,
    remote_target_dir: str,
    reachable: dict[str, bool],
    dry_run: bool,
    remote_user: str,
    timestamp: str,
) -> tuple[int, int, int]:
    """分发单个 JAR 到所有匹配主机。返回 (success, skip, fail)。"""
    local_path = os.path.join(update_dir, jar_name)
    if not os.path.exists(local_path):
        safe_print("[!] 本地文件不存在: {}".format(jar_name))
        # OCR 批次二十六：本地 JAR 缺失原先只计 1 次失败，但该 JAR 可能
        # 目标多台主机，汇总严重少报；与「全部主机不可达」分支返回
        # len(host_ips) 的口径保持一致，让总数反映每台未更新主机。
        return 0, 0, len(host_ips)

    safe_print("\n--- 部署: {} ---".format(jar_name))
    # 评审：不可达主机此前被静默剔除出统计——JAR 目标 A、B 而 B 宕机时，
    # 该 JAR 报 success=1/fail=0，看起来部署完成而 B 根本没更新（只有
    # 「全部不可达」才计数）。不可达目标一律计入 fail 并如实打印。
    unreachable_ips = [ip for ip in host_ips if not reachable.get(ip, False)]
    for ip in unreachable_ips:
        safe_print("  [!!] {} -> {} 主机不可达（SSH 预检失败），计入失败".format(jar_name, ip))
    fail = len(unreachable_ips)
    reachable_ips = [ip for ip in host_ips if reachable.get(ip, False)]
    if not reachable_ips:
        safe_print("  [!] 所有目标主机均不可达，跳过")
        return 0, 0, fail

    if dry_run:
        for host_ip in reachable_ips:
            safe_print("  [DRY-RUN] {} -> {} 准备上传".format(jar_name, host_ip))
        return len(reachable_ips), 0, fail

    # OCR 批次二十四：不可达主机已计入 fail，这里不能再清零——
    # 原写法 success = skip = fail = 0 会把 SSH 预检阶段统计的
    # 不可达失败抹掉，JAR 目标 A、B 而 B 宕机时报 success=1/fail=0。
    success = skip = 0
    # 并发度取配置（deploy.parallel_workers），与 _check_ssh_batch 同一口径。
    # 原来硬编码 4：运维把 parallel_workers 调到 8 之后，SSH 预检按 8 跑、
    # 真正的上传仍按 4 跑，配置项只在预检阶段生效 —— 属于"配置不生效"而非性能问题。
    with ThreadPoolExecutor(max_workers=_get_parallel_max_workers()) as executor:
        futures = {
            executor.submit(
                _deploy_single_to_host,
                ip,
                remote_target_dir,
                jar_name,
                local_path,
                remote_user,
                timestamp,
            ): ip
            for ip in reachable_ips
        }
        for future in as_completed(futures):
            host_ip = futures[future]
            try:
                status, _, msg = future.result()
            # 单主机部署异常不能中断整轮，转为该主机的失败结果。
            except Exception as exc:
                status, msg = "FAIL", str(exc)
            success, skip, fail = _count_result(status, msg, jar_name, host_ip, success, skip, fail)
    return success, skip, fail


def deploy_by_jar(
    jar_hosts_map: dict[str, list[str]],
    update_dir: str,
    raw_inventory: dict[str, Any],
    remote_user: str,
    timestamp: str,
    dry_run: bool = False,
) -> tuple[int, int, int]:
    """按 JAR 粒度并行分发到各自匹配的主机。"""
    success_count = skip_count = fail_count = 0

    jar_group_vars = raw_inventory.get("group_vars", {}).get("jar", {}) or {}
    # OCR 批次二十八：dict.get 的默认值是急切求值的——配置了 deploy_base 时
    # _get_default_deploy_base()（内含 modules.deploy.config 惰性导入）也会
    # 每次调用执行，违背其脚本模式/循环导入安全的惰性意图。改为按键存在性分支。
    remote_target_dir = (
        jar_group_vars["deploy_base"]
        if "deploy_base" in jar_group_vars
        else _get_default_deploy_base()
    )

    all_hosts = sorted({ip for ips in jar_hosts_map.values() for ip in ips})
    if dry_run:
        reachable = dict.fromkeys(all_hosts, True)
    else:
        reachable = _check_ssh_batch(all_hosts, remote_user)

    for jar_name, host_ips in jar_hosts_map.items():
        s, sk, f = _deploy_single_jar_distribution(
            jar_name,
            host_ips,
            update_dir,
            remote_target_dir,
            reachable,
            dry_run,
            remote_user,
            timestamp,
        )
        success_count += s
        skip_count += sk
        fail_count += f

    return success_count, skip_count, fail_count
