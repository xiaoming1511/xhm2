#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
parallel_utils.py - 并行执行工具

提供批量并行执行、同步分发等功能。
"""

from __future__ import annotations

import os
import shlex
import subprocess
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from typing import Any, Callable

from common.exceptions import SSHConnectionError
from common.framework_config import get as get_config
from common.ssh_utils import (
    DEFAULT_USER,
    build_rsync_ssh_e_option,
    build_ssh_command,
    validate_ssh_target,
)
from common.text import decode_bytes
from common.utils import (
    _debug,
    ensure_dir,
    format_timestamp,
    get_dynamic_parallel_count,
    register_proc,
    run_command,
    safe_print,
    unregister_proc,
)


def _get_rsync_timeout(default: int = 600) -> int:
    """读取配置 rsync_timeout；非法值回落默认。"""
    try:
        return int(get_config("defaults", "rsync_timeout", default) or default)
    except (TypeError, ValueError):
        return default


def _make_sync_tmp_base() -> str:
    """构造同步临时目录（配置前缀 + 时间戳 + PID，避免并发冲突）。"""
    prefix = str(get_config("temp", "sync_prefix", "/app/sync_tmp_") or "/app/sync_tmp_")
    return os.path.join(
        prefix.rstrip("/"), "sync_{}_{}".format(format_timestamp("%H%M%S"), os.getpid())
    )


# 全局取消事件
_cancel_event = threading.Event()


def cancel_all() -> None:
    """取消所有并行执行的任务"""
    _cancel_event.set()


def reset_cancel() -> None:
    """重置取消状态"""
    _cancel_event.clear()


def _create_batches(items: list[Any], batch_size: int) -> list[list[Any]]:
    """将列表分批。

    OCR：batch_size<=0 时 range(0, n, 0) 抛晦涩 ValueError、负数静默
    零工作——入口先校验。
    """
    if batch_size <= 0:
        raise ValueError("batch_size 必须为正整数，当前为: {}".format(batch_size))
    return [items[i : i + batch_size] for i in range(0, len(items), batch_size)]


def _process_future(future: Future[Any], results: list[Any], errors: list[Exception]) -> None:
    """处理单个 future 的结果。

    OCR 批次七：只按 ``if result`` 过滤会把合法的假值结果（0 / False / ""
    / 空列表）静默丢掉，依赖结果条数的调用方会少算数据。None 表示
    「无产出」，其余一律保留。
    """
    try:
        result = future.result()
        if result is not None:
            results.append(result)
    # future 执行的是调用方回调，异常类型不可预知；单批失败不拖垮整轮。
    except Exception as exc:
        errors.append(exc)
        safe_print("[!] 并行批次执行异常: {}".format(exc))


def parallel_batch_execute(
    items: list[Any],
    worker_fn: Callable[[list[Any]], Any],
    batch_size: int = 6,
    max_workers: int = 4,
    progress_callback: Callable[[int, int], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[list[Any], list[Exception]]:
    """
    将列表按 batch_size 分批，使用线程池并行执行 worker_fn。

    Args:
        items: 待分批处理的元素列表
        worker_fn: 接收一个批次列表并返回结果的函数
        batch_size: 每批大小
        max_workers: 线程池最大并发数
        progress_callback: 进度回调，参数为 (已完成批次数, 总批次数)
        cancel_event: 可选的取消事件

    Returns:
        (results, errors) - 成功结果列表和异常列表
    """
    batches = _create_batches(items, batch_size)
    total = len(batches)
    results: list[Any] = []
    errors: list[Exception] = []
    done = 0
    event = cancel_event or _cancel_event

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_map = {executor.submit(worker_fn, batch): idx for idx, batch in enumerate(batches)}
        for future in as_completed(future_map):
            if event.is_set():
                for f in future_map:
                    f.cancel()
                break
            done += 1
            _process_future(future, results, errors)
            if progress_callback:
                progress_callback(done, total)

    return results, errors


def _rsync_cmd(src: str, dest: str) -> list[str]:
    """构造 rsync 命令（拉取与推送共用，统一沿用 ControlMaster 复用连接）。

    ``src``/``dest`` 里带主机的一侧由调用方自行拼好并 ``shlex.quote``——
    两端语义不同（远端路径 vs 本地临时目录），这里只固定公共选项。

    Args:
        src: rsync 源（本地路径或 ``host:path``）
        dest: rsync 目标（本地路径或 ``user@host:path``）

    Returns:
        可直接交给 ``run_command`` 的 argv
    """
    return ["rsync", "-avz", "-e", build_rsync_ssh_e_option(), src, dest]


def _require_remote_str(value: object) -> str:
    """校验 rsync 远端目标必须是 ``str``，否则抛 ``SSHConnectionError``。

    与 ``common/ssh_utils.py`` 的目标校验保持同一失败契约（调用方
    ``_pull_from_source`` / ``_sync_one`` 只捕获 ``SSHConnectionError`` 并转成
    失败结果）。措辞与 ``ssh_utils._require_target_str`` 一致，但按约定不跨模块
    import 私有名，故此处保留一份等价实现。

    Args:
        value: 待校验的原始值

    Returns:
        原值（类型已收窄为 ``str``）

    Raises:
        SSHConnectionError: ``value`` 不是 ``str``；消息带上非法值的 repr 与类型名
    """
    if not isinstance(value, str):
        raise SSHConnectionError(
            "rsync 远端目标必须为字符串，收到非法值: {!r}（类型 {}）".format(
                value, type(value).__name__
            )
        )
    return value


def _split_rsync_remote(remote: str) -> tuple[str, str]:
    """把 rsync 远端目标拆成 ``(user, host)``。

    ``_pull_from_source`` 的 ``remote_src_host`` 来自
    ``modules/deploy/deploy_sync.py`` 的命令行参数 ``args[0]``，随后固定拼成
    ``"<remote_src_host>:" + src_path``。因此实际可用形态是 ``[user@]host``；
    若带 rsync daemon 的 ``::module`` 后缀，host 部分取 ``::`` 之前
    （IPv6 字面量除外）。

    解析保持宽松，避免误伤合法目标：

    - ``user@`` 前缀按 rsync 语义只在首个 ``:`` 之前出现时才算 user
      （daemon 形态 ``user@host::module`` 也符合这一规则）；
    - ``::1`` / ``2001:db8::1`` 这类裸 IPv6 地址里的 ``::`` 不是模块分隔符，
      整段保留为 host（rsync 远端源码里的 ``::`` 前缀是空 host 的 daemon
      语法，交给下游 host 规则判断）；
    - 方括号 IPv6 ``[::1]`` 原样保留。

    Args:
        remote: 远端目标（``[user@]host`` 或 ``[user@]host::module``）

    Returns:
        (user, host)；无 ``user@`` 前缀时 user 为空串
    """
    user = ""
    host = _require_remote_str(remote)
    at = host.find("@")
    colon = host.find(":")
    if at != -1 and (colon == -1 or at < colon):
        user, _, host = host.partition("@")
    if host.startswith("["):
        # 方括号 IPv6：``::`` 属于地址本身，不能当模块分隔符
        end = host.find("]")
        if end != -1:
            host = host[: end + 1]
    elif "::" in host:
        prefix, _, _module = host.partition("::")
        # 只有「不含冒号的非空前缀」才是 daemon 的 host 部分；
        # 其余（空前缀 / 前缀本身含冒号）按裸 IPv6 地址处理。
        if prefix and ":" not in prefix:
            host = prefix
    return user, host


def _validate_rsync_remote_target(remote: str) -> None:
    """在拼 rsync argv 前校验远端 host/user（复用 SSH 目标规则）。

    rsync 会把以 ``-`` 开头的 argv 元素当自身选项解析（例如 ``-e`` 指定远端
    shell，等同远程命令执行），与 PR #95 的 ssh/scp 加固属于同一类问题。

    Raises:
        SSHConnectionError: host/user 非法（空、``-`` 开头、含 ``@``/空白/控制字符等）
    """
    user, host = _split_rsync_remote(remote)
    validate_ssh_target(host, user)


def _pull_from_source(remote_src_host: str, src_path: str, tmp_base: str) -> bool:
    """从中转源 rsync 拉取到临时目录。

    Args:
        remote_src_host: 中转源主机
        src_path: 源路径
        tmp_base: 本地临时目录

    Returns:
        是否拉取成功
    """
    try:
        _validate_rsync_remote_target(remote_src_host)
    except SSHConnectionError as exc:
        # 保持 (bool) 契约：非法目标视为拉取失败，且不启动子进程
        _debug("  [-] 源主机非法: {}".format(exc))
        return False
    pull_cmd = _rsync_cmd("{}:{}".format(remote_src_host, shlex.quote(src_path)), tmp_base)
    ok, _, err = run_command(pull_cmd, timeout=_get_rsync_timeout())
    if not ok:
        _debug("  [-] 拉取失败: {}".format(err))
        return False
    return True


def _report_sync_result(
    success_count: int, failed: list[tuple[str, str]], total: int, start_time: float
) -> int:
    """输出同步汇总并返回退出码。

    Args:
        success_count: 成功主机台数
        failed: 失败列表 [(ip, 原因)]
        total: 目标主机总数
        start_time: 开始时间戳

    Returns:
        0 全部成功；1 存在失败
    """
    duration = time.time() - start_time
    if failed:
        # OCR：failed 是 (文件, 主机) 粒度的任务列表——单台主机失败 N 个
        # 文件会在汇总里重复出现（"3/2 台同步失败"）。按 IP 去重后计数。
        failed_hosts = sorted({ip for ip, _ in failed})
        _debug(
            "\n [!] {}/{} 台同步失败: {}".format(len(failed_hosts), total, ", ".join(failed_hosts))
        )
        _debug(
            "\n [√] 分发结束，总耗时: {:.2f}秒（成功 {} 台，失败 {} 台）".format(
                duration, success_count, len(failed_hosts)
            )
        )
        return 1
    _debug("\n [√] 全部 {} 台同步成功，总耗时: {:.2f}秒".format(success_count, duration))
    return 0


def parallel_sync(remote_src_host: str, src_path: str, target_input: str, dest_path: str) -> int:
    """同步流程：从中转机拉取文件 -> 解析目标 -> 并行分发。

    Args:
        remote_src_host: 中转源主机
        src_path: 源路径
        target_input: 目标主机（IP/组名）
        dest_path: 目标路径

    Returns:
        0 表示全部成功；1 表示存在失败主机或源端问题
    """
    from common.inventory_utils import parse_ips

    start_time = time.time()
    tmp_base = _make_sync_tmp_base()
    ensure_dir(tmp_base)

    try:
        _debug(" [1/3] 正在从中转源 [{}] 拉取文件...".format(remote_src_host))
        if not _pull_from_source(remote_src_host, src_path, tmp_base):
            return 1

        ips = parse_ips(target_input)
        if not ips:
            _debug("  [-] 错误：未解析到目标主机: {}".format(target_input))
            return 1

        local_files = [os.path.join(tmp_base, f) for f in os.listdir(tmp_base)]
        if not local_files:
            _debug("  [-] 错误：源路径 [{}] 下未匹配到任何文件".format(src_path))
            return 1

        _debug(" [2/3] 准备分发 {} 个文件到 {} 台主机...".format(len(local_files), len(ips)))
        _debug(" [3/3] 开始并行同步工作流:")
        success_count, failed = dispatch_files(local_files, ips, dest_path)
        return _report_sync_result(success_count, failed, len(ips), start_time)
    finally:
        if os.path.exists(tmp_base):
            run_command(["rm", "-rf", tmp_base])


def _run_with_cleanup(cmd: list[str], timeout: int) -> tuple[bool, str, str]:
    """执行子进程并返回 (ok, stdout, stderr)，杜绝管道死锁与超时挂起。

    评审 P0-1：旧实现裸 ``Popen(stdout=PIPE)`` 后仅轮询 ``poll()``，成功路径不读管道，
    输出超过 64KB 缓冲即死锁；且进程未注册，Ctrl+C 无法清理。本函数：

    - ``communicate()`` 持续读管道（防缓冲填满）；
    - 强制 ``timeout``，超时 kill 后收尾；
    - 进程注册进 ``_active_procs``，SIGINT 可统一清理（finally 中解除）。

    Args:
        cmd: 参数列表形式的命令
        timeout: 超时秒数（<=0 视为不超时）

    Returns:
        (是否成功, stdout 文本, stderr 文本)
    """
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    register_proc(proc)
    try:
        if timeout and timeout > 0:
            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate()
                return False, decode_bytes(out).strip(), "执行超时（{}s）".format(timeout)
        else:
            out, err = proc.communicate()
        return proc.returncode == 0, decode_bytes(out).strip(), decode_bytes(err).strip()
    finally:
        unregister_proc(proc)


def _sync_one(
    ip: str, local_src: str, dest_path: str, bak_suffix: str, timeout: int
) -> tuple[str, str] | None:
    """对单台主机执行 备份 + rsync 同步。

    Args:
        ip: 目标主机 IP
        local_src: 本地源文件
        dest_path: 远程目标目录
        bak_suffix: 备份时间戳后缀
        timeout: 每步超时秒数

    Returns:
        成功返回 None；失败返回 (ip, 失败原因)
    """
    try:
        validate_ssh_target(ip, DEFAULT_USER)
    except SSHConnectionError as exc:
        # 保持 (ip, 原因) 契约：非法目标不执行备份/rsync，直接记为失败
        return ip, "目标主机非法: {}".format(exc)
    file_name = os.path.basename(local_src)
    remote_full_path = os.path.join(dest_path, file_name)
    remote_bak_path = "{}_{}".format(remote_full_path, bak_suffix)
    # 备份失败必须让远端以非 0 退出（评审 P1-4）：
    # 旧写法 `[ -e X ] && cp ... || echo 'no old file'` 中 cp 失败会落到 echo，
    # 退出码仍是 0，备份失败被当成「没有旧文件」，随后 rsync 直接覆盖线上文件。
    bak_cmd = build_ssh_command(
        ip,
        "if [ -e {path} ]; then"
        " cp -rp {path} {bak} || {{ echo '@@XHM_BAK_FAIL@@' >&2; exit 3; }};"
        " fi".format(
            path=shlex.quote(remote_full_path),
            bak=shlex.quote(remote_bak_path),
        ),
    )
    ok, _, err = _run_with_cleanup(bak_cmd, timeout)
    if not ok:
        return ip, "备份失败: {}".format(err or "未知错误")

    rsync_cmd = _rsync_cmd(local_src, "{}@{}:{}".format(DEFAULT_USER, ip, shlex.quote(dest_path)))
    ok, _, err = _run_with_cleanup(rsync_cmd, timeout)
    if not ok:
        return ip, "rsync 失败: {}".format(err or "未知错误")
    return None


def _collect_dispatch_results(
    futures: dict[Future[tuple[str, str] | None], tuple[str, str]],
    failed: list[tuple[str, str]],
) -> None:
    """消费已完成的分发任务，打印逐项进度并累积失败项。"""
    total = len(futures)
    for done, future in enumerate(as_completed(futures), 1):
        local_src, ip = futures[future]
        try:
            result = future.result()
        # 单个分发任务异常不能中断其余主机，转为该主机的失败结果。
        except Exception as exc:
            result = (ip, "执行异常: {}".format(exc))
        if result is None:
            _debug(
                "  [OK] {:<15} {} (进度: {}/{})".format(
                    ip, os.path.basename(local_src), done, total
                )
            )
        else:
            failed.append(result)
            _debug(
                "  [??] {:<15} {} 同步失败: {}".format(
                    ip, os.path.basename(local_src), result[1][:50]
                )
            )


def dispatch_files(
    local_files: list[str], ips: list[str], dest_path: str, timeout: int | None = None
) -> tuple[int, list[tuple[str, str]]]:
    """带进度与失败明细的并行分发（单线程池跨「文件×主机」，rsync 连接复用）。

    性能优化：原实现按「文件」逐个建线程池、文件之间串行；现改为**一个线程池**
    承载全部 (文件, 主机) 任务，文件间可并发；配合 ssh_utils.build_rsync_ssh_e_option
    的 ControlMaster，使同一主机的 SSH 连接被复用，显著减少多文件分发的握手开销。
    统计口径不变：返回 (无任何失败的主机台数, 失败列表)。

    Args:
        local_files: 本地待分发文件列表
        ips: 目标主机 IP 列表
        dest_path: 远程目标目录
        timeout: 每台主机每步超时秒数（默认取配置 defaults.rsync_timeout）

    Returns:
        (成功主机台数, 失败列表 [(ip, 原因), ...])
    """
    max_procs = get_dynamic_parallel_count()
    full_timestamp = format_timestamp("%Y%m%d_%H%M%S")
    step_timeout = timeout if timeout and timeout > 0 else _get_rsync_timeout()
    failed: list[tuple[str, str]] = []

    tasks = [(local_src, ip) for local_src in local_files for ip in ips]
    if not tasks:
        # OCR：local_files 为空（如 glob 空匹配）时 tasks 空——原实现把
        # 全部 IP 报成功、实际什么都没传。空输入返回 0 成功，与
        # parallel_sync 的空匹配显式失败口径对齐。
        _debug("  [-] 无待分发文件（local_files 为空），不执行任何传输")
        return 0, [("all", "源文件列表为空，未分发任何文件")]

    _debug(
        "\n>>> 并行同步 {} 个文件到 {} 台主机（共 {} 个任务，并发 {}）".format(
            len(local_files), len(ips), len(tasks), max_procs
        )
    )

    with ThreadPoolExecutor(max_workers=max_procs) as executor:
        futures = {
            executor.submit(_sync_one, ip, local_src, dest_path, full_timestamp, step_timeout): (
                local_src,
                ip,
            )
            for (local_src, ip) in tasks
        }
        _collect_dispatch_results(futures, failed)

    success = len(set(ips) - {ip for ip, _ in failed})
    return success, failed
