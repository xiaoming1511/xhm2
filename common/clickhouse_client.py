#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ClickHouse 流式执行模块。

负责构建 clickhouse-client 命令、启动子进程、流式写入输出文件。
复用 mysql_client 的底层子进程管理和流式输出函数，避免代码重复。

[EXTENSION]: 新增数据源客户端时，复用 mysql_client 的底层流式执行函数
当前已复用: _start_proc, _stream_output_to_file, _finalize_mysql_proc,
            _create_output_tmp_file, _cleanup_on_exception
新增客户端只需实现: build_xxx_cmd() 构建命令, run_xxx_streaming() 编排调用
"""

import os
import shutil
from typing import Any, Dict, List, Tuple

from common.framework_config import get as get_config
from common.framework_config import resolve_env_placeholder
from common.mysql_client import (
    _cleanup_on_exception,
    _finalize_mysql_proc,
    _remove_tmp_file,
    _start_proc,
    _stream_output_to_file,
    create_secure_tmp,
)
from common.utils import ensure_dir, safe_print

_ch_cmd_cache = None


def resolve_task_password(task: Dict[str, Any]) -> str:
    """解析 ClickHouse 口令：任务级 ``password`` 只接受 ``${ENV}`` 写法。

    评审 P3-13：任务配置是入库的 JSON，在里面写明文口令等于把口令提交进
    Git。因此任务级值必须是环境变量占位符（``"${XHM_CLICKHOUSE_PASSWORD}"``），
    否则默认忽略并回落配置；确需临时绕过设 ``XHM_ALLOW_TASK_PASSWORD=1``。

    Args:
        task: 任务配置字典（可选 password 字段）

    Returns:
        实际传给 ``CLICKHOUSE_PASSWORD`` 的口令，未配置时为空串
    """
    raw = task.get("password")
    if raw:
        text = str(raw).strip()
        if "${" in text:
            return resolve_env_placeholder(text, "task.password")
        if os.environ.get("XHM_ALLOW_TASK_PASSWORD") == "1":
            safe_print("[!] 警告: 正在使用任务配置里的明文口令"
                       "（XHM_ALLOW_TASK_PASSWORD=1 已开启）")
            return text
        safe_print("[!] 任务 #{} 的 password 是明文，已忽略（改为读配置/环境变量）。"
                   "请改写为 \"${{XHM_CLICKHOUSE_PASSWORD}}\"；"
                   "确需临时绕过: export XHM_ALLOW_TASK_PASSWORD=1".format(
                       task.get("_comment") or "-"))
    return str(get_config("clickhouse", "default_password", "") or "")


def get_ch_cmd() -> str:
    """获取缓存的 clickhouse-client 命令路径，首次调用时从配置路径中查找。"""
    global _ch_cmd_cache
    if _ch_cmd_cache is None:
        ch_paths = get_config("clickhouse", "client_paths",
                              ["/usr/bin/clickhouse-client", "clickhouse-client"])
        for path in ch_paths:
            if os.path.isabs(path) and os.path.exists(path):
                _ch_cmd_cache = path
                break
            if not os.path.isabs(path) and shutil.which(path):
                _ch_cmd_cache = shutil.which(path)
                break
        else:
            _ch_cmd_cache = "clickhouse-client"
        safe_print("[i] 使用 ClickHouse 客户端: {}".format(_ch_cmd_cache))
    return _ch_cmd_cache


def _resolve_conn_value(task: Dict[str, Any], key: str, section: str,
                        cfg_key: str, default: Any) -> Any:
    """解析连接参数：任务字段优先，回退配置默认（build_ch_cmd 辅助）。"""
    return task.get(key) or get_config(section, cfg_key, default)


def build_ch_cmd(task: Dict[str, Any]) -> List[str]:
    """构建 clickhouse-client 命令参数。

    连接参数优先级：任务字段 > framework.yaml 默认值。
    使用 --query 传 SQL（ClickHouse 原生 UTF-8，无编码问题）。
    """
    host = _resolve_conn_value(task, "host", "clickhouse",
                               "default_host", "localhost")
    # OCR 批次七：task 未写 host 而 framework.yaml 提供 default_host 是
    # 正常用法（port/user 同样静默解析默认值），此时警告每轮刷屏，
    # 会淹没真正的警告。仅当任务与配置都没有提供时才提示。
    if not task.get("host") and not get_config("clickhouse.default_host"):
        safe_print("[!] 警告: task 与 framework.yaml 均未配置 host，使用兜底 {}".format(host))
    port = _resolve_conn_value(task, "port", "clickhouse",
                               "default_port", 9000)
    user = _resolve_conn_value(task, "user", "clickhouse",
                               "default_user", "default")

    cmd = [
        get_ch_cmd(),
        "--host={}".format(host),
        "--port={}".format(port),
        "--user={}".format(user),
        "--format=TabSeparated",
    ]
    # 密码通过 CLICKHOUSE_PASSWORD 环境变量传递（避免 ps aux 泄露）
    # clickhouse-client 原生支持此环境变量
    database = _resolve_conn_value(task, "database", "clickhouse",
                                   "default_database", "")
    if database:
        # OCR：database 以裸 argv 传入，值以 "-" 开头（typo/恶意配置）会被
        # clickhouse-client 当作选项解析；MySQL 侧已有 _safe_positional 同类
        # 防护，这里改 = 形式使值永不被再解释
        cmd.append("--database={}".format(database))
    return cmd


def run_ch_streaming(task: Dict[str, Any], sql: str, output_path: str,
                     separator: str, timeout: int,
                     label: str) -> Tuple[bool, int, str]:
    """流式执行 clickhouse-client 并写入输出文件。

    评审 P1-6：SQL 经 **stdin 管道**传入（配合 ``--multiquery``），不再使用
    ``--query`` 命令行参数——避免大 SQL 超 ARG_MAX 报 E2BIG、避免 SQL 明文暴露
    于 ``ps aux``；与 mysql_client 的 stdin 设计保持一致。
    ClickHouse 输出为 TabSeparated 格式，复用 _stream_output_to_file 将制表符
    替换为自定义分隔符。

    Returns:
        (是否成功, 写入行数, 错误信息)
    """
    ensure_dir(os.path.dirname(output_path))

    proc = None
    rows = 0
    tmp_path = ""
    try:
        cmd = build_ch_cmd(task)
        # 多语句支持：stdin 模式必须 --multiquery，与 --query 单语句语义等价
        cmd.extend(["--multiquery"])
        # 密码通过 CLICKHOUSE_PASSWORD 环境变量传递，避免 ps aux 泄露
        password = resolve_task_password(task)
        extra_env = {"CLICKHOUSE_PASSWORD": password} if password else None
        stdin_data = sql.encode("utf-8")
        proc, timer, stderr_thread, stderr_buffer = _start_proc(
            cmd, timeout, stdin_data=stdin_data, extra_env=extra_env)
        try:
            # 评审 M6：随机命名临时文件（防可预测路径劫持）
            fd, tmp_path = create_secure_tmp(output_path)
            with os.fdopen(fd, "wb") as out_f:
                rows = _stream_output_to_file(proc, out_f, separator, label)
        finally:
            returncode, stderr_text = _finalize_mysql_proc(
                proc, timer, stderr_thread, stderr_buffer)

        if returncode != 0:
            # OCR 批次二十八：_remove_tmp_file 改为与其他复用函数一致的
            # 显式导入，不再穿透 mysql_client 的私有命名空间
            _remove_tmp_file(tmp_path)
            return False, rows, stderr_text or "clickhouse-client 退出码 {}".format(returncode)

        os.replace(tmp_path, output_path)
        return True, rows, ""
    except Exception as exc:
        _cleanup_on_exception(proc, tmp_path)
        return False, rows, str(exc)
