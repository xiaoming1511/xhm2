#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""``xhm remote`` 远程操作登记表（扩展点）。

背景
----
``xhm/remote_cmd.py`` 原先用四张并行的表描述「有哪些远程操作」：

* ``_REMOTE_OPS``：子命令 → ``ansible_ops`` 里登记的 playbook 名；
* ``_MIN_ARGS``：每个子命令的最少位置参数；
* ``_KV_EXTRAS_SUBS``：哪些子命令接受 ``k=v`` 额外变量；
* ``_build_extra_vars``：位置参数 → extra vars 的 if 链；
* 外加 ``main()`` 里 ``if sub == "clean"`` / ``if sub == "archive"`` 两道守卫。

加一种远程操作（例如 ``remote rsync``、``remote log``）要同时改这五处，
漏一处就是「用法里没有 / 参数校验放行 / guard 不生效」这类隐蔽问题。

现在改成一处登记：

.. code-block:: python

    from common.remote_ops import register_remote_op

    def _build_rsync_extra_vars(positional):
        return {"src_host": positional[0], "src_path": positional[1],
                "dest_host": positional[2], "dest_path": positional[3],
                "mode": "rsync"}

    register_remote_op(
        "rsync", "rsync", min_args=4, build_extra_vars=_build_rsync_extra_vars,
        usage_args="<src_host> <src_path> <dest_host> <dest_path>",
        description="rsync 同步目录",
    )

登记后 ``xhm remote rsync ...`` 立刻可用（用法、参数校验、k=v 解析、
审计都从本表派生），``xhm/remote_cmd.py`` 不用改。

playbook 名对应 ``common.ansible_ops.PLAYBOOK_FILES`` 里的键，playbook 文件
路径仍只在 ``ansible_ops`` 维护一份。
"""

from __future__ import annotations

import os
import sys
from typing import Callable, Dict, List, Optional, Sequence

__all__ = [
    "RemoteExtraVarsBuilder",
    "RemoteGuard",
    "RemoteOp",
    "apply_archive_guard",
    "apply_clean_guard",
    "available_remote_ops",
    "get_remote_op",
    "register_remote_op",
    "remote_ops_table",
    "remote_usage",
]

#: 位置参数 → extra vars
RemoteExtraVarsBuilder = Callable[[Sequence[str]], Dict[str, object]]
#: 执行前的安全校验：返回 None 继续，返回退出码则中止
RemoteGuard = Callable[[Dict[str, object], Sequence[str]], Optional[int]]


class RemoteOp(object):
    """一种远程操作的描述。"""

    __slots__ = ("allow_kv_extras", "build_extra_vars", "description", "guard",
                 "min_args", "name", "playbook", "usage_args")

    def __init__(self, name: str, playbook: str, min_args: int,
                 build_extra_vars: RemoteExtraVarsBuilder, *,
                 usage_args: str = "", allow_kv_extras: bool = False,
                 description: str = "", guard: Optional[RemoteGuard] = None) -> None:
        self.name = name
        self.playbook = playbook
        self.min_args = min_args
        self.build_extra_vars = build_extra_vars
        self.usage_args = usage_args
        self.allow_kv_extras = allow_kv_extras
        self.description = description
        self.guard = guard

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        return "RemoteOp(name={!r}, playbook={!r})".format(self.name, self.playbook)


_REMOTE_OPS: Dict[str, RemoteOp] = {}


def register_remote_op(name: str, playbook: str, min_args: int,
                       build_extra_vars: RemoteExtraVarsBuilder, *,
                       usage_args: str = "", allow_kv_extras: bool = False,
                       description: str = "", guard: Optional[RemoteGuard] = None,
                       replace: bool = False) -> RemoteOp:
    """登记一种远程操作。

    Args:
        name: ``xhm remote <name>`` 的子命令名（非空、不含空白）
        playbook: ``common.ansible_ops.PLAYBOOK_FILES`` 里的操作名
        min_args: 最少位置参数个数（不足时打印用法并退出 2）
        build_extra_vars: 位置参数 → extra vars 字典
        usage_args: 用法行里的参数占位（如 ``"<target> <clean_path> [k=v...]"``）
        allow_kv_extras: 是否把 ``k=v`` 解析成额外变量（默认否，
            避免 ``echo a=b`` 这类载荷被当成 extra vars）
        description: 人类可读说明（用于用法表）
        guard: 执行前的安全校验回调，返回 None 继续、返回退出码则中止
        replace: 允许覆盖同名登记

    Raises:
        TypeError: build_extra_vars/guard 不可调用
        ValueError: 名字为空/含空白、min_args 非法、playbook 为空或重名
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("远程操作名不能为空")
    key = name.strip()
    if any(ch.isspace() for ch in key):
        raise ValueError("远程操作名不能包含空白字符: {!r}".format(name))
    if not isinstance(playbook, str) or not playbook.strip():
        raise ValueError("远程操作 {} 的 playbook 名不能为空".format(key))
    if not isinstance(min_args, int) or min_args < 0:
        raise ValueError("远程操作 {} 的 min_args 必须是非负整数: {!r}".format(key, min_args))
    if not callable(build_extra_vars):
        raise TypeError("远程操作 {} 的 build_extra_vars 必须可调用".format(key))
    if guard is not None and not callable(guard):
        raise TypeError("远程操作 {} 的 guard 必须可调用".format(key))
    if key in _REMOTE_OPS and not replace:
        raise ValueError("远程操作 {} 已登记（如需覆盖请传 replace=True）".format(key))
    op = RemoteOp(key, playbook.strip(), min_args, build_extra_vars,
                  usage_args=str(usage_args or ""), allow_kv_extras=bool(allow_kv_extras),
                  description=str(description or ""), guard=guard)
    _REMOTE_OPS[key] = op
    return op


