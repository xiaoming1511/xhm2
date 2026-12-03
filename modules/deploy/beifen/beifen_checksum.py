#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MD5 校验与远程备份检查。

[EXTENSION]: 新增校验算法时，添加新的 get_local_<algo>() 和 get_remote_<algo>() 函数
使用方式: 在 process_backup_and_md5_check 中新增判断分支
"""

import os
import shlex
import threading
from typing import Dict, Optional, Tuple

from common.checksum import (
    MD5_ERROR,
    MD5_MISSING,
    compute_md5,
    compute_remote_md5,
    compute_remote_md5_status,
)

# OCR 批次二十六：run_scp_command 提升到模块级导入——common.utils 门面已
# 再导出该函数（与上方 run_remote_command 同源），不存在循环导入原因，
# 函数内延迟导入只会掩盖依赖。
from common.utils import run_remote_command, run_scp_command, safe_print

# OCR 批次二十六：本地 MD5 缓存。process_backup_and_md5_check 会对每个
# (jar, host) 各调用一次，多主机分发时同一本地 JAR 被整文件反复重哈希，
# 磁盘 I/O 随主机数翻倍，而结果只取决于 (路径, mtime, 大小)。
_local_md5_cache: Dict[Tuple[str, int, int], Optional[str]] = {}
_local_md5_lock = threading.Lock()


def get_local_md5(file_path: str) -> Optional[str]:
    """计算本地文件 MD5（评审 P2-8 委托 common.checksum 分块实现）。

    OCR 批次二十六：按 (绝对路径, mtime_ns, size) 缓存结果，同一 JAR
    分发到多主机时只哈希一次；文件被改写后 mtime/size 变化自动失效。
    """
    cache_key: Optional[Tuple[str, int, int]] = None
    try:
        stat = os.stat(file_path)
        cache_key = (os.path.abspath(file_path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        cache_key = None
    if cache_key is not None:
        with _local_md5_lock:
            if cache_key in _local_md5_cache:
                return _local_md5_cache[cache_key]

    md5 = compute_md5(file_path)
    if md5 is None:
        safe_print("[!] 计算本地 MD5 失败: {}".format(file_path))
    if cache_key is not None:
        with _local_md5_lock:
            _local_md5_cache[cache_key] = md5
    return md5


def get_remote_md5(host_ip: str, remote_path: str, remote_user: str) -> Optional[str]:
    """通过 SSH 计算远端文件 MD5（评审 P2-8 委托 common.checksum）。

    注意：返回 None 只代表「没拿到 MD5」，**不能**据此判断文件不存在——
    是否需要备份请用 :func:`get_remote_md5_status` 的三态结果（评审 P1-②）。
    """
    return compute_remote_md5(host_ip, remote_path, remote_user)


def get_remote_md5_status(
    host_ip: str, remote_path: str, remote_user: str
) -> Tuple[str, Optional[str]]:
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
        safe_print(
            "    -> {}: 探测远端文件失败（SSH/命令异常），中止该主机部署".format(jar_filename)
        )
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
        shlex.quote(remote_file_path),
        shlex.quote(backup_file),
    )
    success, output = run_remote_command(host_ip, ssh_command, user=remote_user, timeout=60)
    # OCR 批次二十六：备份 cp 超时从 30s 对齐到 60s——SCP 上传与回滚恢复
    # 都是 60s，大 JAR 在慢速/NFS 目录上复制超过 30s 会把健康备份误判成
    # ERROR 而中止该主机部署，还可能留下写了一半的备份文件。
    return "BACKUP_DONE" if success and "OK" in output else "ERROR"


def deploy_jar_to_remote(
    host_ip: str,
    remote_dir: str,
    local_jar_path: str,
    jar_filename: str,
    remote_user: str,
) -> Tuple[bool, str]:
    """通过 SCP 上传 JAR 到远端。"""
    # OCR 批次二十六：原实现 SCP 目标只有目录，上传文件名隐式取自
    # local_jar_path 的 basename；一旦本地文件名与 jar_filename 不一致
    # （如临时/构建名文件），SCP 会写出与 MD5 校验、备份所用的
    # remote_dir/jar_filename 不同的文件，后续 md5 校验永远对不上。
    # 显式带上 jar_filename，保证三处指向同一文件。
    remote_target = remote_dir.rstrip("/") + "/" + jar_filename
    success, _, error = run_scp_command(
        local_jar_path,
        remote_target,
        host=host_ip,
        user=remote_user,
        timeout=60,
    )
    return success, error
