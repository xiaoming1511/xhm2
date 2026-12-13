#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ssh_utils.py - SSH/SCP 操作工具

提供 SSH 远程命令执行、SCP 文件传输等功能。

安全约定：``ssh``/``scp`` 的 argv 里**以 ``-`` 开头的元素会被 OpenSSH 当场
解析成命令行选项**（例如 ``-oProxyCommand=...``）。host 来自 inventory、user
来自 framework.yaml，二者任一为空或以 ``-`` 开头时就可能拼出这样的元素，
因此 ``validate_ssh_target`` 在拼 argv 前统一拒绝确定非法的目标。这是**防
配置错误**的加固（纵深防御），不是已确认的可远程利用漏洞。
"""

from __future__ import annotations

import os
import re
import shlex

from common.exceptions import SSHConnectionError
from common.framework_config import get_ssh_user
from common.utils import run_command, safe_print

# 默认 SSH 用户
DEFAULT_USER = get_ssh_user()
# OCR 批次二十八：DEFAULT_USER 现由 _resolve_user 真实消费（原来只写不读，
# refresh_runtime_config 是空操作）。外部模块如需跟随配置刷新，应访问
# ``ssh_utils.DEFAULT_USER`` 属性——``from ... import DEFAULT_USER`` 拿到的
# 是导入时刻的快照，刷新不会传播。

# OpenSSH >= 7.6 才支持 StrictHostKeyChecking=accept-new（安全评审 M1）
_SSH_ACCEPT_NEW: bool | None = None

# ControlPath 默认收敛到用户级目录（评审 M1/M6：避免 /tmp 可预测全局路径）
DEFAULT_CONTROL_PATH = os.path.join("~", ".ssh", "controlmasters", "xhm_%h_%p_%r")


def _ssh_supports_accept_new() -> bool:
    """检测本机 OpenSSH 是否支持 accept-new（>= 7.6），结果模块级缓存。

    旧版本（如 CentOS 7 自带 OpenSSH 7.4）不支持 accept-new，评审 P1-5 决策：
    不再静默降级为 no（存在中间人风险），而是升级为严格校验（yes）——
    连接前须预置 known_hosts（``ssh-keyscan -H <host> >> ~/.ssh/known_hosts``，
    对应运维待办 O-4，见 ``docs/DEPLOY_CHECKLIST.md``），否则该类主机连接会被拒绝。

    Returns:
        True 表示支持 accept-new
    """
    global _SSH_ACCEPT_NEW
    if _SSH_ACCEPT_NEW is None:
        _ok, out, err = run_command(["ssh", "-V"], timeout=10)
        text = "{} {}".format(out, err)
        # 兼容 "OpenSSH_8.9p1" 与 Windows "OpenSSH_for_Windows_8.1p1" 格式
        m = re.search(r"OpenSSH(?:_[A-Za-z]+)*_(\d+)\.(\d+)", text)
        if not m:
            # OCR 批次二十六：区分「探测失败」与「版本过旧」。ssh 缺失/异常时
            # 原实现也提示「版本低于 7.6，请运行 ssh-keyscan」，误导运维排查方向。
            safe_print(
                "[!] 无法探测本机 OpenSSH 版本（ssh 不可用或输出异常？），"
                "将按严格校验（yes）处理，请确认本机 ssh 可用"
            )
            _SSH_ACCEPT_NEW = False
        else:
            _SSH_ACCEPT_NEW = (int(m.group(1)), int(m.group(2))) >= (7, 6)
            if not _SSH_ACCEPT_NEW:
                safe_print(
                    "[!] SSH 版本低于 7.6（不支持 StrictHostKeyChecking=accept-new），"
                    "已启用严格校验（yes）。请先预置 known_hosts："
                    "ssh-keyscan -H <host> >> ~/.ssh/known_hosts"
                    "（运维待办 O-4，见 docs/DEPLOY_CHECKLIST.md）"
                )
    return _SSH_ACCEPT_NEW


_SCP_SFTP: bool | None = None


def _scp_uses_sftp() -> bool:
    """本机 scp 是否默认走 SFTP 协议（OpenSSH >= 9.0），结果模块级缓存。

    OCR 批次七：SFTP 模式下远程路径**原样**传递，shlex.quote 的引号会成为
    文件名字面量；legacy scp 的远程侧才由 shell 解析、需要引号。
    """
    global _SCP_SFTP
    if _SCP_SFTP is None:
        _ok, out, err = run_command(["ssh", "-V"], timeout=10)
        text = "{} {}".format(out, err)
        m = re.search(r"OpenSSH(?:_[A-Za-z]+)*_(\d+)\.(\d+)", text)
        _SCP_SFTP = (int(m.group(1)), int(m.group(2))) >= (9, 0) if m else False
    return _SCP_SFTP


def _host_key_checking_mode() -> str:
    """返回默认主机密钥校验模式（评审 P1-5 严格策略）。

    - 支持 accept-new：使用 accept-new；
    - 低版本：返回 ``yes``（严格校验，拒绝未知主机），不再降级 no。
    """
    return "accept-new" if _ssh_supports_accept_new() else "yes"


def build_rsync_ssh_e_option(connect_timeout: int = 5) -> str:
    """构造 rsync ``-e`` 使用的 ssh 选项串（统一复用主机密钥校验模式）。

    评审 P0-2：此前 parallel_utils 硬编码 ``StrictHostKeyChecking=no`` 与 M1 加固矛盾，
    所有 rsync 通道必须走本函数，保证与 ansible.cfg / ssh_utils 的校验口径一致。

    性能优化：附带 ControlMaster 复用，使多文件/多轮 rsync 共享同一条 SSH 连接
    （与 build_ssh_command 使用同一 ControlPath），避免「每个文件每台主机各握手一次」；
    ControlPath 目录不可用时自动省略该段，行为退回原样。

    Args:
        connect_timeout: ssh ConnectTimeout 秒数

    Returns:
        形如 ``ssh -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new``
    """
    opt = "ssh -o BatchMode=yes -o ConnectTimeout={} -o StrictHostKeyChecking={}".format(
        connect_timeout, _host_key_checking_mode()
    )
    resolved_control = os.path.expanduser(DEFAULT_CONTROL_PATH)
    # OCR 批次二十八：目录创建失败时带出原因（原实现静默降级，连接复用
    # 失效退回逐文件握手且无任何诊断）
    control_error = _ensure_control_dir(resolved_control)
    if control_error is None:
        opt += (" -o ControlMaster=auto -o ControlPersist=300s -o ControlPath={}").format(
            shlex.quote(resolved_control)
        )
    else:
        safe_print("[i] ControlPath 目录不可用（{}），rsync 退回逐连接握手".format(control_error))
    return opt


def _ensure_control_dir(control_path: str) -> str | None:
    """确保 ControlPath 的目录存在且权限 700（ssh 不自动创建目录）。

    Args:
        control_path: 展开后的 ControlPath（可含 %h/%p/%r 通配符，但目录部分不可含）

    Returns:
        None 表示目录可用；否则返回失败原因字符串
        （OCR 批次二十八：原先吞掉全部 OSError 只返回 False，目录属主
        非当前用户/只读挂载等场景调用方拿不到任何诊断信息）
        调用方应禁用 ControlMaster，避免 ssh 因目录缺失报错
    """
    parent = os.path.dirname(control_path)
    if not parent or "%" in parent:
        return "ControlPath 无目录部分或含通配符"
    try:
        os.makedirs(parent, exist_ok=True)
        os.chmod(parent, 0o700)
        return None
    except OSError as exc:
        return str(exc)


def control_master_options(
    control_path: str = DEFAULT_CONTROL_PATH, *, quiet: bool = False
) -> list[str]:
    """返回 ControlMaster 连接复用所需的 ``-o`` 参数串。

    评审 P2-5：``ssh`` 与 ``scp`` 两条通道必须共用同一套 ``ControlPath``，
    否则 rsync/scp 会各开各的连接 —— 推送 N 个文件要 2N 次完整握手
    （``mkdir -p`` 一次 + scp 一次），而 ssh 侧明明已经建好了 master。

    Args:
        control_path: ControlPath 模板（默认收敛到 ~/.ssh/controlmasters）
        quiet: 目录不可用时不打印提示（批量推送时避免刷屏）

    Returns:
        ``["-o", "ControlMaster=auto", ...]``；目录不可用时返回空列表
    """
    resolved = os.path.expanduser(control_path)
    # OCR 批次二十八：失败原因透传到提示里（quiet=True 时仍不打印）
    control_error = _ensure_control_dir(resolved)
    if control_error is not None:
        if not quiet:
            safe_print(
                "[i] 无法创建 ControlPath 目录（{}），本次连接禁用连接复用".format(control_error)
            )
        return []
    return [
        "-o",
        "ControlMaster=auto",
        "-o",
        "ControlPersist=300s",
        "-o",
        "ControlPath={}".format(resolved),
    ]


def refresh_runtime_config() -> None:
    """Refresh cached SSH defaults after config reload."""
    global DEFAULT_USER
    DEFAULT_USER = get_ssh_user()


def _resolve_user(user: str | None) -> str:
    """Return the effective SSH user for one operation.

    OCR 批次二十八：优先使用模块级 DEFAULT_USER（refresh_runtime_config
    刷新后对本模块立即生效），为空时回退实时读取。
    """
    return user or DEFAULT_USER or get_ssh_user()


def _host_key_checking_mode_for(strict_host_key_checking: bool | None) -> str:
    """计算 StrictHostKeyChecking 模式：None 自动、True 严格、False 关闭。"""
    if strict_host_key_checking is None:
        return _host_key_checking_mode()
    return "yes" if strict_host_key_checking else "no"


def _has_space_or_control(value: str) -> bool:
    """判断字符串是否含空白或控制字符（< 0x20、0x7f）。

    中文/下划线别名等非 ASCII 可见字符不受影响。
    """
    return any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in value)


def _require_target_str(value: object, label: str) -> str:
    """校验目标参数必须是 ``str``，否则按失败契约抛 ``SSHConnectionError``。

    目标值来自 inventory/``framework.yaml``/命令行，静默 ``str()`` 强转会让
    ``123`` 这类非法配置被当成合法主机名接受（``str(123) == "123"``），比显式
    报错更危险。调用方 ``run_remote_command`` / ``run_scp_command`` 只捕获
    ``SSHConnectionError`` 并转成失败元组，因此这里沿用同一异常类型。

    Args:
        value: 待校验的原始值
        label: 值的中文名称，用于拼接错误消息

    Returns:
        原值（类型已收窄为 ``str``）

    Raises:
        SSHConnectionError: ``value`` 不是 ``str``；消息带上非法值的 repr 与类型名
    """
    if not isinstance(value, str):
        raise SSHConnectionError(
            "{}必须为字符串，收到非法值: {!r}（类型 {}）".format(label, value, type(value).__name__)
        )
    return value


def validate_ssh_target(host: str, user: str) -> None:
    """拒绝会被 OpenSSH 当选项解析、或无法构成合法目标的 host/user。

    OpenSSH 把 argv 中**以 ``-`` 开头的元素**当作选项解析：user 解析为空串时
    ``host`` 会单独成为一个 argv 元素，user 本身以 ``-`` 开头时拼出的
    ``<user>@<host>`` 也以 ``-`` 开头。二者都可能把 inventory/framework.yaml
    里的配置值变成 ``-oProxyCommand=...`` 这类选项，属于参数注入形态。

    本函数只拒绝**确定非法**的值（空、选项形态、含 ``@`` 等），不收紧主机名
    字符集，避免打断现网的 IP、IPv6、方括号 IPv6、中文/下划线别名。

    Args:
        host: 目标主机（inventory 提供）
        user: 已解析的 SSH 用户；空串表示让 OpenSSH 使用当前用户，跳过用户校验

    Raises:
        SSHConnectionError: host/user 非法；消息为中文并带上非法值
    """
    host = _require_target_str(host, "SSH 目标主机")
    if not host.strip():
        raise SSHConnectionError("SSH 目标主机为空或只含空白: {!r}".format(host))
    if host.startswith("-"):
        raise SSHConnectionError(
            "SSH 目标主机不允许以 '-' 开头（会被 OpenSSH 当作选项解析）: {!r}".format(host)
        )
    if "@" in host:
        raise SSHConnectionError("SSH 目标主机不允许包含 '@': {!r}".format(host))
    if _has_space_or_control(host):
        raise SSHConnectionError("SSH 目标主机含空白或控制字符: {!r}".format(host))

    if not user:
        # 合法：OpenSSH 回退到当前用户，argv 里只有 host（host 已单独校验）。
        # 注意 None/0 等 falsy 非 str 值也走这里，保持既有回退语义。
        return
    user = _require_target_str(user, "SSH 用户名")
    if user.startswith("-"):
        raise SSHConnectionError(
            "SSH 用户名不允许以 '-' 开头（会被 OpenSSH 当作选项解析）: {!r}".format(user)
        )
    if "@" in user:
        raise SSHConnectionError("SSH 用户名不允许包含 '@': {!r}".format(user))
    if ":" in user:
        raise SSHConnectionError("SSH 用户名不允许包含 ':': {!r}".format(user))
    if "/" in user:
        raise SSHConnectionError("SSH 用户名不允许包含 '/': {!r}".format(user))
    if _has_space_or_control(user):
        raise SSHConnectionError("SSH 用户名含空白或控制字符: {!r}".format(user))


# PR #95 引入的私有名保留为别名：既有测试与内部/外部调用无需改动。
_validate_ssh_target = validate_ssh_target


def build_ssh_command(
    host: str,
    command: str,
    user: str | None = None,
    *,
    connect_timeout: int = 10,
    batch_mode: bool = True,
    strict_host_key_checking: bool | None = None,
    quiet: bool = False,
    control_master: bool = True,
    control_path: str = DEFAULT_CONTROL_PATH,
) -> list[str]:
    """构建 SSH 远程命令列表

    Args:
        host: 目标主机
        command: 要执行的命令
        user: SSH 用户名
        connect_timeout: 连接超时（秒）
        batch_mode: 是否使用批处理模式
        strict_host_key_checking: None=自动（accept-new；低版本 OpenSSH
            回退 yes 严格校验，OCR 批次二十六：原注释误写为「回退 no」，
            与 _host_key_checking_mode 实际的严格策略不符）；
            True=yes（严格校验）；False=no（显式关闭，不推荐）
        quiet: 是否静默模式
        control_master: 是否启用连接复用
        control_path: ControlMaster socket 路径模板（默认收敛到 ~/.ssh/controlmasters）

    Raises:
        SSHConnectionError: host/user 非法（以 ``-`` 开头、含空白/控制字符等）。
            直接调用方（如 ``parallel_utils``）传入非法值属于配置错误，应显式失败。
    """
    user = _resolve_user(user)
    validate_ssh_target(host, user)
    cmd = ["ssh"]
    if quiet:
        cmd.append("-q")
    cmd.extend(["-o", "ConnectTimeout={}".format(connect_timeout)])
    cmd.extend(["-o", "BatchMode={}".format("yes" if batch_mode else "no")])
    cmd.extend(
        [
            "-o",
            "StrictHostKeyChecking={}".format(
                _host_key_checking_mode_for(strict_host_key_checking)
            ),
        ]
    )
    if control_master:
        cmd.extend(control_master_options(control_path))

    cmd.append("{}@{}".format(user, host) if user else host)
    cmd.append(command)
    return cmd


def run_remote_command(
    host: str,
    command: str,
    user: str | None = None,
    timeout: int = 60,
    stdin_data: str | None = None,
) -> tuple[bool, str]:
    """执行 SSH 远程命令并获取输出

    Args:
        stdin_data: 需要写入远端命令 stdin 的内容（评审 L8：口令等敏感数据
            走管道，不进 argv，远端 ``ps`` 看不到）。
    """
    user = _resolve_user(user)
    try:
        ssh_cmd = build_ssh_command(host, command, user=user)
    except SSHConnectionError as exc:
        # 保持 (bool, str) 契约：非法目标视为失败，且不启动子进程
        return False, str(exc)
    ok, out, err = run_command(ssh_cmd, timeout=timeout, stdin_data=stdin_data)
    if not ok and os.environ.get("XHM_DEBUG"):
        safe_print(
            "[DEBUG] SSH 失败 host={}, user={}, stderr={}, stdout={}".format(
                host, user, err, out[:200]
            )
        )
    return ok, out if ok else (err or out)


def run_scp_command(
    local_path: str,
    remote_path: str,
    *,
    host: str | None = None,
    user: str | None = None,
    timeout: int = 60,
    recursive: bool = False,
    preserve_perms: bool = False,
) -> tuple[bool, str, str]:
    """执行 SCP 文件拷贝。

    Args:
        preserve_perms: 若为 True，添加 -p 参数保留源文件权限和时间戳
    """
    user = _resolve_user(user)
    remote_target = remote_path
    if host:
        try:
            validate_ssh_target(host, user)
        except SSHConnectionError as exc:
            # 保持 (bool, str, str) 契约：非法目标视为失败，且不启动子进程
            return False, "", str(exc)
        # 评审 H7：legacy scp 协议下远程侧路径由**远程 shell** 解析，必须加
        # 引号，否则路径中的空格/`;`/`$()` 会在目标主机被拆分或执行。
        # OCR 批次七：OpenSSH >= 9.0 默认走 SFTP 子系统，路径**原样**传给
        # SFTP 服务器——引号会被当成文件名字面量，拷贝出错误命名或失败。
        # 按本机 OpenSSH 版本决定是否 quote。
        quoted_path = shlex.quote(remote_path) if not _scp_uses_sftp() else remote_path
        remote_target = "{}@{}:{}".format(user, host, quoted_path)
    cmd = ["scp"]
    if recursive:
        cmd.append("-r")
    if preserve_perms:
        cmd.append("-p")
    # 主机密钥校验默认 accept-new（低版本回退 no），评审 M1
    cmd.extend(["-o", "BatchMode=yes"])
    cmd.extend(["-o", "StrictHostKeyChecking={}".format(_host_key_checking_mode())])
    if host:
        # 评审 P2-5：与 build_ssh_command 共用同一 ControlPath，复用已建立的
        # master 连接。否则每次推送都是「mkdir 一次握手 + scp 再一次」，
        # 批量推 N 个文件就是 2N 次完整 SSH 握手。
        cmd.extend(control_master_options(quiet=True))
    cmd.extend([local_path, remote_target])
    return run_command(cmd, timeout=timeout)


def shell_quote(s: str) -> str:
    """对字符串进行 Shell 转义"""
    return shlex.quote(str(s))


def cmd_to_str(cmd: list[str]) -> str:
    """将命令列表转换为转义后的单行 Shell 字符串"""
    return " ".join(shell_quote(x) for x in cmd)


# 配置热更新钩子登记（见 common/runtime_refresh.py）：reload_config() 只遍历
# 登记表，不再由 framework_config 写死模块名——新增带快照的模块在自己的文件
# 里加这一行即可，底层文件无需再改。
from common.runtime_refresh import register_refresh_hook  # noqa: E402

register_refresh_hook("common.ssh_utils", refresh_runtime_config)