def get_remote_op(name: object) -> Optional[RemoteOp]:
    """按名字取远程操作；未登记返回 None（调用方决定报错方式）。"""
    key = name.strip() if isinstance(name, str) else ""
    return _REMOTE_OPS.get(key)


def available_remote_ops() -> List[str]:
    """已登记的远程操作名（排序）。"""
    return sorted(_REMOTE_OPS)


def remote_ops_table() -> Dict[str, str]:
    """子命令名 → playbook 操作名（兼容旧 ``_REMOTE_OPS`` 用法）。"""
    return {name: op.playbook for name, op in _REMOTE_OPS.items()}


def _format_usage_line(op: RemoteOp) -> str:
    args = op.usage_args or ""
    line = "  xhm remote {:<7} {}".format(op.name, args).rstrip()
    if op.description:
        line = "{:<58} {}".format(line, op.description)
    return line.rstrip()


def remote_usage() -> str:
    """生成 ``xhm remote`` 用法文本（从登记表派生，新增操作无需改文案）。"""
    lines = ["远程操作（经 ansible-playbook 执行）", ""]
    lines.extend(_format_usage_line(op) for op in _REMOTE_OPS.values())
    lines.extend([
        "",
        "  clean 支持 --yes / -y 跳过逐台确认；非交互环境（cron/CI）必须显式传 --yes。",
        "  target 用清单里的主机组（jar_a）、主机别名（jara1）或 IP；",
        "  IP 会自动反查清单别名，解析不出或多台主机时直接报错退出。",
        "  ansible 版本、清单路径、UTF-8 locale 由框架自动处理，无需手工指定。",
        "",
    ])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 内置操作
# ---------------------------------------------------------------------------

def _build_cmd(positional: Sequence[str]) -> Dict[str, object]:
    return {"target": positional[0], "cmd": " ".join(positional[1:])}


def _build_cfg(positional: Sequence[str]) -> Dict[str, object]:
    return {"target": positional[0], "config_path": positional[1]}


def _build_copy(positional: Sequence[str]) -> Dict[str, object]:
    return {
        "src_host": positional[0], "src_path": positional[1],
        "dest_host": positional[2], "dest_path": positional[3],
    }


def _build_fetch(positional: Sequence[str]) -> Dict[str, object]:
    return {
        "src_host": positional[0], "src_path": positional[1],
        "dest": "local", "dest_path": positional[2],
    }


def _build_clean(positional: Sequence[str]) -> Dict[str, object]:
    return {"target": positional[0], "clean_path": positional[1]}


def _build_archive(positional: Sequence[str]) -> Dict[str, object]:
    return {"target": positional[0], "src": positional[1], "dest": positional[2]}


#: 删除源/清理时必须拒绝的系统与顶层目录（与 playbook 侧黑名单保持一致）
DENY_EXACT_PATHS = frozenset({
    "/", "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot", "/dev",
    "/proc", "/sys", "/root", "/var", "/home", "/tmp", "/projects", "/app",
    "/data", "/opt",
})


