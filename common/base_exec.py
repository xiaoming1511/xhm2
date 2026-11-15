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
# 评审 S2：**不允许空格**——空格会让未加引号的路径被 shell 按词拆分，
# 例如 "/tmp/x /etc" 会被拼成 `rm -rf /tmp/x /etc`，等于多删一个目录。
_REMOTE_GLOB_ALLOWED = frozenset(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789"
    "_-.,/*?[]{}"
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

    评审 M4/S2：glob 模式改为**本地展开 + argv 列表**执行。
    原实现 `shlex.quote(path)` 后再走 shell，引号会把通配符一并引掉，
    导致 `rm '/tmp/*.log'` 永远匹配不到文件（功能静默失效）；
    去掉引号又会被 shell 分词。两者都不对，故改为 glob.glob 展开。
    """
    if glob:
        import glob as globmod
        matches = sorted(globmod.glob(path, recursive=recursive))
        if not matches:
            return False, "未匹配到文件: {}".format(path)
        cmd_list = ["rm"]
        if recursive:
            cmd_list.append("-r")
        if force:
            cmd_list.append("-f")
        # '--' 之后的内容一律按路径处理，避免匹配结果以 '-' 开头被当成选项
        cmd_list.append("--")
        cmd_list.extend(matches)
        ok, out, err = utils.run_command(cmd_list)
        return ok, (err or out)

    cmd_list = ["rm"]
    if recursive:
        cmd_list.append("-r")
    if force:
        cmd_list.append("-f")
    cmd_list.append("--")
    cmd_list.append(path)
    ok, out, err = utils.run_command(cmd_list)
    return ok, (err or out)


def _validate_remote_glob(path: str) -> Optional[str]:
    """校验远程 glob 路径，合法返回 None，否则返回错误描述。

    评审修复：glob 模式此前直接把 remote_path 拼入远程 shell 命令，
    未加任何校验（与已修复的 remote_fetch 命令逃逸同类风险面）。
    现限制为字母数字与常见路径/通配符字符，拒绝 shell 元字符、
    空格（防止 shell 分词把一条路径拆成多个删除目标）与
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
            return "远程路径包含不允许的字符: {!r}".format(ch)
    # 评审 S2：拒绝上跳目录，避免 glob 通配符配合 '..' 逃出预期目录
    for seg in path.split("/"):
        if seg == "..":
            return "远程路径不允许包含 '..' 上跳目录"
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
        # '--' 终止选项解析；路径已通过白名单校验（无空格/无元字符），
        # 保留未加引号是为了让远程 shell 展开通配符。
        rm_cmd = "rm %s%s-- %s" % (
            "-r " if recursive else "",
            "-f " if force else "",
            remote_path,
        )
    else:
        safe_path = utils.shell_quote(remote_path)
        rm_cmd = "rm %s%s-- %s" % (
            "-r " if recursive else "",
            "-f " if force else "",
            safe_path,
        )

    ok, out_or_err = utils.run_remote_command(host, rm_cmd, user)
    return ok, out_or_err
