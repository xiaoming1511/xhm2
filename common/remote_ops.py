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

import fnmatch
import ipaddress
import os
import posixpath
import re
import sys
from typing import Any, Callable, Dict, Optional, Sequence

from common.exceptions import XhmError

__all__ = [
    "DEFAULT_MAX_TARGETS",
    "REJECT_REASON_KEY",
    "SENSITIVE_PATH_RE",
    "RemoteExtraVarsBuilder",
    "RemoteGuard",
    "RemoteOp",
    "apply_archive_guard",
    "apply_broadcast_target_guard",
    "apply_clean_guard",
    "apply_transfer_guard",
    "available_remote_ops",
    "get_remote_op",
    "is_broadcast_target",
    "register_remote_op",
    "remote_ops_table",
    "remote_usage",
]

#: 位置参数 → extra vars
RemoteExtraVarsBuilder = Callable[[Sequence[str]], Dict[str, object]]
#: 执行前的安全校验：返回 None 继续，返回退出码则中止
RemoteGuard = Callable[[Dict[str, object], Sequence[str]], Optional[int]]

#: guard 拒绝原因在 extra_vars 里的暂存键：run() 读走后会删除，绝不进入 playbook。
#: 用带前缀的键名而不是 stderr 捕获，保证审计能记录「为什么拒绝」。
REJECT_REASON_KEY = "__xhm_guard_reject_reason__"

#: 删除/删源时禁止命中的用户级敏感路径，与 remote_config.yml 的黑名单保持一致。
#: clean 的白名单允许 /home，但 /home/*/.ssh/authorized_keys 这类路径仍必须拒绝。
SENSITIVE_PATH_RE = re.compile(
    r"(^|/)(\.ssh|\.bashrc|\.bash_profile|\.profile|\.netrc|\.my\.cnf)(/|$)"
)

#: 与 ``SENSITIVE_PATH_RE`` 对齐的敏感 basename 列表（glob 模式匹配判定用）。
_SENSITIVE_BASENAMES = (
    ".ssh",
    ".bashrc",
    ".bash_profile",
    ".profile",
    ".netrc",
    ".my.cnf",
)

#: 通配符元字符：* ? [ ] { }。bash compgen -G、find 与 Python glob 都可能因
#: 模式展开到与字面量不同的真实路径，安全校验必须按展开后的对象判定或直接
#: 拒绝（fail-closed）。
_GLOB_META_CHARS = "*?[]{}"

#: 单次 clean/archive 允许的目标主机数上限（清单可解析时校验）。
DEFAULT_MAX_TARGETS = 100


class RemoteOp(object):
    """一种远程操作的描述。"""

    __slots__ = (
        "allow_kv_extras",
        "allowed_kv_keys",
        "build_extra_vars",
        "description",
        "guard",
        "min_args",
        "name",
        "playbook",
        "strips_own_flags",
        "usage_args",
    )

    def __init__(
        self,
        name: str,
        playbook: str,
        min_args: int,
        build_extra_vars: RemoteExtraVarsBuilder,
        *,
        usage_args: str = "",
        allow_kv_extras: bool = False,
        allowed_kv_keys: Sequence[str] = (),
        description: str = "",
        guard: RemoteGuard | None = None,
        strips_own_flags: bool = True,
    ) -> None:
        self.name = name
        self.playbook = playbook
        self.min_args = min_args
        self.build_extra_vars = build_extra_vars
        self.usage_args = usage_args
        self.allow_kv_extras = allow_kv_extras
        #: 允许通过命令行 k=v 传入的显式白名单；allow_kv_extras 为假时恒为空，
        #: 保证任何未登记的键（含 _ 开头与 playbook 内部安全变量）都会被拒绝。
        self.allowed_kv_keys = frozenset(allowed_kv_keys) if allow_kv_extras else frozenset()
        self.description = description
        self.guard = guard
        #: 该子命令是否把 --yes/-y 当自己的确认选项（从载荷里剥离）。
        #: cmd/cfg 也挂了 guard（广播目标校验），但 --yes 仍是远程命令/配置
        #: 载荷的一部分，必须原样透传，因此登记为 False。
        self.strips_own_flags = strips_own_flags

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        return "RemoteOp(name={!r}, playbook={!r})".format(self.name, self.playbook)


_REMOTE_OPS: dict[str, RemoteOp] = {}


def _normalize_remote_op_name(name: object) -> str:
    """校验并规范化远程操作名（非空、不含空白），返回去空白后的键名。"""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("远程操作名不能为空")
    key = name.strip()
    if any(ch.isspace() for ch in key):
        raise ValueError("远程操作名不能包含空白字符: {!r}".format(name))
    return key


def _validate_remote_op_args(
    playbook: object,
    min_args: object,
    build_extra_vars: object,
    guard: object,
    key: str,
) -> None:
    """校验 playbook / min_args / 回调，失败时抛出与登记入口一致的异常。"""
    if not isinstance(playbook, str) or not playbook.strip():
        raise ValueError("远程操作 {} 的 playbook 名不能为空".format(key))
    if not isinstance(min_args, int) or min_args < 0:
        raise ValueError("远程操作 {} 的 min_args 必须是非负整数: {!r}".format(key, min_args))
    if not callable(build_extra_vars):
        raise TypeError("远程操作 {} 的 build_extra_vars 必须可调用".format(key))
    if guard is not None and not callable(guard):
        raise TypeError("远程操作 {} 的 guard 必须可调用".format(key))


def _validate_allowed_kv_keys(allowed_kv_keys: Sequence[str], key: str) -> frozenset[str]:
    """校验 allow_kv_extras 的显式允许键白名单，返回去空白后的集合。

    启用 ``k=v`` 额外变量的操作必须显式给出白名单（缺失即登记失败，避免未来
    新增操作忘配白名单而 fail-open）；白名单键不得为空、含空白/``=`` 或以
    ``_`` 开头（``_`` 前缀保留给 playbook 内部变量与 CLI 放行标记）。
    """
    if not allowed_kv_keys:
        raise ValueError(
            "远程操作 {} 启用 allow_kv_extras 时必须提供 allowed_kv_keys 白名单".format(key)
        )
    keys: set[str] = set()
    for item in allowed_kv_keys:
        if not isinstance(item, str):
            raise ValueError("远程操作 {} 的 allowed_kv_keys 必须是字符串: {!r}".format(key, item))
        name = item.strip()
        if not name:
            raise ValueError("远程操作 {} 的 allowed_kv_keys 不能包含空键名".format(key))
        if name.startswith("_"):
            raise ValueError(
                "远程操作 {} 的 allowed_kv_keys 不能放行 _ 开头的内部键: {}".format(key, name)
            )
        if any(ch.isspace() for ch in name) or "=" in name:
            raise ValueError(
                "远程操作 {} 的 allowed_kv_keys 键名不能含空白或 '=': {!r}".format(key, name)
            )
        keys.add(name)
    return frozenset(keys)


def _ensure_remote_op_not_registered(key: str, replace: bool) -> None:
    """同名登记且未允许覆盖时拒绝。"""
    if key in _REMOTE_OPS and not replace:
        raise ValueError("远程操作 {} 已登记（如需覆盖请传 replace=True）".format(key))


def register_remote_op(
    name: str,
    playbook: str,
    min_args: int,
    build_extra_vars: RemoteExtraVarsBuilder,
    *,
    usage_args: str = "",
    allow_kv_extras: bool = False,
    allowed_kv_keys: Sequence[str] = (),
    description: str = "",
    guard: RemoteGuard | None = None,
    strips_own_flags: bool = True,
    replace: bool = False,
) -> RemoteOp:
    """登记一种远程操作。

    Args:
        name: ``xhm remote <name>`` 的子命令名（非空、不含空白）
        playbook: ``common.ansible_ops.PLAYBOOK_FILES`` 里的操作名
        min_args: 最少位置参数个数（不足时打印用法并退出 2）
        build_extra_vars: 位置参数 → extra vars 字典
        usage_args: 用法行里的参数占位（如 ``"<target> <clean_path> [k=v...]"``）
        allow_kv_extras: 是否把 ``k=v`` 解析成额外变量（默认否，
            避免 ``echo a=b`` 这类载荷被当成 extra vars）
        allowed_kv_keys: allow_kv_extras=True 时允许的键白名单（必填）；
            未列入的键（含 ``_`` 开头与 playbook 内部安全变量）在进入 guard
            前即被拒绝，防止 ``-e`` 覆盖 playbook 内部判定变量
        description: 人类可读说明（用于用法表）
        guard: 执行前的安全校验回调，返回 None 继续、返回退出码则中止
        strips_own_flags: 是否把 ``--yes`` / ``-y`` 当本子命令自己的选项并从
            载荷里剥离。clean/archive/copy/fetch 为 True；cmd/cfg 虽也挂了
            guard（广播目标校验），但 ``--yes`` 属于命令/配置载荷，必须透传，
            因此登记为 False（仅剥离目标之前的选项区，见 ``_split_payload``）
        replace: 允许覆盖同名登记

    Raises:
        TypeError: build_extra_vars/guard 不可调用
        ValueError: 名字为空/含空白、min_args 非法、playbook 为空、
            allow_kv_extras 缺少/含非法白名单键或重名
    """
    key = _normalize_remote_op_name(name)
    _validate_remote_op_args(playbook, min_args, build_extra_vars, guard, key)
    _ensure_remote_op_not_registered(key, replace)
    kv_keys = _validate_allowed_kv_keys(allowed_kv_keys, key) if allow_kv_extras else frozenset()
    op = RemoteOp(
        key,
        playbook.strip(),
        min_args,
        build_extra_vars,
        usage_args=str(usage_args or ""),
        allow_kv_extras=bool(allow_kv_extras),
        allowed_kv_keys=tuple(kv_keys),
        description=str(description or ""),
        guard=guard,
        strips_own_flags=bool(strips_own_flags),
    )
    _REMOTE_OPS[key] = op
    return op


