#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MD5 校验与远程备份检查。

[EXTENSION]: 新增校验算法时，添加新的 get_local_<algo>() 和 get_remote_<algo>() 函数
使用方式: 在 process_backup_and_md5_check 中新增判断分支
"""

import shlex
from typing import Optional, Tuple

from common.checksum import (
    MD5_ERROR,
    MD5_MISSING,
    compute_md5,
    compute_remote_md5,
    compute_remote_md5_status,
)
from common.utils import run_remote_command, safe_print


def get_local_md5(file_path: str) -> Optional[str]:
    """计算本地文件 MD5（评审 P2-8 委托 common.checksum 分块实现）。"""
    md5 = compute_md5(file_path)
    if md5 is None:
        safe_print("[!] 计算本地 MD5 失败: {}".format(file_path))
    return md5


def get_remote_md5(host_ip: str, remote_path: str, remote_user: str) -> Optional[str]:
    """通过 SSH 计算远端文件 MD5（评审 P2-8 委托 common.checksum）。

    注意：返回 None 只代表「没拿到 MD5」，**不能**据此判断文件不存在——
    是否需要备份请用 :func:`get_remote_md5_status` 的三态结果（评审 P1-②）。
    """
    return compute_remote_md5(host_ip, remote_path, remote_user)


def get_remote_md5_status(host_ip: str, remote_path: str,
                          remote_user: str) -> Tuple[str, Optional[str]]:
    """探测远端文件状态（OK / MISSING / ERROR）并返回 MD5。"""
    return compute_remote_md5_status(host_ip, remote_path, remote_user)


def process_backup_and_md5_check(
    host_ip: str,
    remote_dir: str,
    jar_filename: str,
    local_path: str,
    remote_user: str,
    timestamp: str,
) -> str:
    """检查 MD5 并决定是否需要备份或部署。

    评审 P1-②：原实现把「SSH 失败」与「文件不存在」都当作 NEW_FILE，
    网络抖动时会跳过备份直接覆盖线上 jar。现在只有确认 MISSING 才走
    NEW_FILE，探测失败一律 ERROR 中止该主机。

    Returns:
        "SKIP" | "NEW_FILE" | "BACKUP_DONE" | "ERROR"
    """
    remote_file_path = remote_dir.rstrip("/") + "/" + jar_filename
    backup_file = remote_file_path + "_" + timestamp
    local_md5 = get_local_md5(local_path)
    if not local_md5:
        return "ERROR"

    status, remote_md5 = get_remote_md5_status(host_ip, remote_file_path, remote_user)
    if status == MD5_ERROR:
        safe_print("    -> {}: 探测远端文件失败（SSH/命令异常），中止该主机部署".format(jar_filename))
        return "ERROR"
    if status == MD5_MISSING:
        safe_print("    -> {}: 远端文件不存在，按新文件部署".format(jar_filename))
        return "NEW_FILE"
    if local_md5 == remote_md5:
        safe_print("    -> {}: MD5 一致 ({}...)，跳过".format(jar_filename, local_md5[:8]))
        return "SKIP"

    safe_print("    -> {}: 远端文件存在，先执行备份...".format(jar_filename))
    safe_print("       本地 MD5: {} | 远端 MD5: {}".format(local_md5[:12], remote_md5[:12]))
    ssh_command = "cp -f {} {} && echo 'OK'".format(
        shlex.quote(remote_file_path), shlex.quote(backup_file),
    )
    success, output = run_remote_command(host_ip, ssh_command, user=remote_user, timeout=30)
    return "BACKUP_DONE" if success and "OK" in output else "ERROR"


def deploy_jar_to_remote(
    host_ip: str,
    remote_dir: str,
    local_jar_path: str,
    jar_filename: str,
    remote_user: str,
) -> Tuple[bool, str]:
    """通过 SCP 上传 JAR 到远端。"""
    from common.utils import run_scp_command
    remote_target = remote_dir.rstrip("/") + "/"
    success, _, error = run_scp_command(
        local_jar_path, remote_target, host=host_ip, user=remote_user, timeout=60,
    )
    return success, error
