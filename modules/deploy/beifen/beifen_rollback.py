#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""JAR 回滚功能：备份列表、单文件恢复、批量回滚。

[EXTENSION]: 新增回滚策略（如版本对比、逐批回滚）时扩展 rollback_execute
使用方式: 在 rollback_execute 中新增回滚模式分支
（OCR 批次二十六：原两处写作 _rollback_execute，该函数在文件及整个仓库中
并不存在，实际入口是 rollback_execute）
"""

from __future__ import annotations

import os
import re
import shlex
from typing import Any, cast

from common.importer import lazy_module
from common.utils import run_remote_command, safe_print

# 评审 M2：脚本模式下 beifen_deploy 以裸名加载，包模式（python -m xhm）下
# 只有 modules.deploy.beifen.beifen_deploy，裸名 import 会 ModuleNotFoundError。
# 统一走 lazy_module（本包其它模块同款），两种模式都能解析。
_deploy_mod = lazy_module("beifen_deploy")


def _get_default_deploy_base() -> str:
    """惰性读取默认部署基目录（兼容脚本模式，评审 P2-14）。"""
    from modules.deploy.config import DEFAULT_DEPLOY_BASE

    return cast(str, DEFAULT_DEPLOY_BASE)


def _list_backups(
    host_ip: str,
    remote_dir: str,
    remote_user: str,
    timestamp_val: str | None = None,
) -> list[dict[str, str]]:
    """列出远端主机上的备份文件。

    评审 M1：原实现把 glob 模式也交给 ``shlex.quote``，单引号会抑制远程
    shell 的路径展开，``ls`` 实际查找的是名为 ``*.jar_2*`` 的文件，
    导致 ``_list_backups`` 恒为空、回滚功能整体失效。
    现只引用目录，模式在通过字符校验后保持未引用以便展开。
    """
    if timestamp_val and not re.match(r"^[0-9]{8,14}$", str(timestamp_val)):
        # OCR 批次二十六：非法时间戳原先直接 return []，与「该主机确实没有
        # 备份」不可区分——调用方只会打印「无可用备份」并以成功退出，用户
        # 把 --timestamp 打错时不会排查参数问题。这里给出显式告警再返回。
        safe_print(
            "[!] 非法的时间戳参数: {}（应为 8-14 位数字，如 20240101120000）".format(timestamp_val)
        )
        return []
    pattern = "*.jar_2*" if not timestamp_val else "*.jar_{}*".format(timestamp_val)
    cmd = "ls -1 {}/{} 2>/dev/null".format(
        shlex.quote(remote_dir.rstrip("/")),
        pattern,
    )
    success, output = run_remote_command(host_ip, cmd, user=remote_user, timeout=15)
    if not success or not output.strip():
        return []

    backups = []
    for line in output.strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        *name_parts, backup_ts = line.rsplit("_", 1)
        backups.append(
            {
                # ls 对 glob 展开后输出的是完整路径，这里只保留文件名：
                # _restore_single 会再用 remote_dir 拼一次，留着路径会变成
                # "<dir>/<dir>/x.jar" 而恢复失败。
                "jar": os.path.basename("_".join(name_parts)),
                "timestamp": backup_ts,
                # OCR 批次二十四：file 同样只保留文件名——_restore_single 会
                # 用 remote_dir 重新拼接，留着完整路径会得到 "<dir>/<dir>/x.jar_..."
                "file": os.path.basename(line),
            }
        )
    return backups


def _restore_single(
    host_ip: str, remote_dir: str, jar_name: str, backup_file: str, remote_user: str
) -> bool:
    """从备份恢复一个 JAR。"""
    original = "{}/{}".format(remote_dir.rstrip("/"), jar_name)
    backup_path = "{}/{}".format(remote_dir.rstrip("/"), backup_file)
    cmd = "cp -f {} {} && echo 'OK'".format(shlex.quote(backup_path), shlex.quote(original))
    success, output = run_remote_command(host_ip, cmd, user=remote_user, timeout=30)
    return success and "OK" in output


def _list_only(
    active_hosts: list[str],
    ip_to_name: dict[str, str],
    remote_target_dir: str,
    remote_user: str,
    timestamp_val: str | None = None,
) -> None:
    """列出所有活跃主机的可用备份。"""
    for host_ip in active_hosts:
        hostname = ip_to_name.get(host_ip, host_ip)
        safe_print("\n--- {} ({}) ---".format(hostname, host_ip))
        backups = _list_backups(host_ip, remote_target_dir, remote_user, timestamp_val)
        if not backups:
            safe_print("  (无可用备份)")
            continue
        for b in sorted(backups, key=lambda x: x["file"]):
            safe_print("  {:<55} {}".format(b["file"], b["timestamp"]))


def _restore_all(
    active_hosts: list[str],
    ip_to_name: dict[str, str],
    remote_target_dir: str,
    remote_user: str,
    timestamp_val: str | None = None,
) -> tuple[int, int]:
    """遍历活跃主机执行回滚恢复。返回 (restored, fail)。"""
    restored = fail = 0
    for host_ip in active_hosts:
        hostname = ip_to_name.get(host_ip, host_ip)
        backups = _list_backups(host_ip, remote_target_dir, remote_user, timestamp_val)
        if not backups:
            safe_print("  [--] {} ({}) 无可用备份".format(hostname, host_ip))
            continue
        jar_backups: dict[str, dict[str, str]] = {}
        for b in backups:
            jar = b["jar"]
            ts = b["timestamp"]
            if jar not in jar_backups or ts > jar_backups[jar]["timestamp"]:
                jar_backups[jar] = b
        safe_print("\n--- 回滚: {} ({}) ---".format(hostname, host_ip))
        for jar_name in sorted(jar_backups):
            backup = jar_backups[jar_name]
            safe_print(
                "  恢复 {} <- {} (备份: {})".format(jar_name, backup["file"], backup["timestamp"])
            )
            ok = _restore_single(host_ip, remote_target_dir, jar_name, backup["file"], remote_user)
            if ok:
                safe_print("  [OK] {} 回滚成功".format(jar_name))
                restored += 1
            else:
                safe_print("  [!!] {} 回滚失败".format(jar_name))
                fail += 1
    return restored, fail


def rollback_execute(
    target_ips: list[str],
    raw_inventory: dict[str, Any],
    remote_user: str,
    list_only: bool = False,
    timestamp_val: str | None = None,
) -> tuple[int, int]:
    """回滚入口：列出备份或恢复最新备份。

    Returns:
        (restored, fail) 恢复成功 / 失败的 JAR 数。``list_only`` 时返回 (0, 0)。

    为什么要有返回值：原实现只打印「回滚完成: 成功 0 / 失败 N」就返回 None，
    调用方无从判断这批回滚到底成没成 —— 退出码恒为 0，自动化脚本会把
    「一个 JAR 都没恢复」当成成功。
    """
    hosts_addr_map = raw_inventory.get("hosts_addr_map", {}) or {}
    ip_to_name = {v: k for k, v in hosts_addr_map.items()}
    jar_group_vars = raw_inventory.get("group_vars", {}).get("jar", {}) or {}
    remote_target_dir = jar_group_vars.get("deploy_base", _get_default_deploy_base())

    safe_print(
        "回滚目标范围: {} (共 {} 台)".format(
            ", ".join(ip_to_name.get(ip, ip) for ip in target_ips),
            len(target_ips),
        )
    )

    # 评审 M2：不再裸名 import，走模块级 lazy_module（包/脚本两种模式通用）
    reachable = _deploy_mod._check_ssh_batch(target_ips, remote_user)
    active_hosts = [ip for ip in target_ips if reachable.get(ip)]
    if not active_hosts:
        safe_print("[!] 无可用主机（SSH 全部不可达），回滚未执行")
        return 0, 0

    if list_only:
        _list_only(active_hosts, ip_to_name, remote_target_dir, remote_user, timestamp_val)
        return 0, 0

    restored, fail = _restore_all(
        active_hosts, ip_to_name, remote_target_dir, remote_user, timestamp_val
    )
    safe_print("\n回滚完成: 成功 {} / 失败 {}".format(restored, fail))
    return restored, fail