def get_remote_op(name: object) -> RemoteOp | None:
    """按名字取远程操作；未登记返回 None（调用方决定报错方式）。"""
    key = name.strip() if isinstance(name, str) else ""
    return _REMOTE_OPS.get(key)


def available_remote_ops() -> list[str]:
    """已登记的远程操作名（排序）。"""
    return sorted(_REMOTE_OPS)


def remote_ops_table() -> dict[str, str]:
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
    lines.extend(
        [
            "",
            "  clean/archive/copy/fetch 支持 --yes / -y 跳过确认；"
            "非交互环境（cron/CI）必须显式传 --yes。",
            "  target / src_host / dest_host 为 all 或 *（含通配符）时，"
            "clean/archive/copy/fetch/cmd/cfg 必须显式传 --yes，交互环境也一样。",
            "  cmd/cfg 的广播确认只认 target 之前的 --yes / -y；"
            "target 之后的 -y/--yes 属于命令/配置载荷，原样透传、不算确认"
            "（如 remote cmd all yum -y update 会被拒绝）。",
            "  clean 两种写法二选一，不能混用：",
            "    xhm remote clean <target> <clean_path>        # 支持通配符与逗号分隔多路径",
            "    xhm remote clean <target> clean_dir=<目录> clean_pattern=<模式> [clean_age_days=N]",
            "  target 用清单里的主机组（jar_a）、主机别名（jara1）或 IP；",
            "  IP 会自动反查清单别名，解析不出或多台主机时直接报错退出。",
            "  ansible 版本、清单路径、UTF-8 locale 由框架自动处理，无需手工指定。",
            "",
        ]
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 内置操作
# ---------------------------------------------------------------------------


def _build_cmd(positional: Sequence[str]) -> dict[str, object]:
    return {"target": positional[0], "cmd": " ".join(positional[1:])}


def _build_cfg(positional: Sequence[str]) -> dict[str, object]:
    return {"target": positional[0], "config_path": positional[1]}


def _is_local_token(value: object) -> bool:
    """位置参数是否表示「控制机」（字面量 ``local``，大小写不敏感）。

    只认 ``local``。``localhost`` 是清单里可解析的真实主机名，语义上属于
    「远端」，不能一起翻译：那样会改变模式三（远端→远端）的目标。
    """
    return str(value).strip().lower() == "local"


def _translate_local_host(extra_vars: dict[str, object], host_key: str) -> None:
    """把 ``local`` 主机参数改写成 Ansible 隐式主机 ``localhost``。

    ``hosts:`` 与 ``delegate_to:`` 会把这些值直接当 Ansible 主机名用，而
    ``local`` 并不是清单里的主机——不翻译就会去 ssh 一个叫 ``local`` 的主机
    （``Could not resolve hostname local``）或因匹配不到主机而静默空跑
    （exit 0、0 台主机）。只翻译字面量 ``local``：``localhost`` 是清单里可
    解析的真实主机名，语义上属于「远端」，翻译它会改变模式三的目标。
    """
    if _is_local_token(extra_vars.get(host_key)):
        extra_vars[host_key] = "localhost"


def _localize_control_host(extra_vars: dict[str, object], host_key: str, marker_key: str) -> None:
    """把 ``local`` 同时翻译成 playbook 的主机变量与 ``when`` 判定标记。

    ``remote_copy.yml`` 用 **两个** 变量判定控制机侧：主机变量（``src_host`` /
    ``dest_host``）给 Ansible 选主机，标记变量（``src`` / ``dest``）给 ``when``
    判定 ``_is_src_local`` / ``_is_dest_local``。字面量 ``local`` 必须两处都写，
    否则条件分支永远进不去（本函数原先只给主机变量，``src``/``dest`` 缺失）：
    模式一退化成静默空跑，模式二则去 ssh ``local``。
    """
    if _is_local_token(extra_vars.get(host_key)):
        extra_vars[marker_key] = "local"
        _translate_local_host(extra_vars, host_key)


def _build_copy(positional: Sequence[str]) -> dict[str, object]:
    """copy 的 extra vars：``<src_host> <src_path> <dest_host> <dest_path>``。

    模式一（控制机→远端）、模式二（远端→控制机）的控制机侧都可以写
    ``local``；这里把它翻译成 ``src``/``dest`` 标记 + ``localhost`` 主机名，
    否则 playbook 的 ``_is_src_local`` / ``_is_dest_local`` 永远为假
    （它读的是 ``src`` / ``dest``，而本函数原先只给主机变量）：模式一退化成
    匹配不到 ``local`` 主机的静默空跑，模式二则去 ssh ``local``。
    """
    extra_vars: dict[str, object] = {
        "src_host": positional[0],
        "src_path": positional[1],
        "dest_host": positional[2],
        "dest_path": positional[3],
    }
    _localize_control_host(extra_vars, "src_host", "src")
    _localize_control_host(extra_vars, "dest_host", "dest")
    return extra_vars


def _build_fetch(positional: Sequence[str]) -> dict[str, object]:
    """fetch 的 extra vars：``<src_host> <src_path> <dest_path>``。

    fetch 永远是「远端→控制机」，所以 ``dest=local`` 固定写死；但 ``dest_host``
    也必须一起给：``delegate_to: "{{ dest_host }}"`` 在 ``when:`` 之前渲染，
    缺失时模式一/三的任务在 fetch 上直接 fatal（``'dest_host' is undefined``），
    连 ``_is_dest_local`` 的拉取分支都到不了。
    """
    extra_vars: dict[str, object] = {
        "src_host": positional[0],
        "src_path": positional[1],
        "dest": "local",
        "dest_host": "localhost",
        "dest_path": positional[2],
    }
    # fetch 的源按定义是远端主机；但仍接受 ``local`` 写法并翻译成 localhost，
    # 避免同样被当成 ssh 主机名或匹配不到主机。**不写** ``src`` 标记：fetch
    # 始终是模式二（``_is_dest_local``），写 ``src=local`` 会额外触发模式一的
    # 分发任务。
    _translate_local_host(extra_vars, "src_host")
    return extra_vars


def _build_clean(positional: Sequence[str]) -> dict[str, object]:
    """clean 的 extra vars。

    ``clean_path`` 仍走位置参数；目录模式（``clean_dir=... clean_pattern=...``）
    通过 ``k=v`` 传入，因此不能再把 ``positional[1]`` 写死成 clean_path。
    多余的位置参数显式报错，避免 ``clean all /a /b`` 静默只删 ``/a``。
    """
    extra_vars: dict[str, object] = {"target": positional[0]}
    if len(positional) > 1:
        extra_vars["clean_path"] = positional[1]
    if len(positional) > 2:
        raise ValueError(
            "clean 位置参数过多: {}（clean_path 只能给一个；目录模式请用 "
            "clean_dir=... clean_pattern=...）".format(" ".join(positional[2:]))
        )
    return extra_vars


def _build_archive(positional: Sequence[str]) -> dict[str, object]:
    return {"target": positional[0], "src": positional[1], "dest": positional[2]}


#: 删除源/清理时必须拒绝的系统与顶层目录（与 playbook 侧黑名单保持一致）
DENY_EXACT_PATHS = frozenset(
    {
        "/",
        "/etc",
        "/usr",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64",
        "/boot",
        "/dev",
        "/proc",
        "/sys",
        "/root",
        "/var",
        "/home",
        "/tmp",  # nosec B108 # 路径拒绝名单成员，不是写入临时文件
        "/projects",
        "/app",
        "/data",
        "/opt",
    }
)

#: 传输类操作（copy/fetch）额外拒绝的「系统根」：命中本目录及其任意子路径都拒绝。
#: 不含 /tmp /projects /app /data /opt /home /var —— 它们是部署与日志落点，
#: 整个工作根都不拒绝（fetch 日志到 /tmp 根、部署文件到 /projects 根都正当）。
DENY_SYSTEM_PREFIXES = frozenset(
    {
        "/",
        "/etc",
        "/usr",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64",
        "/boot",
        "/dev",
        "/proc",
        "/sys",
        "/root",
    }
)

#: 工作根下仍必须拒绝的「危险子路径」：这些位置是代码执行/持久化通道，
#: 与工作根本身的部署/日志用途无关，因此不能随工作根一起放行。
#: /var/spool/cron/crontabs 由 /var/spool/cron 的前缀覆盖。
DENY_SYSTEM_SUBPATHS = frozenset(
    {
        "/var/spool/cron",  # crontab（RHEL /var/spool/cron，Debian /var/spool/cron/crontabs）
        "/var/spool/at",  # at 任务
    }
)

#: 大小写折叠后的比对集合：拒绝名单常量是全小写，输入归一化后先 ``casefold()``
#: 再与这些集合比对，避免 ``/ETC/hosts``、``/Etc/shadow`` 等大小写变体绕过。
_DENY_EXACT_PATHS_CASEFOLD = frozenset(path.casefold() for path in DENY_EXACT_PATHS)
_DENY_SYSTEM_PREFIXES_CASEFOLD = frozenset(path.casefold() for path in DENY_SYSTEM_PREFIXES)
_DENY_SYSTEM_SUBPATHS_CASEFOLD = frozenset(path.casefold() for path in DENY_SYSTEM_SUBPATHS)


def _has_yes(argv: Sequence[str]) -> bool:
    """命令行是否显式传了 --yes / -y。"""
    return "--yes" in argv or "-y" in argv


def _has_yes_before_positional(argv: Sequence[str]) -> bool:
    """**选项区**（首个位置参数之前）是否显式传了 --yes / -y。

    只用于 cmd/cfg：它们的 target 是第一个位置参数，target 之后的
    ``--yes`` / ``-y`` 属于远程命令/配置载荷（``yum -y update``、
    ``apt-get --yes install``），是最常见的包管理器写法，绝不能当成
    「我要广播」的确认。``k=v`` 额外变量仍属于选项区（与
    ``xhm/remote_cmd.py`` 的 ``_split_own_flags`` 同口径），跨过它们继续
    找确认选项，遇到第一个非选项 token（target）即停止。

    ``argv[0]`` 是子命令名，跳过。
    """
    for arg in argv[1:]:
        if arg in ("--yes", "-y"):
            return True
        if "=" not in arg:
            return False
    return False


def _reject(extra_vars: dict[str, object], message: str, code: int = 2) -> int:
    """输出拒绝原因、把原因暂存到 extra_vars 供 run() 写审计，返回退出码。"""
    extra_vars[REJECT_REASON_KEY] = message
    sys.stderr.write("[!] {}\n".format(message))
    return code


_TARGET_OPERATORS = frozenset({"!", "&"})
#: 与 playbook ``*_prefixed_tokens`` 逐字一致的切分正则（``\s*[!&]?\s*...``）：
#: 把 ``& jara1`` / ``! web1`` 这类「操作符 + 空白」粘成一个带前缀 token。
_TARGET_PREFIXED_TOKEN_RE = re.compile(r"\s*[!&]?\s*[^,:&!\s\]]+")


def _all_target_tokens_prefixed(text: str) -> bool:
    """目标串的 prefixed token 是否非空且全部以 ``!`` / ``&`` 开头。

    逐字等价于 5 个 remote playbook 的 ``_target_prefixed_tokens`` 全前缀判定：
    ``regex_findall('\\s*[!&]?\\s*[^,:&!\\s\\]]+') | map('trim') | select``
    后拒绝匹配 ``[!&]`` 的条数为 0。用同一正则保证两侧不产生新口径分歧。
    """
    tokens = [token.strip() for token in _TARGET_PREFIXED_TOKEN_RE.findall(text)]
    tokens = [token for token in tokens if token]
    return bool(tokens) and all(token[0] in _TARGET_OPERATORS for token in tokens)


def _split_target_operator(token: str) -> tuple[str, str]:
    """拆分 token 的 ``!``（排除）/ ``&``（交集）前缀，返回 (操作符, 主体)。

    无前缀时操作符为空串；主体去掉前缀后的空白（``"& h3"`` → ``("&", "h3")``）。
    """
    text = token.strip()
    if text[:1] in _TARGET_OPERATORS:
        return text[:1], text[1:].strip()
    return "", text


def _has_executable_token(tokens: Sequence[str]) -> bool:
    """是否至少有一个不是纯分隔符（``:,&!``）的主机模式 token。"""
    return any(bool(token.strip(":,&!")) for token in tokens)


def _is_broadcast_body(body: str) -> bool:
    """主机模式主体是否命中广播口径（all / 段首 ~ / 通配符 *?[）。"""
    if body.lower() == "all":
        return True
    if body.startswith("~"):
        return True
    return any(ch in body for ch in "*?[")


def is_broadcast_target(target: object) -> bool:
    """目标是否等于 all/*/~regex（含 Ansible 通配符/正则主机模式）。

    clean/archive 是破坏性操作，``all``、``*``、``jar*`` 这类广播目标
    必须由调用方显式 ``--yes`` 表达意图；交互环境也不例外。

    ``~regex`` 是 Ansible 合法的正则主机模式（``~.`` 命中全部主机），与
    ``*?[`` 同口径按广播处理：只看 Ansible 的 ``*?[`` 会把它整段漏过。
    按 ``,:&!`` 分段后**段首**为 ``~`` 即视为广播（普通主机名里含 ``~``
    不受影响）；宁可过度拦，也不能让 ``~.`` 静默广播到全部主机。

    纯分隔符/空白（``","``、``":"``、``",,"``、``" , "``、``"&&"``）去掉
    分隔符和空白后为空，但非空 target 会被 Ansible 当作广播主机模式：切不出
    任何段时逐段校验与广播判定都会整体跳过，因此同样按广播拦截。

    非空 token **全部**带 ``!``（排除）/ ``&``（交集）前缀时也按广播处理：
    Ansible 对没有普通选中段的模式以全集为基数（``!local1`` = 全集去除
    local1），与 ``all:!local1`` 语义等价，口径必须一致；含任一未加前缀的
    选中段（``jar_a``、``jar_a,jar_b``、``jar_a,!web1``）则仍是普通列表。

    操作符与主体之间带空白（``& jara1``、``! web1``）时，Ansible
    ``split_host_pattern`` 会切成 ``['&', 'jara1']`` 把主体当成普通选中段，
    但 playbook 的 ``_target_prefixed_tokens`` 正则会把它们粘成一个带前缀
    token 判广播。本函数在 ``split_host_pattern`` 之前先用与 playbook
    **逐字相同**的正则 ``\\s*[!&]?\\s*[^,:&!\\s\\]]+`` 做同一全前缀判定，
    对齐方向与 playbook 一致（fail-closed，判广播、要求 ``--yes``），
    绝不放宽任何一侧。

    切分按 Ansible ``split_host_pattern``：``&``/``!`` 只按**段首**分类，
    段内出现时整段是一个字面主机模式（``!local1&local2``、``!all&all``）
    同样按广播拦截。纯分隔符段（``"::,,"``、``",:&!,"``）不构成可执行
    主机模式，保守按广播处理（与旧行为一致）。
    """
    text = str(target or "").strip()
    if not text:
        return False
    if _all_target_tokens_prefixed(text):
        return True
    tokens = [token for token in _split_target_tokens(text) if token]
    if not _has_executable_token(tokens):
        return True
    has_select_token = False
    for token in tokens:
        op, body = _split_target_operator(token)
        if not op:
            has_select_token = True
        if _is_broadcast_body(body):
            return True
    return not has_select_token


def _configured_max_targets() -> int:
    """单次删除类操作允许的目标主机数；0 表示不限制。

    优先级：``XHM_REMOTE_MAX_TARGETS`` 环境变量 > framework.yaml
    ``remote.max_targets`` > :data:`DEFAULT_MAX_TARGETS`。
    """
    raw: object = os.environ.get("XHM_REMOTE_MAX_TARGETS")
    if raw is None:
        try:
            from common.framework_config import get as get_config

            raw = get_config("remote", "max_targets", DEFAULT_MAX_TARGETS)
        except (
            ImportError,
            XhmError,
            OSError,
            ValueError,
            TypeError,
        ):  # 配置层异常不能把 guard 变成 traceback
            raw = DEFAULT_MAX_TARGETS
    try:
        return max(0, int(str(raw).strip()))
    except (TypeError, ValueError):
        return DEFAULT_MAX_TARGETS


def _group_hosts(hosts_by_group: dict[str, Any], group: str) -> set[str]:
    """组内主机名集合；清单成员缺少 ``name`` 时跳过。"""
    return {str(item.get("name")) for item in hosts_by_group.get(group, []) if item.get("name")}


def _regex_group_candidates(
    all_hosts: set[str], hosts_by_group: dict[str, Any]
) -> dict[str, set[str]]:
    """构造 Ansible ``~regex`` 按名称匹配时的组候选（含隐式 ``all``/``ungrouped``）。

    Ansible ``InventoryManager._enumerate_matches`` 在 ``self._inventory.groups``
    上匹配组名，其中除清单里的普通组外，始终包含两个隐式组：

    - ``all``：清单全部主机；
    - ``ungrouped``：不属于任何普通组的主机（``all_hosts`` 减去各组主机并集）。

    这两个隐式组不在 ``get_raw_inventory()["hosts_by_group"]`` 里，漏掉会让
    ``~a``/``~al``/``~all``/``~^a`` 这类段首命中 ``all`` 的正则计成 0 台
    （undercount，max_targets fail-open）。隐式组覆盖同名显式键，与 Ansible
    内置组语义一致。
    """
    groups: dict[str, set[str]] = {
        group: _group_hosts(hosts_by_group, group) for group in hosts_by_group
    }
    grouped: set[str] = set()
    for group, members in groups.items():
        if group not in ("all", "ungrouped"):
            grouped.update(members)
    groups["all"] = set(all_hosts)
    groups["ungrouped"] = set(all_hosts) - grouped
    return groups


class _TargetRangeError(ValueError):
    """目标范围语法无法展开（例如超过 expand_host_pattern 的展开上限）。

    范围语法是本项目自己支持的输入（``jara[1:200]``），无法展开意味着
    guard 无法确认实际目标主机数，必须 fail-closed 拒绝，不能按「解析不到
    就跳过校验」放行。
    """


class _TargetRegexError(ValueError):
    """目标 ``~regex`` 正则无法解析（Python ``re.error``）。

    Python 判非法时无法预知 Ansible 实际匹配多少主机：未闭合的 ``[`` 在
    Ansible 会按字面前缀处理（``~[`` 匹配全部主机），其余非法模式可能报错
    或匹配 0 台。因此无法确认目标规模，必须 fail-closed 拒绝。
    """


_TARGET_COLON_TOKEN_RE = re.compile(r"(?:[^\s:\[\]]|\[[^\]]*\])+")
_TARGET_ADDRESS_RANGE_RE = re.compile(
    r"\[(?:[a-z]:[a-z]|[0-9a-f]+:[0-9a-f]+)(?::[0-9]+)?\]", re.IGNORECASE
)
_TARGET_HOSTNAME_LABEL = (
    r"(?:\w|\[(?:[a-z]:[a-z]|[0-9]+:[0-9]+)(?::[0-9]+)?\])"
    r"(?:[\w_-]|\[(?:[a-z]:[a-z]|[0-9]+:[0-9]+)(?::[0-9]+)?\])*(?<![_-])"
)
_TARGET_HOSTNAME_RE = re.compile(
    r"^{0}(?:\.{0})*$".format(_TARGET_HOSTNAME_LABEL),
    re.IGNORECASE,
)
_TARGET_BRACKET_PORT_RE = re.compile(r"^\[(.+)\]:([0-9]+)$")
_TARGET_HOSTPORT_RE = re.compile(r"^((?:[^:\[\]]|\[[^\]]*\])*):([0-9]+)$")


def _is_target_address(text: str) -> bool:
    """降级判定 ``parse_address(..., allow_ranges=True)`` 是否可解析。"""
    for candidate in (text, _TARGET_ADDRESS_RANGE_RE.sub("0", text)):
        try:
            ipaddress.ip_address(candidate)
        except ValueError:
            continue
        return True
    return bool(_TARGET_HOSTNAME_RE.match(text))


def _is_single_target_address(text: str) -> bool:
    """整段是否是一个 IPv4/IPv6/``host:port``/``host[1:3]`` 主机模式。"""
    match = _TARGET_BRACKET_PORT_RE.match(text)
    if not match:
        match = _TARGET_HOSTPORT_RE.match(text)
    host = match.group(1) if match else text
    return _is_target_address(host)


def _split_target_tokens_fallback(text: str) -> list[str]:
    """ansible-core 不可导入时的降级切分：等价于 ``split_host_pattern``。"""
    if "," in text:
        patterns = text.split(",")
    elif _is_single_target_address(text):
        patterns = [text]
    else:
        patterns = _TARGET_COLON_TOKEN_RE.findall(text)
    return [pattern.strip() for pattern in patterns if pattern.strip()]


def _ansible_split_host_pattern(text: str) -> list[str] | None:
    """调用 ansible-core 的 ``split_host_pattern``；缺少 Python 包时返回 None。"""
    try:
        from ansible.inventory.manager import split_host_pattern
    except ImportError:
        return None
    return [str(token) for token in split_host_pattern(text)]


def _split_target_tokens(text: str) -> list[str]:
    """按 Ansible ``split_host_pattern`` 切分目标串（``&``/``!`` 不参与切分）。

    规则与 ansible-core ``ansible/inventory/manager.py`` 一致：

    1. 含 ``,`` 时直接按 ``,`` 切；
    2. 否则先 ``parse_address(..., allow_ranges=True)`` 试一次（IPv4/IPv6、
       ``host:port``、``host[1:3]`` 整段为一个模式）；
    3. 解析失败才按 ``:`` 切（``[N:M]`` 括号内冒号保留）。

    ``&``/``!`` 只在 ``order_patterns`` 里按**段首**分类；写在段内
    （``!local1&local2``、``!all&all``、``local1&local2,local3``）时整段是
    一个字面主机模式，解析不到由调用方 fail-closed 拒绝。空段按 Ansible
    行为丢弃。缺少 ansible Python 包时走等价降级实现。
    """
    tokens = _ansible_split_host_pattern(text)
    if tokens is None:
        return _split_target_tokens_fallback(text)
    return tokens


def _expand_target_token(token: str) -> list[str]:
    """把一个目标 token 的范围语法（``jara[1:3]``）展开成主机名列表。

    复用 :func:`common.inventory_parser.expand_host_pattern`，不要另写正则；
    展开超上限时其 ``ValueError`` 统一转成 :class:`_TargetRangeError`。
    """
    from common.inventory_parser import expand_host_pattern

    try:
        return expand_host_pattern(token)
    except ValueError as exc:
        raise _TargetRangeError(
            "目标范围无法展开（{}），无法确认目标主机数，拒绝执行；请缩小 target 或调高上限".format(
                exc
            )
        ) from exc


def _resolve_direct_target(
    token: str,
    all_hosts: set[str],
    hosts_by_group: dict[str, Any],
    addr_map: dict[str, Any],
) -> set[str] | None:
    """解析直接命中的目标 token（``all`` / 组名 / 主机名 / 地址 / 地址值）。

    命中返回主机集合（空组也返回空集），未命中返回 ``None`` 交由后续分支。
    """
    if token.lower() == "all":
        return set(all_hosts)
    if token in hosts_by_group:
        return _group_hosts(hosts_by_group, token)
    if token in all_hosts or token in addr_map:
        return {token}
    if token in addr_map.values():
        return {name for name, addr in addr_map.items() if addr == token}
    return None


def _resolve_regex_target(
    token: str,
    all_hosts: set[str],
    hosts_by_group: dict[str, Any],
) -> set[str]:
    """解析段首 ``~`` 的 Ansible 正则主机模式，返回命中的主机集合。

    剩余部分与 Ansible ``_match_list`` 同口径用 ``re.match``（段首锚定）匹配
    主机名与组名（命中的组按组内主机展开，组候选含隐式 ``all``/``ungrouped``，
    见 :func:`_regex_group_candidates`）。非法正则（``re.error``）抛
    :class:`_TargetRegexError`，由调用方按 fail-closed 拒绝。
    """
    try:
        pattern = re.compile(token[1:])
    except re.error as exc:
        raise _TargetRegexError(
            "目标正则无法解析（{}）：{}，无法确认目标主机数，拒绝执行".format(token, exc)
        ) from exc
    regex_hosts = {name for name in all_hosts if pattern.match(name)}
    candidates = _regex_group_candidates(all_hosts, hosts_by_group)
    for group, members in candidates.items():
        if pattern.match(group):
            regex_hosts.update(members)
    return regex_hosts


def _resolve_wildcard_target(
    token: str,
    all_hosts: set[str],
    hosts_by_group: dict[str, Any],
) -> tuple[set[str], bool]:
    """解析含 ``*?[`` 的通配符目标，返回 (命中集合, 是否解析成功)。

    匹配组名与主机名并取并集；只匹配到空组时仍视为解析成功（``matched`` 为
    ``True``），避免误报未知目标。
    """
    matched = False
    hosts: set[str] = set()
    for group in fnmatch.filter(hosts_by_group, token):
        hosts.update(_group_hosts(hosts_by_group, group))
        matched = True
    for name in fnmatch.filter(all_hosts, token):
        hosts.add(name)
        matched = True
    return hosts, matched


def _resolve_target_token(
    token: str,
    all_hosts: set[str],
    hosts_by_group: dict[str, Any],
    addr_map: dict[str, Any],
) -> tuple[set[str], bool]:
    """解析单个目标 token。

    Returns:
        (命中的主机集合, 是否解析成功)。解析失败时集合为空、标志为 False；
        ``all`` / 组名 / 主机名 / IP / 通配符各分支的匹配语义与原实现一致，
        通配符只匹配到空组时仍视为解析成功（避免误报未知目标）。
        段首 ``~`` 按 Ansible 正则主机模式处理：剩余部分与 Ansible
        ``_match_list`` 同口径用 ``re.match``（段首锚定）匹配主机名与组名
        （命中的组按组内主机展开，组候选含隐式 ``all``/``ungrouped``，见
        :func:`_regex_group_candidates`）。不能按段区分正向/排除使用不同
        函数：``re.search`` 对排除段是超集命中，会多排除、少算主机使 guard
        fail-open。非法正则（``re.error``）抛 :class:`_TargetRegexError`，由
        调用方按 fail-closed 拒绝。
    """
    direct = _resolve_direct_target(token, all_hosts, hosts_by_group, addr_map)
    if direct is not None:
        return direct, True
    if token.startswith("~"):
        return _resolve_regex_target(token, all_hosts, hosts_by_group), True
    if any(ch in token for ch in "*?["):
        return _resolve_wildcard_target(token, all_hosts, hosts_by_group)
    return set(), False


def _collect_target_sets(
    text: str,
    all_hosts: set[str],
    hosts_by_group: dict[str, Any],
    addr_map: dict[str, Any],
) -> tuple[set[str] | None, list[set[str]], list[set[str]], list[str]]:
    """把目标串解析成 (选中集合, 交集集合列表, 排除集合列表, 未知 token)。

    选中集合为 None 表示没有显式选中段，Ansible 语义以全集 ``all`` 为基数。
    每个 token（含 ``!`` / ``&`` 前缀后的主体）先展开范围再解析；解析不出的
    主机名/模式收进 ``unknown``，由调用方 fail-closed 拒绝。
    """
    selected: set[str] | None = None
    intersections: list[set[str]] = []
    exclusions: list[set[str]] = []
    unknown: list[str] = []
    for token in _split_target_tokens(text):
        op, body = _split_target_operator(token)
        if not body:
            unknown.append(token)
            continue
        for expanded in _expand_target_token(body):
            hosts, resolved = _resolve_target_token(expanded, all_hosts, hosts_by_group, addr_map)
            if not resolved:
                unknown.append(expanded)
            elif op == "!":
                exclusions.append(hosts)
            elif op == "&":
                intersections.append(hosts)
            else:
                if selected is None:
                    selected = set()
                selected.update(hosts)
    return selected, intersections, exclusions, unknown


def _apply_target_sets(
    selected: set[str] | None,
    intersections: Sequence[set[str]],
    exclusions: Sequence[set[str]],
    all_hosts: set[str],
) -> set[str]:
    """按 Ansible 语义合成最终主机集合：选中（无则全集）→ 交集 → 排除。"""
    result = set(all_hosts if selected is None else selected)
    for hosts in intersections:
        result &= hosts
    for hosts in exclusions:
        result -= hosts
    return result


def _target_host_count(target: object) -> tuple[int | None, str]:
    """按清单解析目标包含的主机数（Ansible 主机模式语义）。

    - 目标切分按 Ansible ``split_host_pattern``，``!`` 排除段与 ``&`` 交集段
      按 ``order_patterns`` 只认段首前缀并合成：选中段并集（没有选中段时
      基数为全集）→ 依次与 ``&`` 取交集 → 依次减去 ``!``；因此 ``!local1``
      在 5 台清单上计数 4，而 ``!local1&local2`` 段内 ``&`` 是字面主机名。
    - ``[N:M]`` 范围语法先经 ``inventory_parser.expand_host_pattern`` 展开成
      主机名再逐个解析计数；展开失败（如超上限）抛 :class:`_TargetRangeError`，
      非法 ``~regex`` 抛 :class:`_TargetRegexError`，均由
      :func:`_check_target_guard` 按 fail-closed 拒绝。
    - 任何解析不出的 token（含段内 ``&``/``!`` 的字面主机模式、只有操作符
      没有主机名、范围展开出清单外主机）返回 None + 原因，由调用方
      fail-closed 拒绝。

    Returns:
        (主机数, 原因)。清单不可用或目标无法解析时主机数为 None，
        原因说明为什么无法确认目标主机数。
    """
    text = str(target or "").strip()
    if not text:
        return 0, ""
    try:
        from common.inventory_utils import get_raw_inventory

        inventory = get_raw_inventory()
    except (ImportError, XhmError, OSError, ValueError, TypeError, KeyError) as exc:
        return None, "清单解析失败，无法确认目标主机数，拒绝执行: {}".format(exc)

    all_hosts = {str(name) for name in (inventory.get("hosts") or [])}
    hosts_by_group: dict[str, Any] = inventory.get("hosts_by_group") or {}
    addr_map: dict[str, Any] = inventory.get("hosts_addr_map") or {}

    selected, intersections, exclusions, unknown = _collect_target_sets(
        text, all_hosts, hosts_by_group, addr_map
    )
    if unknown:
        return None, "目标无法在清单中解析（{}），无法确认目标主机数，拒绝执行".format(
            ", ".join(unknown)
        )
    return len(_apply_target_sets(selected, intersections, exclusions, all_hosts)), ""


def _check_target_guard(
    extra_vars: dict[str, object], argv: Sequence[str], *, destructive: bool
) -> int | None:
    """目标层面的安全校验（clean/archive 共用）。

    - target 必填；
    - ``all`` / ``*`` / 通配符 / 段首 ``~``（Ansible 正则主机模式）目标以及
      全部由 ``!`` / ``&`` 前缀段组成的目标必须显式 ``--yes``（交互环境同样要求）；
    - 删除类操作解析清单得到目标主机数，超过上限即拒绝；目标无法解析或
      清单不可用时同样 fail-closed 拒绝（判不了目标规模不能放行）。
    """
    target = str(extra_vars.get("target") or "").strip()
    if not target:
        return _reject(extra_vars, "必须显式指定 target（禁止隐式作用于全部主机）")
    broadcast = is_broadcast_target(target)
    if broadcast and not _has_yes(argv):
        if not destructive:
            return _reject(
                extra_vars, "target={!r} 会作用于全部/大量主机，必须显式传 --yes".format(target)
            )
        return _reject(
            extra_vars,
            "target={!r} 会作用于全部/大量主机，破坏性操作必须显式传 --yes"
            "（交互环境也不例外）".format(target),
        )
    if destructive:
        try:
            count, warning = _target_host_count(target)
        except (_TargetRangeError, _TargetRegexError) as exc:
            return _reject(extra_vars, str(exc))
        if warning:
            return _reject(extra_vars, warning)
        limit = _configured_max_targets()
        if limit and count is not None and count > limit:
            return _reject(
                extra_vars,
                "目标解析出 {} 台主机，超过单次操作上限 {}（remote.max_targets / "
                "XHM_REMOTE_MAX_TARGETS）；请缩小 target 或显式调高上限".format(count, limit),
            )
    if broadcast:
        # 显式 --yes 已确认广播目标：写放行标记供 playbook 侧第二道闸使用。
        # 只有全部校验都通过后才写，拒绝路径不能残留放行标记。
        extra_vars["_xhm_allow_broadcast"] = "true"
    return None


def apply_broadcast_target_guard(extra_vars: dict[str, object], argv: Sequence[str]) -> int | None:
    """cmd / cfg 的广播目标校验（与 clean/archive/copy/fetch 同口径）。

    ``remote cmd`` 一次可在整个清单上执行任意命令、``remote cfg`` 一次可批量
    改配置，与删除类操作一样属于「必须显式表达意图」的范围：target 命中
    ``all`` / ``*`` / 通配符（``*?[``）/ 段首 ``~``（Ansible 正则主机模式，
    如 ``~.``），按 ``,:&!`` 分段，未显式传 ``--yes`` 即拒绝（返回 2，写审计）。

    确认只认**选项区**（target 之前）的 ``--yes`` / ``-y``：target 之后的
    ``-y`` / ``--yes`` 是远程命令载荷（``cmd all yum -y update``、
    ``cmd all apt-get --yes install nginx``），包管理器最常用这两个 flag，
    若按整条 argv 判定就把「安装/更新」误读成「我要广播」。因此拒绝条件用
    :func:`_has_yes_before_positional` 而不是 clean/archive 用的
    :func:`_has_yes`。

    与 clean/archive/copy/fetch 的差别只在参数语义：``cmd`` 载荷里的
    ``--yes`` / ``-y`` 必须原样透传（见 ``xhm/remote_cmd.py`` 的
    ``_split_payload`` / ``RemoteOp.strips_own_flags``），这里只从**选项区**
    识别确认意图，不修改载荷。

    放行显式确认的广播目标时写入 ``_xhm_allow_broadcast=true``：playbook 侧
    （remote_command.yml / remote_config.yml）据此放行，避免 CLI 与 playbook
    两层判定对 ``--yes`` 打架；直接调用 playbook 时该变量缺失，广播目标仍被
    playbook 自身拒绝。

    Returns:
        None 表示继续执行，否则为应返回的退出码
    """
    target = str(extra_vars.get("target") or "").strip()
    if not target:
        return _reject(extra_vars, "必须显式指定 target（禁止隐式作用于全部主机）")
    if not is_broadcast_target(target):
        return None
    if not _has_yes_before_positional(argv):
        return _reject(
            extra_vars,
            "target={!r} 会作用于全部/大量主机，必须在 target 前显式传 --yes"
            "（命令载荷里的 -y/--yes 不算广播确认）".format(target),
        )
    extra_vars["_xhm_allow_broadcast"] = "true"
    return None


def _clean_target_paths(clean_path: str, clean_dir: str) -> list[str]:
    """clean 实际会删除的路径列表（clean_path 支持逗号分隔）。"""
    if clean_path:
        return [item.strip() for item in clean_path.split(",") if item.strip()]
    return [clean_dir] if clean_dir else []


#: 相对路径的统一拒绝文案：控制机 cwd 与被操作的远端目录无关，拼 cwd 也
#: 判不准落点，只能 fail-closed 拒绝。
_RELATIVE_PATH_REASON = "路径必须是绝对路径，无法确认相对路径的落点"


def _normalize_guard_path(value: str) -> str:
    """传输/清理路径的统一归一化：反斜杠转正斜杠并折算 ``//`` 双前导斜杠。

    ``posixpath.normpath("//etc")`` 仍返回 ``"//etc"``（POSIX 保留双前导
    斜杠），不折叠会绕过精确/前缀比对。
    """
    normalized = posixpath.normpath(str(value).replace("\\", "/"))
    if normalized.startswith("//"):
        normalized = "/" + normalized.lstrip("/")
    return normalized


def _has_glob_meta(value: str) -> bool:
    """路径/模式是否含通配符元字符（* ? [ ] { }）。"""
    return any(ch in value for ch in _GLOB_META_CHARS)


def _glob_segment_matches(pattern_segment: str, literal_segment: str) -> bool:
    """单个路径段模式是否可能匹配给定字面段（大小写折叠，与 CLI casefold 对齐）。"""
    return fnmatch.fnmatchcase(literal_segment.casefold(), pattern_segment.casefold())


def _glob_pattern_rejection(value: str) -> str | None:
    """路径/模式是否会落到敏感名或系统/顶层拒绝目录，命中返回原因。

    失败关闭（fail-closed）：模式只要可能匹配用户级敏感 basename（如
    ``.bash*`` / ``.bashr?`` 匹配 ``.bashrc``，目录模式的 ``clean_pattern``
    可能是字面 ``.bashrc``）或系统/顶层拒绝路径（如 ``/etc*`` 匹配 ``/etc``、
    ``/u?r`` 匹配 ``/usr``、``/var/spool/cro*`` 匹配 ``/var/spool/cron``），
    就拒绝整个模式，绝不把字面模式当成实际删除对象。

    说明：``*`` 这类宽泛 basename 模式按 fnmatch 语义也会匹配 ``.bashrc``
    等敏感名（目录模式 find 确实会匹配点文件），因此同样按保守规则拒绝；
    ``*.tmp``、``/tmp/x/*.tmp`` 这类不会命中敏感名的模式保持放行。
    """
    normalized = _normalize_guard_path(value)
    segments = [segment for segment in normalized.split("/") if segment]
    for segment in segments:
        for sensitive in _SENSITIVE_BASENAMES:
            if _glob_segment_matches(segment, sensitive):
                return "通配符/模式可能匹配敏感路径名 {}".format(sensitive)
    if not _has_glob_meta(value):
        return None
    # 相对模式（如 clean_pattern=.bash*）只匹配目录内 basename，不参与系统
    # 绝对路径前缀判定；敏感 basename 已在上面统一拦截。
    if not normalized.startswith("/"):
        return None
    for exact in _DENY_EXACT_PATHS_CASEFOLD:
        if exact == "/":
            continue
        exact_segments = [segment for segment in exact.split("/") if segment]
        if len(segments) == len(exact_segments) and all(
            _glob_segment_matches(pattern_segment, literal_segment)
            for pattern_segment, literal_segment in zip(segments, exact_segments, strict=True)
        ):
            return "通配符可能匹配拒绝目录 {}".format(exact)
    for prefix in _DENY_SYSTEM_PREFIXES_CASEFOLD | _DENY_SYSTEM_SUBPATHS_CASEFOLD:
        if prefix == "/":
            continue
        prefix_segments = [segment for segment in prefix.split("/") if segment]
        if len(segments) >= len(prefix_segments) and all(
            _glob_segment_matches(pattern_segment, literal_segment)
            for pattern_segment, literal_segment in zip(
                segments[: len(prefix_segments)], prefix_segments, strict=True
            )
        ):
            return "通配符可能命中系统路径 {}".format(prefix)
    return None


def _is_sensitive_path(value: str) -> bool:
    """是否命中 .ssh/.bashrc/.profile/.netrc 等用户级敏感路径。

    相对路径一律 fail-closed（返回 True）：无法确认落点。含 NUL 字节的路径
    同样 fail-closed（POSIX 路径非法，Ansible 传参会截断）。绝对路径比对前先
    ``casefold()``，防止 ``/Users/x/.SSH/id_rsa`` 这类大小写变体绕过。
    """
    raw = str(value)
    if not raw:
        return False
    # NUL 字节在 POSIX 路径里非法，Ansible 传参也会在此截断；统一 fail-closed。
    if "\x00" in raw:
        return True
    normalized = _normalize_guard_path(raw)
    if not normalized.startswith("/"):
        return True
    return bool(SENSITIVE_PATH_RE.search(normalized.casefold()))


def _denied_transfer_path(value: str) -> str | None:
    """传输路径是否命中系统目录拒绝名单。

    命中返回拒绝原因片段（用于拼错误消息），否则返回 None。

    - 相对路径（``../../etc/passwd``、``../etc``、``./../etc/shadow`` 等）
      归一化后仍不以 ``/`` 开头：控制机 cwd 与被操作的远端目录无关，
      拼 cwd 也判不准落点，一律 fail-closed 拒绝。
    - 命中 ``DENY_SYSTEM_PREFIXES``（12 个系统根）及其任意子路径拒绝：
      /etc、/etc/passwd、/etc/cron.d、/usr/local/bin/x、/boot/vmlinuz、
      /proc/self/environ、/root/.ssh 等。/etc、/etc/、/etc/.、/etc/../etc
      归一化后都是 /etc。
    - 工作根本身（/tmp、/projects、/app、/data、/opt、/home、/var）不在这里拒绝：
      ``fetch jara1 /data/app.log /tmp`` 拉日志到 /tmp 根是标准用法，
      ``dest_path=/projects`` 放部署文件同样正当。但工作根下的危险子路径
      （``DENY_SYSTEM_SUBPATHS``：/var/spool/cron、/var/spool/at）仍然拒绝——
      它们是代码执行/持久化通道，与日志/部署用途无关。
    - 含 NUL 字节（``/tmp/\\x00etc``、``/etc\\x00/x``）：POSIX 路径非法，
      Ansible 传参也会截断，直接返回 ``"路径含 NUL 字节"`` 拒绝。
    - 归一化先做，且要吃掉 POSIX 保留的双前导斜杠；比对前再 ``casefold()``，
      ``/ETC/hosts``、``/Etc/shadow`` 等大小写变体同样命中（Linux 上 /ETC
      是无效路径，拒绝无害）。
    """
    raw = str(value)
    if not raw:
        return None
    # NUL 字节在 POSIX 路径里非法，Ansible 传参也会在此截断；返回独立原因串
    # （不是「系统目录」），避免与系统目录分支混用。
    if "\x00" in raw:
        return "路径含 NUL 字节"
    normalized = _normalize_guard_path(raw)
    if not normalized.startswith("/"):
        return _RELATIVE_PATH_REASON
    folded = normalized.casefold()
    for prefix in _DENY_SYSTEM_PREFIXES_CASEFOLD:
        # "/" 只按精确命中处理，否则任何绝对路径都会被它前缀命中。
        if folded == prefix or (prefix != "/" and folded.startswith(prefix + "/")):
            return "系统目录"
    for blocked in _DENY_SYSTEM_SUBPATHS_CASEFOLD:
        if folded == blocked or folded.startswith(blocked + "/"):
            return "系统目录"
    return None


def _archive_remove_source(extra_vars: dict[str, object]) -> bool:
    """解析 ``remove_source`` 的 Ansible 布尔语义，判断是否会递归删除源。

    与 Ansible 的 bool 过滤器同一口径（含 y/t 简写）：否则 `-e remove_source=t`
    在这里被当成「不用删」直接放行，而 playbook 侧仍按 true 递归删除源。
    """
    remove_source = str(extra_vars.get("remove_source", "")).strip().lower()
    return remove_source in ("1", "true", "yes", "on", "y", "t")


def _validate_archive_remove_source(extra_vars: dict[str, object], src: str) -> int | None:
    """删除源时的路径安全校验；通过返回 None，否则返回应返回的退出码。"""
    from common.ansible_ops import validate_clean_args

    rejection = validate_clean_args(src or None, None, None)
    if rejection:
        return _reject(extra_vars, "remove_source=true 时源路径校验失败: {}".format(rejection))

    # 评审 H4：系统/顶层目录一律拒绝（即使给了 --yes），避免 "打包 /etc 再删掉"。
    # 先按原样拒绝 '..'，再归一化比对黑名单：rstrip("/") 处理不了结尾的 "."
    # （/etc/. 与 /etc 字面不等），会被当作普通目录放行。
    if not src.startswith("/") or ".." in src.split("/"):
        return _reject(extra_vars, "源路径必须是绝对路径且不含 '..': {}".format(src))
    normalized = _normalize_guard_path(src)
    # 系统根及其任意子路径：/etc/passwd、/usr/local/bin/x、/root/x、/boot/vmlinuz、
    # /var/spool/cron/root……与传输 guard 共用同一套判定（含危险子路径与大小写折叠）。
    # 双前导斜杠已在 _normalize_guard_path 折掉，两层（前缀/子路径与
    # DENY_EXACT_PATHS）共用 normalized，且两者都比对 casefold 后的结果。
    if _denied_transfer_path(normalized) is not None:
        return _reject(extra_vars, "拒绝删除系统目录: {}".format(src))
    if normalized.casefold() in _DENY_EXACT_PATHS_CASEFOLD:
        return _reject(extra_vars, "拒绝删除系统/顶层目录: {}".format(src))
    # 与 remote_config.yml 的 .ssh/.bashrc/.profile/.netrc/.my.cnf 黑名单对齐：
    # /home 在 clean 白名单里，但 /home/*/.ssh/authorized_keys 不能被删源。
    if _is_sensitive_path(src):
        return _reject(
            extra_vars, "禁止删除用户级敏感路径（.ssh/.bashrc/.profile/.netrc 等）: {}".format(src)
        )
    return None


def _confirm_archive_remove_source(
    extra_vars: dict[str, object], argv: Sequence[str], src: str
) -> int | None:
    """删除源的确认策略：--yes / 非 tty / tty 交互确认，写入最终 ``confirm``。"""
    if _has_yes(argv):
        extra_vars["confirm"] = "true"
        return None
    # 非交互环境与 clean 同口径：必须显式 --yes，绝不自动 confirm。
    if not sys.stdin.isatty():
        return _reject(
            extra_vars, "非交互环境下删除源必须显式 --yes（remove_source=true 会递归删除源）"
        )
    answer = input(
        "remove_source=true 将在打包后递归删除 {}；输入 YES 继续"
        "（playbook 会对每台主机再次确认）: ".format(src)
    )
    if answer.strip() != "YES":
        return _reject(extra_vars, "用户取消删除源（未输入 YES）")
    # 前置确认通过后不写 confirm=true：保留 playbook 内逐台 pause，
    # 与 clean 的交互行为一致（--yes 才跳过逐台确认）。
    extra_vars["confirm"] = "false"
    return None


def _reject_unsafe_paths(
    extra_vars: dict[str, object],
    fields: Sequence[tuple[str, str]],
    *,
    forbid_glob: bool = True,
) -> int | None:
    """传输类路径三级校验：相对路径（含 --yes 也拒）、敏感路径、系统目录拒绝名单。

    ``fields`` 为 ``(extra_vars 键, 报错标签)`` 列表；顺序与原 ``apply_transfer_guard``
    一致：先拦相对路径（无法确认落点），再判所有字段的敏感路径，最后统一判
    系统目录。空值表示可选字段未提供（如未传 transfer_dest），交给 playbook
    默认值/必填校验处理。

    ``forbid_glob`` 默认 True（fail-closed）：拒绝含通配符元字符的字段。
    ``community.general.archive`` 会原生 glob 展开 ``src``（``expand_paths``），
    ``/etc*``、``/u?r``、``/home/u/.ss*`` 等模式能绕过字面量路径校验；直接
    拒绝通配符而不是展开后校验。copy/fetch 的路径语义不属于 glob 展开面，
    调用方显式传 False 保持原行为。
    """
    for key, label in fields:
        value = str(extra_vars.get(key) or "")
        if value and not _normalize_guard_path(value).startswith("/"):
            return _reject(
                extra_vars,
                "{}必须是绝对路径，无法确认相对路径的落点: {}".format(label, value),
            )
    if forbid_glob:
        for key, label in fields:
            value = str(extra_vars.get(key) or "")
            if _has_glob_meta(value):
                return _reject(
                    extra_vars,
                    "{}不支持通配符（glob 展开会绕过路径校验）: {}".format(label, value),
                )
    for key, label in fields:
        value = str(extra_vars.get(key) or "")
        if _is_sensitive_path(value):
            return _reject(extra_vars, "{}涉及敏感文件/目录: {}".format(label, value))
    # 系统目录与 --yes 无关：--yes 只解锁广播目标，不能解锁系统目录。
    for key, label in fields:
        value = str(extra_vars.get(key) or "")
        if _denied_transfer_path(value):
            return _reject(extra_vars, "{}命中系统目录拒绝名单: {}".format(label, value))
    return None


def _is_archive_transfer_broadcast(transfer_to: str) -> bool:
    """``transfer_to`` 是否命中广播范围（空值表示不传输，不算广播）。"""
    return bool(transfer_to) and is_broadcast_target(transfer_to)


def _rollback_allow(extra_vars: dict[str, object], had_allow: bool, prior_allow: object) -> None:
    """回滚 ``_check_target_guard`` 写入的 ``_xhm_allow_broadcast`` 放行标记。

    拒绝路径不能残留放行标记；调用方预置过该键时必须还原为原值而非删除。
    """
    if had_allow:
        extra_vars["_xhm_allow_broadcast"] = prior_allow
    else:
        extra_vars.pop("_xhm_allow_broadcast", None)


def _validate_archive_transfer(
    extra_vars: dict[str, object], argv: Sequence[str], transfer_to: str
) -> int | None:
    """archive 传输相关校验；通过返回 None，否则返回应返回的退出码。

    判定顺序与原实现一致：先拦未确认的广播传输，再按
    ``transfer_dest``/``dest`` 顺序做路径三级校验，最后带 ``transfer_to``
    时按 fetch 的 ``src_path`` 同口径校验 ``src``（不删源也要拦，防止读出来外送）。

    带 ``transfer_to`` 时 ``src`` 额外拒绝任何 glob 元字符（``*?[]{}``）：
    ``community.general.archive`` 会原生展开 ``path`` 中的通配符（``expand_paths``），
    字面量校验会被 ``/etc*``、``/u?r``、``/home/u/.ss*`` 这类模式绕过，
    把敏感/系统路径打包外送。``dest``/``transfer_dest`` 不参与 archive 的
    glob 展开（分别是输出文件路径与 copy 目标目录），但同一路径校验入口按
    fail-closed 同口径拒绝 glob 元字符（路径含通配符本就无法确定确定的落点）。
    """
    if _is_archive_transfer_broadcast(transfer_to) and not _has_yes(argv):
        return _reject(
            extra_vars,
            "传输目标为广播范围（{!r}），必须显式传 --yes".format(transfer_to),
        )
    rc = _reject_unsafe_paths(
        extra_vars,
        (("transfer_dest", "传输目标路径"), ("dest", "归档输出路径")),
    )
    if rc is not None:
        return rc

    if transfer_to:
        # fetch 读不出来的系统/敏感路径不能经 archive + transfer_to 读出来外送；
        # src 的 glob 会被 archive 模块展开，必须直接拒绝（不做展开后校验）。
        rc = _reject_unsafe_paths(
            extra_vars,
            (("src", "带 transfer_to 时源路径（与 fetch 的 src_path 同口径）"),),
            forbid_glob=True,
        )
        if rc is not None:
            return rc
    return None


def apply_archive_guard(extra_vars: dict[str, object], argv: Sequence[str]) -> int | None:
    """archive 子命令的安全校验（评审 H4 / 后续遗留项）。

    ``remote_archive.yml`` 支持 ``remove_source=true``：打包成功后**递归删除源**。
    一旦请求删除源，就按 clean 的口径校验 src 路径，并强制确认：

    - ``--yes``：跳过逐台 ``pause``；
    - 非交互（cron/CI）且未显式 ``--yes``：拒绝执行并返回退出码 2
      （与 clean 一致，不再自动 confirm）；
    - 交互环境先做一次前置确认，输入非 ``YES`` 即取消并返回退出码 2；
      前置确认通过后仍写 ``confirm=false``，由 playbook 逐台 ``pause``
      （与 clean 的交互行为一致）。

    另外，目标为 ``all``/``*``/通配符/段首 ``~``（正则主机模式）时无论是否
    删除源都要求显式 ``--yes``。

    ``transfer_to`` / ``transfer_dest``（压缩后把包复制到目标主机）与 copy 的
    ``dest_host`` / ``dest_path`` 同口径：``transfer_to`` 广播必须显式
    ``--yes``；``transfer_dest`` 与压缩包落点 ``dest`` 命中用户级敏感路径
    或系统目录拒绝名单（含 ``/var/spool/cron``、``/var/spool/at``）一律拒绝，
    ``--yes`` 不解锁。

    带 ``transfer_to`` 时源文件内容会被读出并推到其他主机，因此 ``src`` 与
    fetch 的 ``src_path`` 同口径：命中用户级敏感路径或系统目录拒绝名单一律
    拒绝且 ``--yes`` 不解锁；不带 ``transfer_to`` 的纯本机归档保留原有行为
    （系统路径仍可打包）。

    Returns:
        None 表示继续执行，否则为应返回的退出码
    """
    deletes_source = _archive_remove_source(extra_vars)
    src = str(extra_vars.get("src") or "")
    # 后续任一路径/确认校验拒绝时，回滚 _check_target_guard 写入的放行标记：
    # 拒绝路径不能残留 _xhm_allow_broadcast。
    had_allow = "_xhm_allow_broadcast" in extra_vars
    prior_allow = extra_vars.get("_xhm_allow_broadcast")

    rc = _check_target_guard(extra_vars, argv, destructive=deletes_source)
    if rc is not None:
        _rollback_allow(extra_vars, had_allow, prior_allow)
        return rc

    transfer_to = str(extra_vars.get("transfer_to") or "").strip()
    transfer_broadcast = _is_archive_transfer_broadcast(transfer_to)
    rc = _validate_archive_transfer(extra_vars, argv, transfer_to)
    if rc is not None:
        _rollback_allow(extra_vars, had_allow, prior_allow)
        return rc

    if not deletes_source:
        if transfer_broadcast:
            extra_vars["_xhm_allow_broadcast"] = "true"
        return None

    rc = _validate_archive_remove_source(extra_vars, src)
    if rc is not None:
        _rollback_allow(extra_vars, had_allow, prior_allow)
        return rc
    rc = _confirm_archive_remove_source(extra_vars, argv, src)
    if rc is not None:
        _rollback_allow(extra_vars, had_allow, prior_allow)
        return rc
    if transfer_broadcast:
        extra_vars["_xhm_allow_broadcast"] = "true"
    return None


def apply_clean_guard(extra_vars: dict[str, object], argv: Sequence[str]) -> int | None:
    """clean 子命令的安全校验与确认策略（评审 P1-③ / P2-④ / 后续遗留项）。

    - 参数含 shell 元字符或指向 log：直接拒绝（playbook 侧已是 argv 传参，
      这里再拦一道，避免 playbook 被改回 shell 写法时重新暴露）；
    - ``clean_path`` 与 ``clean_dir`` 必须二选一：混用时 playbook 只按
      clean_path 推导 ``_clean_targets``，目录模式会被静默忽略，因此显式拒绝；
    - 删除目标命中 .ssh/.bashrc/.profile/.netrc 等用户级敏感路径：拒绝
      （白名单含 /home，但 /home/*/.ssh/authorized_keys 不能被删）；
    - 目标为 ``all`` / ``*`` / 通配符 / 段首 ``~``（正则主机模式）：
      必须显式 ``--yes``（交互环境同样要求）；
    - ``--yes``：跳过逐台 ``pause``；
    - 非交互（cron/CI）且未显式 ``--yes``：拒绝执行并返回退出码 2。
      旧实现对非交互环境自动按 ``--yes`` 处理，cron 里一条 ``clean all``
      就会无确认删除；破坏性操作必须由调用方显式表达意图。

    Returns:
        None 表示继续执行，否则为应返回的退出码
    """
    rc = _validate_clean_scope(extra_vars)
    if rc is not None:
        return rc
    return _confirm_clean_execution(extra_vars, argv)


def _clean_scope_combination_rejection(
    clean_path: str, clean_dir: str, clean_pattern: str, clean_age_days: object
) -> str | None:
    """clean 各目标参数组合的合法性校验；返回拒绝原因或 None。

    判断顺序与短路顺序即用户看到的报错优先级，不可调整。
    """
    if clean_path and clean_dir:
        return (
            "clean_path 与 clean_dir 只能二选一，不能混用（否则目录模式会被静默忽略）；"
            "目录模式请只写 clean_dir=... clean_pattern=..."
        )
    if not clean_path and not clean_dir:
        return "必须提供 clean_path 或 clean_dir（用法见 xhm remote --help）"
    if clean_pattern and not clean_dir:
        return "clean_pattern 只能配合 clean_dir 使用；按路径清理请把通配符写进 clean_path"
    if clean_age_days and not clean_dir:
        return "clean_age_days 只能配合 clean_dir 使用"
    return None


def _find_sensitive_clean_path(clean_path: str, clean_dir: str) -> str | None:
    """clean 将删除的路径中第一个命中用户级敏感路径的，没有则返回 None。"""
    for path in _clean_target_paths(clean_path, clean_dir):
        if _is_sensitive_path(path):
            return path
    return None


def _validate_clean_scope(extra_vars: dict[str, object]) -> int | None:
    """校验 clean 的目标组合、路径白名单与用户级敏感路径。

    对通配符模式额外做保守的展开风险校验（:func:`_glob_pattern_rejection`）：
    CLI 侧必须与 playbook 侧同样拒绝能展开到敏感 basename 或系统/顶层拒绝
    目录的模式（如 ``/home/u/.bash*``、``.bashr?``、``/etc*``），不能只校验
    字面量；playbook 侧还会在展开后逐项复核真实文件（双保险）。

    Returns:
        None 表示通过，否则为应返回的退出码
    """
    from common.ansible_ops import validate_clean_args

    clean_path = str(extra_vars.get("clean_path") or "").strip()
    clean_dir = str(extra_vars.get("clean_dir") or "").strip()
    clean_pattern = str(extra_vars.get("clean_pattern") or "").strip()

    rejection = _clean_scope_combination_rejection(
        clean_path, clean_dir, clean_pattern, extra_vars.get("clean_age_days")
    )
    if rejection:
        return _reject(extra_vars, rejection)

    rejection = validate_clean_args(clean_path or None, clean_dir or None, clean_pattern or None)
    if rejection:
        return _reject(extra_vars, rejection)

    # 与 copy/fetch、archive 删源共用同一套系统目录/危险子路径判定：
    # playbook 的白名单已能拦住，这里让 CLI 更早拒并给出明确报错。
    for path in _clean_target_paths(clean_path, clean_dir):
        reason = _denied_transfer_path(path)
        if reason == "系统目录":
            return _reject(extra_vars, "禁止删除系统目录: {}".format(path))
        if reason is not None:
            # 相对路径等无法确认落点的目标同样 fail-closed，并给出具体原因。
            return _reject(extra_vars, "禁止删除路径: {}（{}）".format(path, reason))

    sensitive_path = _find_sensitive_clean_path(clean_path, clean_dir)
    if sensitive_path is not None:
        return _reject(
            extra_vars,
            "禁止删除用户级敏感路径（.ssh/.bashrc/.profile/.netrc 等）: {}".format(sensitive_path),
        )

    # 通配符模式按展开风险拒绝：字面量通过不代表展开后的真实文件安全。
    for pattern in _clean_target_paths(clean_path, clean_dir):
        glob_reason = _glob_pattern_rejection(pattern)
        if glob_reason is not None:
            return _reject(
                extra_vars,
                "禁止删除可展开到敏感/系统路径的通配符模式: {}（{}）".format(pattern, glob_reason),
            )
    if clean_pattern:
        glob_reason = _glob_pattern_rejection(clean_pattern)
        if glob_reason is not None:
            return _reject(
                extra_vars,
                "禁止使用可匹配敏感/系统路径的通配符模式: {}（{}）".format(
                    clean_pattern, glob_reason
                ),
            )
    return None


def _confirm_clean_execution(extra_vars: dict[str, object], argv: Sequence[str]) -> int | None:
    """执行破坏性目标守卫并决定 confirm 取值（--yes / 交互确认）。"""
    rc = _check_target_guard(extra_vars, argv, destructive=True)
    if rc is not None:
        return rc

    skip_confirm = _has_yes(argv)
    if not skip_confirm and not sys.stdin.isatty():
        # 非交互环境没有人工确认环节，自动按 --yes 处理等于让 cron/CI
        # 静默执行破坏性清理（`clean all` 可能误删）；必须显式传 --yes。
        return _reject(
            extra_vars,
            "非交互环境禁止自动确认清理（破坏性操作）；如确需执行，请在命令中显式添加 --yes",
        )
    extra_vars["confirm"] = "true" if skip_confirm else "false"
    return None


def apply_transfer_guard(extra_vars: dict[str, object], argv: Sequence[str]) -> int | None:
    """copy/fetch 子命令的安全校验（传输类操作的确认与敏感路径）。

    copy/fetch 的 extra_vars 没有 ``target``（copy 用 ``src_host``/``dest_host``，
    fetch 用 ``src_host`` + ``dest=local``），直接复用 :func:`_check_target_guard`
    会因为缺少 ``target`` 100% 误拒，因此按传输方向单独校验：

    - ``src_host`` / ``dest_host`` 中存在且非空的值命中 ``all`` / ``*`` /
      通配符 / 段首 ``~``（正则主机模式）时，必须显式 ``--yes``：copy 一次
      广播写全机、fetch 一次广播读全机，都属于「显式表达意图」的范围
      （``local`` 为控制机，不算广播）；
    - ``src_path`` / ``dest_path`` 命中 .ssh/.bashrc/.profile/.netrc 等用户级
      敏感路径一律拒绝：写入敏感位置与把敏感文件搬走同样危险。

    Returns:
        None 表示继续执行，否则为应返回的退出码
    """
    has_yes = _has_yes(argv)
    broadcast_confirmed = False
    for key, direction in (("src_host", "源"), ("dest_host", "目的")):
        value = str(extra_vars.get(key) or "").strip()
        if value and is_broadcast_target(value):
            if not has_yes:
                return _reject(
                    extra_vars,
                    "{}目标为广播范围（{!r}），必须显式传 --yes".format(direction, value),
                )
            broadcast_confirmed = True
    rc = _reject_unsafe_paths(
        extra_vars,
        (("src_path", "源路径"), ("dest_path", "目标路径")),
        forbid_glob=False,
    )
    if rc is not None:
        return rc
    if broadcast_confirmed:
        # 显式 --yes 已确认广播主机：写放行标记供 playbook 侧第二道闸使用。
        extra_vars["_xhm_allow_broadcast"] = "true"
    return None


register_remote_op(
    "cmd",
    "command",
    min_args=2,
    build_extra_vars=_build_cmd,
    usage_args="<target> <shell 命令...>",
    description="执行任意命令",
    guard=apply_broadcast_target_guard,
    # --yes 是远程命令载荷的一部分（`remote cmd host echo --yes`），不能剥离；
    # 广播目标确认仍从原始 argv 识别（见 apply_broadcast_target_guard）。
    strips_own_flags=False,
)
register_remote_op(
    "cfg",
    "config",
    min_args=2,
    build_extra_vars=_build_cfg,
    usage_args="<target> <config_path> <k=v...>",
    allow_kv_extras=True,
    # 显式白名单：只放行 remote_config.yml 消费的业务配置参数；target/config_path
    # 是位置参数，_cfg_allow_re/_mode/config_allow_prefixes 等内部安全变量一律拒绝。
    allowed_kv_keys=(
        "config_line",
        "config_block",
        "config_regexp",
        "config_mode",
        "config_marker",
        "config_backup",
    ),
    description="改配置行/块",
    guard=apply_broadcast_target_guard,
    # 同 cmd：--yes 不剥离（目标之前的选项区仍会剥离，见 _split_payload）。
    strips_own_flags=False,
)
register_remote_op(
    "copy",
    "copy",
    min_args=4,
    build_extra_vars=_build_copy,
    usage_args="<src_host> <src_path> <dest_host> <dest_path>",
    description="控制机/主机间复制",
    guard=apply_transfer_guard,
)
register_remote_op(
    "fetch",
    "fetch",
    min_args=3,
    build_extra_vars=_build_fetch,
    usage_args="<src_host> <src_path> <dest_path>",
    description="远端→控制机",
    guard=apply_transfer_guard,
)
register_remote_op(
    "clean",
    "clean",
    min_args=1,
    build_extra_vars=_build_clean,
    usage_args="<target> [clean_path] [k=v...]",
    allow_kv_extras=True,
    # 显式白名单：目录模式参数 + 确认参数；clean_path 走位置参数，
    # _clean_deny_exact/_allow_re/clean_allow_prefixes 等内部安全变量一律拒绝。
    allowed_kv_keys=(
        "clean_dir",
        "clean_pattern",
        "clean_age_days",
        "confirm",
    ),
    description="清理路径（clean_dir=... 目录模式）",
    guard=apply_clean_guard,
)
register_remote_op(
    "archive",
    "archive",
    min_args=3,
    build_extra_vars=_build_archive,
    usage_args="<target> <src> <dest> [k=v...] [--yes]",
    allow_kv_extras=True,
    # 显式白名单：压缩/删源/传输业务参数 + 确认参数；src/dest 走位置参数，
    # _src_norm/_src_key/_dest_key/_sensitive_path_re 等内部安全变量一律拒绝。
    allowed_kv_keys=(
        "format",
        "remove_source",
        "confirm",
        "transfer_to",
        "transfer_dest",
    ),
    description="打包归档",
    guard=apply_archive_guard,
)
