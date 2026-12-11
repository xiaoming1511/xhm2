#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""并发监控调度：分批分发监控任务并汇总结果。"""

from __future__ import annotations

import sys
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from typing import Any

import common.utils as utils

safe_print = utils.safe_print
safe_main = utils.safe_main


def _get_monitor_script() -> str:
    """惰性读取监控主脚本路径（兼容脚本模式，评审 P2-14）。"""
    from modules.monitor.dispatch_monitor.config import MONITOR_SCRIPT

    return str(MONITOR_SCRIPT)


def get_python_bin() -> str:
    """返回监控执行器（评审 P2-*：配置化，缺省 python3）。"""
    from modules.monitor.dispatch_monitor.config import PYTHON_BIN

    return str(PYTHON_BIN or "python3")


def get_components() -> list[tuple[str, str]]:
    """返回服务组件清单（评审 P2-*：配置化，新增服务类型无需改代码）。"""
    from modules.monitor.dispatch_monitor import config as dispatch_config

    raw = dispatch_config.COMPONENTS
    if isinstance(raw, list) and raw:
        comps = []
        for item in raw:
            if isinstance(item, dict) and item.get("flag") and item.get("prefix"):
                comps.append((str(item["flag"]), str(item["prefix"])))
        if comps:
            return comps
    return [("-jar", "jar"), ("-redis", "redis"), ("-nacos", "nacos"), ("-nginx", "nginx")]


def get_active_suffixes() -> list[str]:
    """
    【活跃环境探测】
    通过遍历 Ansible 清单中的 Nginx 组（如 nginx_a, nginx_b），
    远程检查其进程和端口是否在线，从而确定当前哪些后缀的环境是活跃的。
    :return: 活跃环境后缀列表，例如 ['a', 'c']
    """
    return list(utils.detect_active_env_suffixes(check_ports=True))


def run_monitor_task(
    module_flag: str, cluster_name: str, json_mode: bool = False
) -> tuple[bool, str]:
    """
    【单体任务执行】
    构造并执行 monitor.py 命令，例如：python3 monitor.py -jar jar_a -no
    评审 P2-*：返回 (是否成功, 输出)，不再吞掉失败状态（main 据此记 success/failed）。

    Args:
        module_flag: 模块标识（-jar, -redis 等）
        cluster_name: 集群完整名称（jar_a, redis_a 等）
        json_mode: 是否为 JSON 输出模式

    Returns:
        (是否成功, 输出文本)
    """
    cmd = [get_python_bin(), _get_monitor_script(), module_flag, cluster_name, "-no"]
    start = utils.format_timestamp("%Y-%m-%d %H:%M:%S")

    # 执行命令，设置 5 分钟超时
    ok, out, err = utils.run_command(cmd, timeout=300)

    end = utils.format_timestamp("%Y-%m-%d %H:%M:%S")
    status = "成功" if ok else "失败"

    # 非 JSON 模式下打印任务执行摘要
    if not json_mode:
        safe_print("[{}] {} -> {} | 命令: {}".format(status, start, end, " ".join(cmd)))

        # 提取并打印输出文件路径
        output = out if ok else (err or out)
        if output:
            for line in output.splitlines():
                if "实时结果已写入" in line:
                    safe_print("  {}".format(line.strip()))

    return ok, str(out if ok else (err or out))


def build_tasks_by_suffixes(suffixes: list[str]) -> list[tuple[str, str]]:
    """根据后缀列表生成监控任务"""
    # OCR 批次二十七：组件清单对同一批后缀是不变量，原推导式每个 suffix 都
    # 重新执行一次 get_components()（重读配置模块并重建列表），提升到循环外。
    components = get_components()
    return [
        (flag, "{}_{}".format(prefix, suffix)) for suffix in suffixes for flag, prefix in components
    ]


# OCR 批次二十七：build_tasks_by_cluster 为死代码（仓库内无任何调用方，
# main 的 --cluster 路径走 build_tasks_by_suffixes，二者等价）。
# 为避免两套实现漂移，本函数待下线（deprecated）；确认无外部依赖后删除。
def build_tasks_by_cluster(cluster: str) -> list[tuple[str, str]]:
    """根据集群标识（如 'a'）生成监控任务（待下线：无调用方）"""
    return [(flag, "{}_{}".format(prefix, cluster)) for flag, prefix in get_components()]


