#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Remote log search helpers."""

import shlex
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Tuple

from common.framework_config import get_ssh_user
from common.utils import run_remote_command, safe_print

# OCR 批次二十八：把「缓存的默认 SSH 用户」做成真实的模块级缓存——
# 原实现 refresh_runtime_config 写 DEFAULT_USER 但 _resolve_user 直读配置，
# 该全局变量只写不读，刷新是空操作。现在 _resolve_user 优先用缓存，
# 未刷新（None）时回退实时读取，行为兼容且 refresh 语义成立。
_user_cache: Optional[str] = None


def refresh_runtime_config() -> None:
    """Refresh cached SSH defaults after config reload."""
    global _user_cache
    _user_cache = get_ssh_user()


def _resolve_user(user: Optional[str]) -> str:
    """Return the effective SSH user for one search call."""
    return user or _user_cache or get_ssh_user()


def _build_search_cmd(
    keyword: str,
    log_path: str,
    file_pattern: str,
    recent_minutes: int,
    max_lines: int,
    max_files: int = 200,
) -> str:
    """Build a shell-safe remote log search command."""
    grep_cmd = "zgrep" if file_pattern.endswith(".gz") else "grep"
    safe_path = shlex.quote(log_path.rstrip("/") or "/")
    safe_pattern = shlex.quote(file_pattern)
    safe_keyword = shlex.quote(keyword)

    filters = ""
    if recent_minutes > 0:
        filters = " -mmin -{}".format(int(recent_minutes))

    find_cmd = (
        "find {path} -name {pattern}{filters} -type f -print0 2>/dev/null"
    ).format(
        path=safe_path,
        pattern=safe_pattern,
        filters=filters,
    )
    return (
        # OCR 批次二十五：去掉 `head -z`——该选项 coreutils 8.25 才引入，
        # CentOS 7（8.22）/BSD/macOS 直接 "invalid option" 退出，而管道
        # 退出码取自尾部 head，整个搜索在这些主机上必然失败。
        # -print0 + xargs -0 本身已按 NUL 分隔；文件数上限随 head -z 一并
        # 取消（可移植性优先，xargs 会自动分批避免命令行超长）。
        "{find} | xargs -0 -r {grep} -h -- {kw} 2>/dev/null | head -{max_lines}"
    ).format(
        find=find_cmd,
        grep=grep_cmd,
        kw=safe_keyword,
        max_lines=int(max_lines),
    )


def search_logs(
    host: str,
    keyword: str,
    log_path: str = "/",
    file_pattern: str = "*.log",
    *,
    user: Optional[str] = None,
    recent_minutes: int = 0,
    max_lines: int = 500,
    max_files: int = 200,
) -> Tuple[bool, str]:
    """Search logs on a remote host through SSH."""
    cmd = _build_search_cmd(
        keyword,
        log_path,
        file_pattern,
        recent_minutes,
        max_lines,
        max_files=max_files,
    )
    ok, output = run_remote_command(
        host,
        cmd,
        user=_resolve_user(user),
        timeout=120,
    )
    return ok, output


def _process_search_result(host: str, ok: bool, out: str) -> Tuple[bool, str]:
    """Print and return a single-host search result.

    OCR 批次七：ok=False（SSH 认证失败 / 超时 / 远端命令报错）必须如实报告，
    不能与「日志里没有命中」混为一谈——运维会因此把搜索链路故障当成
    "确实没有异常记录"。
    """
    if not ok:
        detail = (out or "").strip()
        safe_print("  [!] {} 搜索失败{}".format(
            host, ": {}".format(detail[:200]) if detail else ""))
        return ok, out
    if out.strip() and out.strip() != "(无匹配)":
        count = len(out.strip().splitlines())
        safe_print("  [OK] {} 匹配 {} 行".format(host, count))
    else:
        safe_print("  [--] {} 无匹配".format(host))
    return ok, out


def search_logs_parallel(
    hosts: List[str],
    keyword: str,
    log_path: str = "/",
    file_pattern: str = "*.log",
    *,
    user: Optional[str] = None,
    recent_minutes: int = 0,
    max_lines: int = 500,
    max_files: int = 200,
    max_workers: int = 4,
) -> Dict[str, Tuple[bool, str]]:
    """Search logs on multiple remote hosts in parallel."""
    results: Dict[str, Tuple[bool, str]] = {}
    resolved_user = _resolve_user(user)

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_map = {
            executor.submit(
                search_logs,
                host,
                keyword,
                log_path,
                file_pattern,
                user=resolved_user,
                recent_minutes=recent_minutes,
                max_lines=max_lines,
                max_files=max_files,
            ): host
            for host in hosts
        }
        for future in as_completed(future_map):
            host = future_map[future]
            try:
                ok, out = future.result()
                results[host] = _process_search_result(host, ok, out)
            except Exception as exc:
                results[host] = (False, str(exc))
                safe_print("  [!] {} 搜索异常: {}".format(host, exc))

    return results

# 配置热更新钩子登记（见 common/runtime_refresh.py）：reload_config() 只遍历
# 登记表，不再由 framework_config 写死模块名——新增带快照的模块在自己的文件
# 里加这一行即可，底层文件无需再改。
from common.runtime_refresh import register_refresh_hook  # noqa: E402

register_refresh_hook("common.log_search", refresh_runtime_config)