def apply_archive_guard(extra_vars: Dict[str, object],
                        argv: Sequence[str]) -> Optional[int]:
    """archive 子命令的安全校验（评审 H4）。

    ``remote_archive.yml`` 支持 ``remove_source=true``：打包成功后**递归删除源**。
    旧实现只对 ``clean`` 子命令做校验，archive 链路可借 ``k=v`` 透传绕过全部
    拦截（含「禁止删除 log 路径」这条硬规则），且不需要任何确认。

    现在：一旦请求删除源，就按 clean 的口径校验 src 路径，并强制确认。

    Returns:
        None 表示继续执行，否则为应返回的退出码
    """
    from common.ansible_ops import validate_clean_args

    remove_source = str(extra_vars.get("remove_source", "")).strip().lower()
    # 与 Ansible 的 bool 过滤器同一口径（含 y/t 简写）：否则 `-e remove_source=t`
    # 在这里被当成「不用删」直接放行，而 playbook 侧仍按 true 递归删除源。
    if remove_source not in ("1", "true", "yes", "on", "y", "t"):
        return None

    src = str(extra_vars.get("src") or "")
    rejection = validate_clean_args(src or None, None, None)
    if rejection:
        sys.stderr.write("[!] remove_source=true 时源路径校验失败: {}\n".format(rejection))
        return 2

    # 评审 H4：系统/顶层目录一律拒绝（即使给了 --yes），避免 "打包 /etc 再删掉"。
    # 先按原样拒绝 '..'，再归一化比对黑名单：rstrip("/") 处理不了结尾的 "."
    # （/etc/. 与 /etc 字面不等），会被当作普通目录放行。
    if not src.startswith("/") or ".." in src.split("/"):
        sys.stderr.write("[!] 源路径必须是绝对路径且不含 '..': {}\n".format(src))
        return 2
    normalized = os.path.normpath(src).replace("\\", "/")
    if normalized in DENY_EXACT_PATHS:
        sys.stderr.write("[!] 拒绝删除系统/顶层目录: {}\n".format(src))
        return 2

    if "--yes" in argv or "-y" in argv:
        extra_vars["confirm"] = "true"
        return None
    if not sys.stdin.isatty():
        sys.stderr.write(
            "[!] 非交互环境下删除源必须显式 --yes（remove_source=true 会递归删除源）\n")
        return 2
    answer = input("remove_source=true 将在打包后递归删除 {}，输入 YES 确认: ".format(src))
    if answer.strip() != "YES":
        sys.stderr.write("[!] 用户取消\n")
        return 2
    extra_vars["confirm"] = "true"
    return None


def apply_clean_guard(extra_vars: Dict[str, object],
                      argv: Sequence[str]) -> Optional[int]:
    """clean 子命令的安全校验与确认策略（评审 P1-③ / P2-④）。

    - 参数含 shell 元字符或指向 log：直接拒绝（playbook 侧已是 argv 传参，
      这里再拦一道，避免 playbook 被改回 shell 写法时重新暴露）；
    - ``--yes``：跳过逐台 ``pause``；
    - 非交互（cron/CI）且未显式 ``--yes``：拒绝执行并返回退出码 2。
      旧实现对非交互环境自动按 ``--yes`` 处理，cron 里一条 ``clean all``
      就会无确认删除；破坏性操作必须由调用方显式表达意图。

    Returns:
        None 表示继续执行，否则为应返回的退出码
    """
    from common.ansible_ops import validate_clean_args

    rejection = validate_clean_args(
        str(extra_vars.get("clean_path") or "") or None,
        str(extra_vars.get("clean_dir") or "") or None,
        str(extra_vars.get("clean_pattern") or "") or None,
    )
    if rejection:
        sys.stderr.write("[!] {}\n".format(rejection))
        return 2

    skip_confirm = "--yes" in argv or "-y" in argv
    if not skip_confirm and not sys.stdin.isatty():
        # 非交互环境没有人工确认环节，自动按 --yes 处理等于让 cron/CI
        # 静默执行破坏性清理（`clean all` 可能误删）；必须显式传 --yes。
        sys.stderr.write(
            "[!] 非交互环境禁止自动确认清理（破坏性操作）；"
            "如确需执行，请在命令中显式添加 --yes\n")
        return 2
    extra_vars["confirm"] = "true" if skip_confirm else "false"
    return None


register_remote_op(
    "cmd", "command", min_args=2, build_extra_vars=_build_cmd,
    usage_args="<target> <shell 命令...>", description="执行任意命令")
register_remote_op(
    "cfg", "config", min_args=2, build_extra_vars=_build_cfg,
    usage_args="<target> <config_path> <k=v...>", allow_kv_extras=True,
    description="改配置行/块")
register_remote_op(
    "copy", "copy", min_args=4, build_extra_vars=_build_copy,
    usage_args="<src_host> <src_path> <dest_host> <dest_path>",
    description="控制机/主机间复制")
register_remote_op(
    "fetch", "fetch", min_args=3, build_extra_vars=_build_fetch,
    usage_args="<src_host> <src_path> <dest_path>", description="远端→控制机")
register_remote_op(
    "clean", "clean", min_args=2, build_extra_vars=_build_clean,
    usage_args="<target> <clean_path> [k=v...]", allow_kv_extras=True,
    description="清理路径", guard=apply_clean_guard)
register_remote_op(
    "archive", "archive", min_args=3, build_extra_vars=_build_archive,
    usage_args="<target> <src> <dest> [k=v...]", allow_kv_extras=True,
    description="打包归档", guard=apply_archive_guard)
