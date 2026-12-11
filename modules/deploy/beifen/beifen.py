#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Incremental JAR deployment with MD5 checks, remote backup, and rollback.

[EXTENSION]: 新增部署/回滚策略时，在 beifen_deploy / beifen_rollback 中扩展
使用方式: CLI 入口保持 main() 不变，新增逻辑在对应子模块中实现

此入口文件按职责拆分到以下子模块:
  beifen_checksum.py  — MD5 校验与远程备份检查
  beifen_deploy.py    — 部署核心逻辑：路由分发、并行传输
  beifen_rollback.py  — 回滚功能：备份列表、批量恢复
"""

from __future__ import annotations

import datetime
import hashlib
import os
import sys
from typing import Any, Optional, cast

from common.exceptions import XhmError
from common.exit_codes import EXIT_CONFIG
from common.file_lock import acquire_lock, release_lock
from common.inventory_utils import parse_ips
from common.output import create_formatter
from common.utils import (
    format_timestamp,
    get_raw_inventory,
    safe_main,
    safe_print,
)


# 评审 P1-10：备份时间戳由分钟粒度升级为秒粒度（配合部署入口文件锁，
# 避免同分钟第二次部署覆盖第一次的可回滚备份）。
# OCR 批次二十六：部署时间戳改为在 _run_deploy_phase 内部生成——原先
# _TIMESTAMP 在 import 期定值，本模块被 CLI 路由 import 后进程内第二次
# 调用 main()（测试/复用场景）会复用同一时间戳，第二次部署覆盖第一次
# 的回滚备份；且 import 距实际部署可能很久，不代表真实部署开始时间。
def _default_update_dir() -> str:
    """默认更新目录（framework.yaml deploy.update_base，缺省 /app/update）。"""
    from modules.deploy.config import UPDATE_BASE

    return "{}/V{}".format(UPDATE_BASE, format_timestamp("%Y%m%d"))


# ---------------------------------------------------------------------------
# 动态导入（兼容包模式 + 脚本模式，评审 P2-8 样板收敛）
# ---------------------------------------------------------------------------
from common.importer import lazy_module  # noqa: E402  (sys.path 就绪后再导入)

_checksum_mod = lazy_module("beifen_checksum")
_deploy_mod = lazy_module("beifen_deploy")
_rollback_mod = lazy_module("beifen_rollback")


def _get_checksum() -> Any:
    """get checksum"""
    return _checksum_mod.load()


def _get_deploy() -> Any:
    """get deploy"""
    return _deploy_mod.load()


def _get_rollback() -> Any:
    """get rollback"""
    return _rollback_mod.load()


# ---------------------------------------------------------------------------
# 兼容性导出（供外部直接引用）
# ---------------------------------------------------------------------------
def get_local_md5(file_path: str) -> str | None:
    """计算本地文件 MD5。"""
    return cast(Optional[str], _get_checksum().get_local_md5(file_path))


def get_remote_md5(host_ip: str, remote_path: str, remote_user: str) -> str | None:
    """通过 SSH 计算远端文件 MD5。"""
    return cast(Optional[str], _get_checksum().get_remote_md5(host_ip, remote_path, remote_user))


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def _remote_user() -> str:
    """获取部署操作用户。"""
    from common.config import DEFAULT_REMOTE_USER

    return str(DEFAULT_REMOTE_USER)


def _filter_enabled_hosts(host_ips: list[str], raw_inventory: dict[str, Any]) -> list[str]:
    """过滤掉 inventory 中禁用的主机。"""
    hosts_addr_map = raw_inventory.get("hosts_addr_map", {}) or {}
    addr_map = {v: k for k, v in hosts_addr_map.items()}
    enabled = []
    for host_ip in host_ips:
        host_name = addr_map.get(host_ip)
        if host_name and raw_inventory.get("hosts_enabled", {}).get(host_name, True) is False:
            safe_print("[!] {} 在 inventory 中已禁用，跳过".format(host_ip))
        else:
            enabled.append(host_ip)
    return enabled


# ---------------------------------------------------------------------------
# CLI 参数解析
# ---------------------------------------------------------------------------
def _parse_cli_tokens(argv: list[str]) -> tuple[list[str], str | None]:
    """Extract positional arguments and an optional rollback timestamp."""
    timestamp_val: str | None = None
    args: list[str] = []
    skip_next = False
    for idx, arg in enumerate(argv):
        if skip_next:
            skip_next = False
        elif arg == "--timestamp":
            if idx + 1 >= len(argv):
                safe_print("[-] 错误: --timestamp 需要指定值")
                sys.exit(EXIT_CONFIG)
            timestamp_val = argv[idx + 1]
            skip_next = True
        elif arg not in ("--json", "--dry-run", "--rollback", "--list"):
            args.append(arg)
    return args, timestamp_val


def _parse_args() -> tuple[str | None, str, bool, bool, bool, bool, str | None]:
    """解析 CLI 参数。

    返回:
        (update_dir, target, json_mode, dry_run, rollback_mode, list_only, timestamp_str)
    """
    json_mode = "--json" in sys.argv
    dry_run = "--dry-run" in sys.argv
    rollback_mode = "--rollback" in sys.argv
    list_only = "--list" in sys.argv

    if rollback_mode and dry_run:
        safe_print("[-] 错误: --dry-run 不能与 --rollback 同时使用")
        sys.exit(EXIT_CONFIG)

    args, timestamp_val = _parse_cli_tokens(sys.argv[1:])

    if rollback_mode:
        if not args:
            safe_print(
                "用法: python -m xhm beifen --rollback [--list] [--timestamp TS] <IP|分组> [--json]"
            )
            sys.exit(EXIT_CONFIG)
        return (None, args[0], json_mode, False, True, list_only, timestamp_val)

    if len(args) < 1:
        safe_print("用法: python -m xhm beifen [更新目录] <IP|分组> [--json] [--dry-run]")
        sys.exit(EXIT_CONFIG)
    if len(args) == 1:
        return (_default_update_dir(), args[0], json_mode, dry_run, False, False, None)
    return (args[0], args[1], json_mode, dry_run, False, False, None)


def _beifen_lock_key(target_ips: list[str]) -> str:
    """部署与回滚共用的进程锁键：按目标主机集合派生。

    OCR 批次六：原先 deploy 锁 ``"{update_dir}:{target}"``、rollback 锁
    ``"rollback:{target}"`` 是两个互不相干的键，同一批主机可以同时跑
    部署和回滚，备份/恢复写入互相穿插——正是锁要防的竞态。
    """
    return (
        "beifen:hosts:"
        + hashlib.sha1(",".join(sorted(target_ips)).encode("utf-8")).hexdigest()[:12]  # nosec B324 # 进程锁键派生，非安全用途
    )


def _validate_update_dir(update_dir: str) -> list[str]:
    """验证更新目录并收集本地 JAR 文件。

    OCR 批次六：校验失败改为抛 XhmError，由 _main_deploy 统一走
    formatter.error + output_result 收尾；原先 safe_print + sys.exit
    会让 --json 调用方拿到纯文本且绕过统一的退出码路径。
    """
    if not os.path.exists(update_dir):
        raise XhmError("更新目录不存在: {}".format(update_dir))

    try:
        local_files = os.listdir(update_dir)
    except OSError as exc:
        raise XhmError("无法读取更新目录 {}: {}".format(update_dir, exc)) from exc

    local_jars = [f for f in local_files if f.endswith(".jar")]
    if not local_jars:
        raise XhmError("更新目录中未找到 JAR 文件")
    return local_jars


def _resolve_target_ips(ip_input: str, raw_inventory: dict[str, Any]) -> list[str]:
    """解析目标 IP 并过滤已禁用的主机。"""
    target_ips = parse_ips(ip_input)
    return _filter_enabled_hosts(target_ips, raw_inventory)


# ---------------------------------------------------------------------------
# 部署流程
# ---------------------------------------------------------------------------
def _log_distribution_plan(
    formatter: Any, jar_hosts_map: dict[str, list[str]], raw_inventory: dict[str, Any]
) -> None:
    """Write the resolved JAR-to-host distribution plan."""
    hosts_addr_map = raw_inventory.get("hosts_addr_map", {}) or {}
    ip_to_name = {value: key for key, value in hosts_addr_map.items()}
    formatter.info("分发计划:")
    for jar_name, host_ips in jar_hosts_map.items():
        hostnames = ", ".join(ip_to_name.get(ip, ip) for ip in host_ips)
        formatter.info("  {} -> {} [{}台]".format(jar_name, hostnames, len(host_ips)))


def _output_deploy_result(
    formatter: Any,
    counts: tuple[int, int, int],
    start_time: datetime.datetime,
    jar_hosts_map: dict[str, list[str]],
) -> None:
    """Write the final deployment counters and affected hosts.

    有失败项时退出码必须非 0：原实现 ``success()`` 之后直接 ``output_result()``
    并丢弃返回值，于是「10 个 JAR 里 3 个上传失败」和「全部成功」对 CI/批量
    脚本完全一样，回滚决策拿不到任何信号。
    """
    success_count, skip_count, fail_count = counts
    duration = (datetime.datetime.now() - start_time).total_seconds()
    all_hosts = sorted({ip for ips in jar_hosts_map.values() for ip in ips})
    formatter.success(
        "部署完成",
        data={
            "success": success_count,
            "skip": skip_count,
            "fail": fail_count,
            "duration": round(duration, 2),
            "hosts": all_hosts,
        },
    )
    if fail_count:
        message = "部署存在 {} 项失败，请核对".format(fail_count)
        formatter.add_error(message)
        if not getattr(formatter, "json_mode", False):
            # 非 JSON 模式下 add_error 不打印，补一行给人看
            sys.stdout.write("[-] {}\n".format(message))
    exit_code = formatter.output_result()
    if exit_code:
        sys.exit(exit_code)


def _run_deploy_phase(
    deploy_mod: Any,
    jar_hosts_map: dict[str, list[str]],
    update_dir: str,
    raw_inventory: dict[str, Any],
    remote_user: str,
    formatter: Any,
    start_time: datetime.datetime,
    target_ips: list[str],
) -> None:
    """锁定并执行部署，输出统计（评审 P1-10：入口文件锁 + 失败可回滚）。

    OCR 批次六：锁键改用部署/回滚共用的主机集合键，抢锁失败也走
    formatter 报错（由 _main_deploy 的 finally 统一转成退出码）。
    """
    formatter.info("开始部署...")
    lock_file = acquire_lock(_beifen_lock_key(target_ips), lock_prefix="beifen_")
    if lock_file is None:
        formatter.error(
            "无法获取进程锁，另一部署/回滚正在进行（目标主机: {}）".format(
                ", ".join(sorted(target_ips))
            )
        )
        return
    try:
        # OCR 批次二十六：时间戳在实际部署开始时生成（见模块头注释）
        deploy_timestamp = format_timestamp("%Y%m%d%H%M%S")
        counts = deploy_mod.deploy_by_jar(
            jar_hosts_map,
            update_dir,
            raw_inventory,
            remote_user,
            deploy_timestamp,
        )
    finally:
        release_lock(lock_file)
        formatter.info("部署锁已释放")
    _output_deploy_result(formatter, counts, start_time, jar_hosts_map)


def _main_deploy(update_dir: str, target: str, json_mode: bool, dry_run: bool) -> None:
    """部署流程。

    OCR 批次六：与 _main_rollback 同构——所有分支（配置缺失 / 目录校验失败 /
    目标解析失败 / 无启用主机 / 无匹配 JAR / dry-run / 抢锁失败）都必须经过
    ``output_result()``。原先这些分支直接 ``return``，``_exit_code`` 不会被读出，
    JSON 模式无输出、退出码恒为 0，自动化会把失败部署当成成功。
    """
    start_time = datetime.datetime.now()
    formatter = create_formatter(json_mode=json_mode, command="beifen")

    def _run() -> None:
        raw_inventory = get_raw_inventory()
        if not raw_inventory.get("group_vars", {}).get("jar"):
            formatter.error("未加载到 jar 组配置，请检查 inventory 和 group_vars")
            return

        local_jars = _validate_update_dir(update_dir)
        remote_user = _remote_user()

        formatter.info("JAR 增量部署 (MD5 校验) 开始: {}".format(start_time.strftime("%H:%M:%S")))
        formatter.info("更新目录: {}".format(update_dir))
        formatter.info("本地共 {} 个 JAR: {}".format(len(local_jars), ", ".join(local_jars)))

        try:
            target_ips = _resolve_target_ips(target, raw_inventory)
        except (ImportError, ValueError, TypeError, KeyError, OSError, XhmError) as exc:
            formatter.error("目标解析失败 {}: {}".format(target, exc))
            return

        if not target_ips:
            formatter.error("未找到可部署主机，或主机在 inventory 中均为 disabled")
            return

        formatter.info("目标范围: {} (共 {} 台主机)".format(target, len(target_ips)))

        deploy_mod = _get_deploy()
        # OCR 批次二十八：改用 beifen_deploy 的公开 API build_jar_hosts_map
        # （原调用私有 _build_jar_hosts_map，拆分模块边界依赖非公开接口）
        jar_hosts_map = deploy_mod.build_jar_hosts_map(target_ips, local_jars, raw_inventory)
        if not jar_hosts_map:
            formatter.error("所有 JAR 均未匹配到目标主机，退出")
            return

        _log_distribution_plan(formatter, jar_hosts_map, raw_inventory)

        if dry_run:
            formatter.success("Dry-run 模式，未实际执行部署")
            return

        _run_deploy_phase(
            deploy_mod,
            jar_hosts_map,
            update_dir,
            raw_inventory,
            remote_user,
            formatter,
            start_time,
            target_ips,
        )

    # OCR 批次二十六：sys.exit 不能放在 finally 里——finally 中的
    # SystemExit 会替换正在向上传播的异常，_run() 内失败路径已
    # formatter.error() 后再抛出的原始堆栈会被吞掉，safe_main 的
    # 「未知异常」上报永远不执行。output_result 保持在 finally，
    # sys.exit 移到 try/finally 之后。
    exit_code = 0
    try:
        _run()
    except XhmError as exc:
        formatter.error(str(exc))
    finally:
        exit_code = formatter.output_result()
    if exit_code:
        sys.exit(exit_code)


# ---------------------------------------------------------------------------
# 回滚流程
# ---------------------------------------------------------------------------
def _main_rollback(
    target: str, json_mode: bool, list_only: bool, timestamp_val: str | None
) -> None:
    """回滚流程。

    统一收尾：**任何**分支（配置缺失 / 目标解析失败 / 无主机 / 抢锁失败 /
    回滚失败）都要走 ``output_result()``，否则 ``_exit_code`` 永远不会被读出来，
    JSON 模式下连错误都不输出，退出码恒为 0 —— 自动化会把这些失败当成功。
    """
    formatter = create_formatter(json_mode=json_mode, command="beifen")

    def _run() -> None:
        raw_inventory = get_raw_inventory()
        if not raw_inventory.get("group_vars", {}).get("jar"):
            formatter.error("未加载到 jar 组配置，请检查 inventory 和 group_vars")
            return

        try:
            target_ips = _resolve_target_ips(target, raw_inventory)
        except (ImportError, ValueError, TypeError, KeyError, OSError, XhmError) as exc:
            formatter.error("目标解析失败 {}: {}".format(target, exc))
            return

        if not target_ips:
            formatter.error("未找到可回滚主机")
            return

        remote_user = _remote_user()
        # 评审 P1-10：回滚入口同样加锁（回复是可恢复性关键路径）。
        # OCR 批次六：锁键与部署统一（按目标主机集合派生），否则同一批主机
        # 可以同时跑部署和回滚。
        lock_file = acquire_lock(_beifen_lock_key(target_ips), lock_prefix="beifen_")
        if lock_file is None:
            formatter.error(
                "无法获取进程锁，另一部署/回滚正在进行（目标主机: {}）".format(
                    ", ".join(sorted(target_ips))
                )
            )
            return
        try:
            restored, fail = _get_rollback().rollback_execute(
                target_ips,
                raw_inventory,
                remote_user,
                list_only=list_only,
                timestamp_val=timestamp_val,
            )
        finally:
            release_lock(lock_file)
            formatter.info("回滚锁已释放")

        if list_only:
            return
        # 回滚结果必须体现在退出码上：部分失败、以及「一个都没恢复」都不算成功
        if fail:
            formatter.add_error("回滚未全部成功: {} 项失败，请人工核对".format(fail))
        elif restored == 0:
            formatter.add_error(
                "未恢复任何 JAR（目标主机不可达 / 无可用备份 / target 与实际主机不匹配）"
            )

    # OCR 批次二十六：同 _main_deploy——sys.exit 移出 finally，避免吞掉
    # 正在传播的原始异常。
    exit_code = 0
    try:
        _run()
    finally:
        exit_code = formatter.output_result()
    if exit_code:
        sys.exit(exit_code)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
@safe_main
def main() -> None:
    """CLI entry point. 支持部署、dry-run、回滚三种模式。"""
    update_dir, target, json_mode, dry_run, rollback_mode, list_only, timestamp_val = _parse_args()

    if rollback_mode:
        _main_rollback(target, json_mode, list_only, timestamp_val)
    else:
        _main_deploy(cast(str, update_dir), target, json_mode, dry_run)


if __name__ == "__main__":
    main()


# ============================================================
# cli.py 唯一路由自注册（评审 #2）：import 时注册；
# 脚本模式（python3 xxx.py）运行时由 __main__ guard 跳过
# ============================================================
if __name__ != "__main__":
    from common.entrypoint import register_module_entry

    register_module_entry("deploy-beifen")
