#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
check_nginx_active.py - Nginx 运行状态检测脚本（并行优化版）

功能：
1. 自动从 utils.py 加载 Ansible inventory 中的 nginx 相关分组。
2. 采用优先匹配具体子组并记录已检查 IP 的策略，彻底消除重复输出。
3. 并行远程检测 Nginx 进程存活及端口监听状态。

状态码（与 check_files / check_nacos 一致）：
    "1" 正常 —— 进程在跑且配置的端口全部监听
    "0" 离线 —— 进程不存在
    "2" 异常 —— 进程在跑但有端口未监听（对外不可用）
"""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable

import common.utils as utils
from common.status import NGINX_BIZ_FAIL, NGINX_OFFLINE, STATUS_OK

safe_print = utils.safe_print
safe_main = utils.safe_main

# 状态码统一取自 common.status（码值只在那里定义一次；此处用语义化别名，
# 因为 nginx 的 "2" 是**业务**异常——进程在但端口未监听，与全局
# STATUS_ENV_FAIL 的「环境失败」不是一回事）。
#   正常（进程在 + 端口全部监听） / 离线（进程不存在） / 异常（进程在但端口未监听）
# 控制台文案仍显示中文，二者通过 _STATUS_TEXT 映射。
STATUS_ACTIVE = STATUS_OK
STATUS_OFFLINE = NGINX_OFFLINE
STATUS_ABNORMAL = NGINX_BIZ_FAIL
_STATUS_TEXT = {
    STATUS_ACTIVE: "【正常】",
    STATUS_ABNORMAL: "【异常】",
    STATUS_OFFLINE: "【离线】",
}


def _collect_nginx_hosts() -> list[tuple[str, str, str, str, list[int], str]]:
    """收集所有 nginx 主机"""
    raw = utils.get_raw_inventory()
    hosts_by_group = raw.get("hosts_by_group", {})

    all_groups = [g for g in hosts_by_group if g.lower().startswith("nginx")]
    sorted_groups = sorted(all_groups, key=lambda x: (len(x), x), reverse=True)

    if not sorted_groups:
        return []

    checked_ips: set[str] = set()
    host_tasks: list[tuple[str, str, str, str, list[int], str]] = []

    for group in sorted_groups:
        for host_item in hosts_by_group[group]:
            # OCR 批次二十七：name 缺失时 host_name 为 None 会连环出错——
            # build_layered_service_config 查 host_vars[None]、None 进
            # checked_ips 让后续无名主机被当重复跳过、abnormal 汇总 join(None)
            # 抛 TypeError。与其他模块的空值保护保持一致，缺名按空串处理，
            # 连 IP 都没有的条目直接跳过。
            host_name = host_item.get("name") or ""
            ip = host_item.get("ansible_host") or host_name
            if not ip:
                continue
            if ip in checked_ips:
                continue
            checked_ips.add(ip)
            layered = utils.build_layered_service_config("nginx", group, host_name)
            host_tasks.append(
                (
                    group,
                    host_name,
                    ip,
                    layered["process_name"],
                    layered["ports"],
                    layered.get("process_match", "cmdline"),
                )
            )

    return host_tasks


def _check_host(
    task: tuple[str, str, str, str, list[int], str],
) -> tuple[str, str, str, str, list[str], bool, list[tuple[int, bool]]]:
    """检查单台主机（端口结果为 (端口, 是否监听) 的结构化列表）

    评审（性能）：原实现每台主机 1 次 ``pgrep`` + 每端口最多 2 次 SSH
    （ss 失败再退 netstat），一台机 2 个端口就是 5 次连接。
    改用 ``batch_probe_host``：同一主机只建一次 SSH，进程与端口一起取回。
    """
    group, host_name, ip, process_name, ports, process_match = task
    default_user = utils.DEFAULT_USER

    from common.inventory_monitoring import batch_probe_host

    # 匹配策略交给登记表（exact=pgrep -x 比 comm，cmdline=pgrep -f 比命令行），
    # 新增策略只需在 common.inventory_monitoring 登记，这里不用加分支
    probe = batch_probe_host(
        ip,
        matches={process_name: process_match},
        ports=list(ports or []),
        user=default_user,
    )
    if probe.get("ok"):
        pids = probe.get("processes", {}).get(process_name, [])
        proc_ok = bool(pids)
        listening = probe.get("listening", set())
        port_results = [(p, int(p) in listening) for p in (ports or [])]
        return (group, host_name, ip, process_name, pids, proc_ok, port_results)

    # OCR 批次二十七：SSH 失败 ≠ nginx 离线。批量探测失败进入逐项回退前，
    # 先用一条轻量命令确认主机可达；连不上时抛出异常交给 main 记为 error，
    # 避免「SSH 连不上」与「nginx 真没起」同码掩盖网络/凭据故障。
    from common.ssh_utils import run_remote_command

    ssh_ok, _ssh_out = run_remote_command(ip, "true", default_user, timeout=30)
    if not ssh_ok:
        raise RuntimeError("SSH 连接失败，主机不可达: {}".format(ip))
    proc_ok, pids = utils.check_remote_process(ip, process_name, default_user, match=process_match)
    fallback_port_results: list[tuple[int, bool]] = []
    for p in ports:
        fallback_port_results.append((p, utils.check_remote_port(ip, p, default_user)))
    return (group, host_name, ip, process_name, pids, proc_ok, fallback_port_results)


def _host_status(proc_ok: bool, port_results: list[tuple[int, bool]]) -> str:
    """判定主机状态（返回状态码）：进程存活且端口全部监听才算正常。

    “进程在跑但端口没监听”意味着 nginx 无法对外提供服务，归为 2（异常），
    不计入正常，避免把真实故障掩盖成正常。未配置端口检测时视为端口正常。
    """
    if not proc_ok:
        return STATUS_OFFLINE
    if any(not listening for _port, listening in port_results):
        return STATUS_ABNORMAL
    return STATUS_ACTIVE


def _build_host_info(
    group: str,
    host_name: str,
    ip: str,
    process_name: str,
    pids: list[str],
    proc_ok: bool,
    port_results: list[tuple[int, bool]],
) -> dict[str, Any]:
    """组装单台主机的结构化结果（文本与 JSON 共用同一份数据）。"""
    return {
        "group": group,
        "host": host_name,
        "ip": ip,
        "status": _host_status(proc_ok, port_results),
        "process_name": process_name,
        "pids": pids,
        # 端口写成结构化对象，避免下游为了判断监听状态去解析 "1082(未监听)" 这类文案
        "ports": [{"port": port, "listening": listening} for port, listening in port_results],
    }


def _print_host_result(info: dict[str, Any], emit: Callable[[str], None]) -> None:
    """按文本格式输出单台主机结果（JSON 模式下 emit 为空实现，不打印）。"""
    emit(
        " -> 主机: {:<15} IP: {:<15} 状态: {}".format(
            info["host"], info["ip"], _STATUS_TEXT.get(info["status"], info["status"])
        )
    )
    if info["status"] == STATUS_OFFLINE:
        emit("    提示: 进程未运行")
        return
    emit("    进程名: {}".format(info["process_name"]))
    emit("    PIDs:   {}".format(", ".join(info["pids"])))
    port_text = (
        ", ".join(
            "{}({})".format(item["port"], "监听" if item["listening"] else "未监听")
            for item in info["ports"]
        )
        or "未配置端口检测"
    )
    emit("    端口:   {}".format(port_text))


@safe_main
def main() -> None:
    """主检测逻辑"""
    import argparse

    from common.output import create_formatter

    parser = argparse.ArgumentParser(description="Nginx 运行状态检测")
    parser.add_argument(
        "--json", action="store_true", dest="json_mode", help="以 JSON 格式输出结果"
    )
    args = parser.parse_args()
    fmt = create_formatter(json_mode=args.json_mode, command="nginx")

    fmt.info("Nginx 运行状态检测开始时间: {}".format(utils.format_timestamp("%Y-%m-%d %H:%M:%S")))

    host_tasks = _collect_nginx_hosts()
    if not host_tasks:
        fmt.error("未在 inventory 中发现以 'nginx' 开头的组。")
        # JSON 模式下结果由 formatter 缓冲，早退前必须落盘，否则一行都不输出
        sys.exit(fmt.output_result())

    fmt.info("待检查主机: {} 台".format(len(host_tasks)))

    # JSON 模式下详情只进 data，不写控制台，避免“文字 + JSON”混出
    emit: Callable[[str], None] = (lambda _msg: None) if args.json_mode else safe_print
    active: list[dict[str, Any]] = []
    abnormal: list[dict[str, Any]] = []
    hosts: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = {executor.submit(_check_host, t): t for t in host_tasks}
        for future in as_completed(futures):
            try:
                info = _build_host_info(*future.result())
            # 单主机检查异常不能中断整轮，异常主机仍需写入结果。
            except Exception as e:
                fmt.error("{} 检查异常: {}".format(futures[future][2], e))
                # OCR 批次二十七：异常主机也要写进 hosts（带 error 字段），
                # 否则 JSON 的 hosts 数量小于待检查主机数，下游按 hosts 统计
                # 会静默漏报。
                hosts.append(
                    {
                        "group": futures[future][0],
                        "host": futures[future][1],
                        "ip": futures[future][2],
                        "status": "error",
                        "error": str(e),
                    }
                )
                continue
            _print_host_result(info, emit)
            hosts.append(info)
            if info["status"] == STATUS_ACTIVE:
                active.append(info)
            elif info["status"] == STATUS_ABNORMAL:
                abnormal.append(info)

    if abnormal:
        fmt.warning(
            "{} 台 nginx 进程在运行但端口未监听: {}".format(
                len(abnormal), ", ".join(item["host"] for item in abnormal)
            )
        )
    fmt.success(
        "Nginx 检测完成",
        data={
            "active_hosts": active,
            "abnormal_hosts": abnormal,
            "hosts": hosts,
        },
    )
    # 主机检查异常（fmt.error）时必须非零退出，否则「一台都没查到」与「全部正常」同码
    sys.exit(fmt.output_result())


if __name__ == "__main__":
    main()


# ============================================================
# cli.py 唯一路由自注册（评审 #2）：import 时注册；
# 脚本模式（python3 xxx.py）运行时由 __main__ guard 跳过
# ============================================================
if __name__ != "__main__":
    from common.entrypoint import register_module_entry

    register_module_entry("check-nginx")
