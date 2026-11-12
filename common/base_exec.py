#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
base_exec.py
给 forbidden_cmds 下面的所有命令复用的通用工具。
"""

import os
from typing import Any, Dict, List, Optional, Tuple, cast

# 常见要展开的通配符字符
_GLOB_CHARS = ("*", "?", "[", "]", "{", "}", ",")

# 远程 glob 路径允许字符（字母数字 + 路径/通配符字符）。
# glob 模式需要远程 shell 展开，不能整体用引号包裹，因此必须拒绝
# 分号、管道、$、反引号、括号、引号等 shell 元字符，防止远程命令注入。
_REMOTE_GLOB_ALLOWED = frozenset(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789"
    "_-. /,*?[]{}"
)


def has_glob(path: str) -> bool:
    """
    判断路径里是否包含常见通配符
    """
    for ch in _GLOB_CHARS:
        if ch in path:
            return True
    return False


def make_local_abs(path: str, base_dir: str) -> str:
    """
    相对路径按 base_dir 拼成绝对路径
    """
    if os.path.isabs(path):
        return path
    return os.path.abspath(os.path.join(base_dir, path))


def expand_inventory_hosts(target: str, raw_inventory: Dict[str, Any]) -> List[str]:
    """
    把一个名字展开成一组 IP/主机（使用统一的 inventory_utils 模块）
    规则：
    - 如果在 hosts_addr_map 里，就是这台主机
    - 如果在 hosts_by_group 里，就是这个组里的所有主机
    - 否则就当成一个主机名原样返回
    """
    from common.inventory_utils import expand_target_hosts
    return cast(List[str], expand_target_hosts(target, raw_inventory))


def is_ip(utils: Any, s: str) -> bool:
    """
    用 utils 的 is_valid_ip 判断
    """
    try:
        return bool(utils.is_valid_ip(s))
    except Exception:
        return False


def run_local_rm(
    utils: Any,
    path: str,
    recursive: bool,
    force: bool,
    glob: bool,
) -> Tuple[bool, str]:
    """
    执行本地 rm
    返回 (success: bool, msg: str)
    """
    if glob:
        # glob 模式需要 shell 展开通配符，使用 shlex.quote 防止路径注入
        import shlex
        parts = ["rm"]
        if recursive:
            parts.append("-r")
        if force:
            parts.append("-f")
        parts.append(shlex.quote(path))
        ok, out, err = utils.run_command(" ".join(parts), shell=True)
        return ok, (err or out)

    cmd_list = ["rm"]
    if recursive:
        cmd_list.append("-r")
    if force:
        cmd_list.append("-f")
    cmd_list.append(path)
    ok, out, err = utils.run_command(cmd_list)
    return ok, (err or out)


def _validate_remote_glob(path: str) -> Optional[str]:
    """校验远程 glob 路径，合法返回 None，否则返回错误描述。

    评审修复：glob 模式此前直接把 remote_path 拼入远程 shell 命令，
    未加任何校验（与已修复的 remote_fetch 命令逃逸同类风险面）。
    现限制为字母数字与常见路径/通配符字符，拒绝 shell 元字符与
    以 '-' 开头的路径（避免被当作 rm 选项）。

    Args:
        path: 待校验的远程 glob 路径

    Returns:
        None 表示合法；否则返回错误描述
    """
    if not path:
        return "远程路径为空"
    if path.startswith("-"):
        return "远程路径不允许以 '-' 开头（避免被当作 rm 选项）"
    for ch in path:
        if ch not in _REMOTE_GLOB_ALLOWED:
            return "远程路径包含不允许的字符: {}".format(ch)
    return None


def run_remote_rm(
    utils: Any,
    host: str,
    user: str,
    remote_path: str,
    recursive: bool,
    force: bool,
    glob: bool,
) -> Tuple[bool, str]:
    """
    执行远程 rm
    返回 (success: bool, msg: str)
    """
    if glob:
        invalid = _validate_remote_glob(remote_path)
        if invalid:
            return False, "安全拦截: {}".format(invalid)
        rm_cmd = "rm %s%s%s" % (
            "-r " if recursive else "",
            "-f " if force else "",
            remote_path,
        )
    else:
        safe_path = utils.shell_quote(remote_path)
        rm_cmd = "rm %s%s%s" % (
            "-r " if recursive else "",
            "-f " if force else "",
            safe_path,
        )

    ok, out_or_err = utils.run_remote_command(host, rm_cmd, user)
    return ok, out_or_err