def _collect_task_results(
    futures: dict[Future[tuple[bool, str]], tuple[str, str]], fmt: Any
) -> list[dict[str, Any]]:
    """收集并发任务结果并按真实成败记录（评审 P2-* 不虚报成功）。"""
    results: list[dict[str, Any]] = []
    for future in as_completed(futures):
        task = futures[future]
        try:
            # OCR 批次二十七：失败任务附带回传（截断的）CLI 输出，否则聚合
            # 结果只有集群名，实际报错信息丢失难以排障。
            ok, output = future.result()
            results.append(
                {
                    "task": task[1],
                    "status": "success" if ok else "failed",
                    "output": None if ok else str(output)[-2000:],
                }
            )
            if not ok:
                fmt.error("任务执行失败: {}".format(task[1]))
        # 单任务异常不能中断整轮，转为该任务的 error 结果。
        except Exception as e:
            fmt.error("任务执行异常: {}".format(e))
            results.append({"task": task[1], "status": "error"})
    return results


@safe_main
def main() -> None:
    """
    【主调度逻辑】
    1. 探测活跃环境后缀。
    2. 为每个活跃环境生成组件检查任务清单。
    3. 使用线程池 (ThreadPoolExecutor) 并发执行所有检查任务。
    """
    import argparse

    from common.output import create_formatter

    parser = argparse.ArgumentParser(description="并发监控调度")
    parser.add_argument(
        "--cluster",
        "-c",
        metavar="集群标识",
        help="指定集群标识（如 a 或 b），只监控该集群的所有服务",
    )
    parser.add_argument(
        "--json", action="store_true", dest="json_mode", help="以 JSON 格式输出结果"
    )
    args = parser.parse_args()
    fmt = create_formatter(json_mode=args.json_mode, command="dispatch")

    fmt.info("并发监控调度开始: {}".format(utils.format_timestamp("%Y-%m-%d %H:%M:%S")))

    if args.cluster:
        # 指定了集群标识，直接构建该集群的任务
        # OCR 批次二十七：纯空白（如 --cluster "  "）会生成 jar_/redis_ 这类
        # 不存在的任务名全部失败；非法字符同样只会得到无意义的失败任务。
        # 构建任务前先校验后缀非空且为合法标识。
        import re as _re

        cluster = args.cluster.lower().strip()
        if not cluster or not _re.match(r"^[a-z0-9_]+$", cluster):
            fmt.error("指定的集群标识无效: {!r}（应为非空字母/数字/下划线）".format(args.cluster))
            sys.exit(fmt.output_result())
        suffixes = [cluster]
        fmt.info("指定集群: {}".format(suffixes))
    else:
        # 自动探测活跃集群
        suffixes = get_active_suffixes()
        if not suffixes:
            fmt.error("未检测到活跃集群，退出。")
            # JSON 模式下结果由 formatter 缓冲，早退前必须落盘，否则一行都不输出
            sys.exit(fmt.output_result())
        fmt.info("检测到活跃集群后缀: {}".format(suffixes))

    tasks = build_tasks_by_suffixes(suffixes)

    max_workers = min(len(tasks), 6) if tasks else 4
    fmt.info("启动并发调度，最大线程数: {}".format(max_workers))

    results = []
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(run_monitor_task, task[0], task[1], args.json_mode): task
            for task in tasks
        }
        results = _collect_task_results(futures, fmt)

    fmt.success("并发调度检查完成", data={"results": results})
    # 子任务失败时 _collect_task_results 已 fmt.error，这里把 code 交出去
    sys.exit(fmt.output_result())


if __name__ == "__main__":
    main()


# ============================================================
# cli.py 唯一路由自注册（评审 #2）：import 时注册；
# 脚本模式（python3 xxx.py）运行时由 __main__ guard 跳过
# ============================================================
if __name__ != "__main__":
    from common.entrypoint import register_module_entry

    register_module_entry("dispatch")
