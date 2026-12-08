#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
模块功能：在 Redis 节点上执行「本机 rediscli」查询与删除系统参数缓存。

功能点：
1. 通过 SSH 到目标节点，在节点内部用登录 shell 执行 ``rediscli`` 操作缓存键。
2. 预读（GET）→ 删除（DEL）→ 轮询等待应用把值重新加载回缓存。
3. ``--debug``：只读分层自检（本机/环境/落点/键值），不删任何键。

为什么不拼 ``-h -p -a``（2026-11-27 重写要点）：
    生产节点（10.108.232.189 / .197）上登录后直接输入 ``rediscli`` 就能进入实例，
    连接参数与口令由节点本机的 PATH、wrapper 或环境变量决定。此前脚本自己拼
    ``-h <ip> -p 7006 -a <口令>``，等于拿控制机解密出来的口令去试探节点，
    口令一旦与实例不一致就报 ``WRONGPASS``，与「节点本机可用」的事实相矛盾。
    重写后不再传连接参数，也不再读取 ``XHM_REDIS_ENC_PASS`` 解密口令；
    只有显式要求认证（``--with-auth``）时才注入 ``REDISCLI_AUTH``。

用法：
    python3 del_redis.py <cache_key> [ip_num|3|all] [--yes] [--with-auth]
    python3 del_redis.py --debug [--host 10.108.232.189] [--with-auth]

安全约定：
- 命令体经 stdin 交给远端 ``sh -s``（旧版 ssh_utils 无 ``stdin_data`` 形参时
  自动降级为带引号定界符的 heredoc），口令不进本机 argv；
- 默认不注入口令，因此不存在「口令进日志/进程表」的问题；
- ``--with-auth`` 时的口令同样只走 ``REDISCLI_AUTH``，日志只打印长度。
"""

from __future__ import annotations

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

# 仓库根自举（必须早于 common/modules 的任何导入）：
# 生产控制机的 PYTHONPATH 里可能仍留着旧部署路径（如 /projects/xhm），
# 它会在 sys.path 里排在 /projects/xhm2 之前，导致本脚本导入**另一份**
# common/modules —— 症状是 `cannot import name 'CLI_EXTRA_ARGS' from
# 'modules.tools.config' (/projects/xhm/modules/tools/config.py)`，或者
# 明明换了新代码却仍跑出旧行为（旧 ssh_utils 没有 stdin_data 等）。
# 这里把本文件所在仓库根提到 sys.path[0]，保证「自己的代码用自己的模块」。
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT in sys.path:
    sys.path.remove(_REPO_ROOT)
sys.path.insert(0, _REPO_ROOT)

from common.config import DEFAULT_REMOTE_USER  # noqa: E402  (sys.path 就绪后再导入)
from common.exceptions import ValidationError, XhmError  # noqa: E402
from common.inventory_utils import get_raw_inventory, is_valid_ip  # noqa: E402
from common.secret_tool import (  # noqa: E402
    DEFAULT_SECRET_TOOL_TIMEOUT,
    STAGE_EMPTY,
    STAGE_RUN_FAILED,
    check_decrypt_tool,
    invoke_decrypt_tool,
)
from common.ssh_utils import run_remote_command, shell_quote  # noqa: E402
from common.utils import run_command, safe_main, safe_print  # noqa: E402


def _assert_local_modules() -> None:
    """确认导入的是本仓库的 common/modules，而不是别的部署副本。

    混装（本目录脚本 + 旧部署的 common）会让故障现象完全错位：报的错来自
    旧代码，改了半天新代码却不生效。这里把实际导入路径打出来，一眼定位。

    Raises:
        XhmError: 有模块来自本仓库之外
    """
    import common.config as _common_config
    import modules.tools.config as _tools_config

    for mod in (_common_config, _tools_config):
        path = os.path.abspath(getattr(mod, "__file__", "") or "")
        if not path.startswith(_REPO_ROOT + os.sep):
            raise XhmError(
                "导入到了别的项目副本：{0}\n"
                "  当前脚本属于 {1}\n"
                "  通常是 PYTHONPATH 里残留旧部署（如 /projects/xhm）抢在前面。\n"
                "  处理：unset PYTHONPATH 后重跑，或 export PYTHONPATH={1}".format(path, _REPO_ROOT)
            )


def __getattr__(name: str) -> Any:
    """惰性导出 Redis 业务常量（兼容脚本模式，评审 P2-14）。

    Redis 业务常量集中在 framework.yaml 的 ``redis`` 节（modules.tools.config
    读取）；模块级常量改为经本函数按需导入，保持外部 ``del_redis.X`` 访问与
    测试引用不变。

    Args:
        name: 属性名（如 IP_MAP）

    Returns:
        对应配置值

    Raises:
        AttributeError: 未知属性
    """
    # 双下划线属性（__warningregistry__、__all__ 等）由模块/导入系统自行处理，
    # 绝不能触发业务配置导入：unittest.assertWarns / pytest 在遍历 sys.modules
    # 时会对每个模块 getattr(v, "__warningregistry__")，这里若顺手 import
    # modules.tools.config，会在遍历过程中修改 sys.modules 并抛
    # RuntimeError: dictionary changed size during iteration。
    if name.startswith("__") and name.endswith("__"):
        raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))

    from modules.tools.config import (
        DECRYPT_TOOL,
        DEFAULT_IP_NUM,
        DEFAULT_REDIS_CLI_PATH,
        DEFAULT_REDIS_PORT,
        IP_LABELS,
        IP_MAP,
        KEY_PREFIX,
        RELOAD_MAX_RETRIES,
        RELOAD_WAIT_SEC,
    )

    _exports = {
        "_DECRYPT_TOOL": DECRYPT_TOOL,
        "_REDIS_KEY_PREFIX": KEY_PREFIX,
        "IP_MAP": IP_MAP,
        "IP_LABELS": IP_LABELS,
        "_DEFAULT_REDIS_PORT": DEFAULT_REDIS_PORT,
        "_DEFAULT_REDIS_CLI_PATH": DEFAULT_REDIS_CLI_PATH,
        "_RELOAD_WAIT_SEC": RELOAD_WAIT_SEC,
        "_RELOAD_MAX_RETRIES": RELOAD_MAX_RETRIES,
        "_DEFAULT_IP_NUM": DEFAULT_IP_NUM,
    }
    if name in _exports:
        return _exports[name]
    raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))


# ==================== 身份 / 退出码标记 ====================

#: 远端身份回显前缀：让每条命令都能自证「在哪台机、用哪个用户执行」
_IDENTITY_TAG = "__XHM_AT__"
_IDENTITY_ECHO = 'echo "{0} $(hostname) $(id -un)"'.format(_IDENTITY_TAG)
#: 退出码回显前缀：旧版 run_remote_command 在命令失败时只回 stderr，
#: stdout 里的身份行会被整段丢弃。让脚本最后 echo 一次退出码，整体退出码
#: 就恒为 0，stdout 才留得住；真实成败由这一行还原。
_RC_TAG = "__XHM_RC__"
_RC_ECHO = 'echo "{0} $?"'.format(_RC_TAG)


def _parse_probe(output: str) -> tuple[str, str, int | None]:
    """从探测输出里摘出身份行与退出码行，返回剩余正文。

    Args:
        output: 远端命令的完整输出

    Returns:
        (身份描述, 去除标记行后的正文, 命令真实退出码)；标记缺失时为空串/None。
    """
    identity = ""
    rc = None
    body = []
    for line in str(output).splitlines():
        if line.startswith(_IDENTITY_TAG):
            parts = line[len(_IDENTITY_TAG) :].split()
            host = parts[0] if parts else "?"
            user = parts[1] if len(parts) > 1 else "?"
            identity = "HOST={0} USER={1}".format(host, user)
            continue
        if line.startswith(_RC_TAG):
            raw = line[len(_RC_TAG) :].strip()
            rc = int(raw) if raw.isdigit() else None
            continue
        body.append(line)
    return identity, "\n".join(body), rc


# ==================== 口令（仅 --with-auth 使用） ====================


def _log_password_source(ip_num: str, source: str, password: str) -> None:
    """打印口令来源与长度（不打印明文/指纹），用于认证失败时自查。

    评审 P3-9：原实现还打印 ``sha256[:8]``。口令的哈希前缀是一个可离线验证
    的 oracle —— 拿到日志的人可以用字典逐个比对，把「8 位十六进制」变成
    「口令是否正确」的判定器。长度足以排查「是否取到空口令/是否被截断」，
    又不足以缩小搜索空间。

    Args:
        ip_num: 节点编号（空串表示未绑定节点）
        source: 取值来源（如环境变量名）
        password: 实际使用的明文口令
    """
    node = ip_num or "-"
    safe_print("[i] 节点 {0} 口令来源: {1} 长度={2}".format(node, source, len(password)))


def _env_value(ip_num: str, base_name: str) -> tuple[str, str]:
    """按「节点优先、全局兜底」读取环境变量。

    Args:
        ip_num: 节点编号，非空时先查 ``<base_name>_<ip_num>``
        base_name: 基础变量名

    Returns:
        (值, 命中的变量名)；未命中时值为空串。
    """
    candidates = []
    if ip_num:
        candidates.append("{0}_{1}".format(base_name, ip_num))
    candidates.append(base_name)
    for key in candidates:
        value = os.environ.get(key, "")
        if value:
            return value, key
    return "", ""


def get_password(ip_num: str = "") -> str:
    """获取指定节点的 Redis 密码（仅在 ``--with-auth`` 时调用）。

    优先级：
      1. ``XHM_REDIS_PASSWORD_<ip_num>`` / ``XHM_REDIS_PASSWORD``（明文）
      2. ``XHM_REDIS_ENC_PASS_<ip_num>`` / ``XHM_REDIS_ENC_PASS``（密文，
         经 framework.yaml ``redis.decrypt_tool`` 解密）

    Args:
        ip_num: 节点编号（"1"/"2"...），用于优先匹配按节点设置的口令

    Returns:
        明文密码。

    Raises:
        XhmError: 环境变量未设置、解密工具执行失败或输出为空。
    """
    plain, plain_key = _env_value(ip_num, "XHM_REDIS_PASSWORD")
    if plain:
        _log_password_source(ip_num, plain_key + "（明文）", plain)
        return plain

    cipher, cipher_key = _env_value(ip_num, "XHM_REDIS_ENC_PASS")
    if not cipher:
        raise XhmError(
            "已指定 --with-auth，但未获取到 Redis 密码：请导出 "
            "XHM_REDIS_PASSWORD=<明文> 或 XHM_REDIS_ENC_PASS=<密文>；"
            "按节点覆盖可加后缀 _1 / _2。"
        )

    from modules.tools.config import DECRYPT_TOOL as _DECRYPT_TOOL

    # 工具调用协议（argv/stdin、超时、空输出拦截）与 ClickHouse 口令共用
    # common/secret_tool.py，两个模块不再各写一份。
    tool_error = check_decrypt_tool(_DECRYPT_TOOL)
    if tool_error == "not_found":
        raise XhmError("解密工具不存在", detail=str(_DECRYPT_TOOL))
    if tool_error is not None:
        raise XhmError("解密工具不可用或不可执行", detail=str(_DECRYPT_TOOL))
    outcome = invoke_decrypt_tool(
        cipher, _DECRYPT_TOOL, run_command, timeout=DEFAULT_SECRET_TOOL_TIMEOUT
    )
    if outcome.stage == STAGE_RUN_FAILED:
        raise XhmError("解密工具执行失败", detail=outcome.detail)
    if outcome.stage == STAGE_EMPTY:
        raise XhmError("解密工具输出为空，无法获取密码")
    password = outcome.plain
    _log_password_source(ip_num, cipher_key + "（密文解密）", password)
    return str(password)


# ==================== 配置 ====================


def _get_redis_config() -> tuple[str, list[str]]:
    """读取远端 redis 客户端命令与附加参数。

    默认 ``rediscli`` 且**不带任何附加参数**：``rediscli`` 是节点上的 wrapper
    脚本（/home/wasadmin/bin/rediscli），端口、集群模式、口令都由它自己带好；
    再往里塞它不认识的选项（如 ``-c``）可能改变其行为，甚至让内部 redis-cli
    转去读 stdin，把后续脚本行当成命令吃掉。

    需要跟随集群 MOVED 重定向时，用 ``framework.yaml`` 的
    ``redis.cli_extra_args: ["-c"]`` 显式打开。

    取值用 ``getattr`` 兜底：生产的 ``modules/tools/config.py`` 可能还是旧版
    （没有 ``CLI_PATH`` / ``CLI_EXTRA_ARGS`` 两项），此时回落到内置默认值，
    不至于因为一个配置项缺失就整个脚本起不来。

    Returns:
        (redis 客户端命令, 附加参数列表)
    """
    from modules.tools import config as _cfg

    cli = str(getattr(_cfg, "CLI_PATH", "") or "rediscli").strip() or "rediscli"
    raw_extra = getattr(_cfg, "CLI_EXTRA_ARGS", None)
    extra: list[str] = []
    if isinstance(raw_extra, (list, tuple)):
        extra = [str(x) for x in raw_extra if str(x)]
    elif isinstance(raw_extra, str) and raw_extra.strip():
        extra = raw_extra.split()
    return cli, extra


def _resolve_host(hostname: str) -> str:
    """解析节点地址：已是 IP 直接返回，否则查 Ansible 清单的别名映射。

    清单缺失或别名不存在时原样返回，并打印告警（便于区分「清单没部署」
    与「别名写错」）。返回的地址才是能直接交给 ssh 的目标——ssh 自身
    不做清单解析。

    Args:
        hostname: 配置里的节点地址（IP 或 Ansible 别名）

    Returns:
        可直接交给 ssh 的主机地址
    """
    host = str(hostname).strip()
    if is_valid_ip(host):
        return host
    try:
        raw = get_raw_inventory()
        resolved = (raw.get("hosts_addr_map", {}) or {}).get(host)
        if resolved:
            return str(resolved)
        safe_print(
            "[!] 主机名 {0} 未在 Ansible 清单中解析到 IP（清单缺失或别名不存在），"
            "将原样交给 ssh，可能报 Could not resolve hostname".format(host)
        )
    except (ImportError, XhmError, OSError, ValueError, TypeError, KeyError) as exc:
        safe_print("[!] 主机名 {0} 解析失败: {1}".format(host, exc))
    return host


# ==================== 远端执行适配层 ====================

#: 旧版 ssh_utils 降级提示只打一次，避免 GET/DEL/重试把日志刷满
_STDIN_FALLBACK_WARNED = [False]


def _heredoc_wrap(payload: str) -> str:
    """把命令体包成远端 heredoc（旧版 ssh_utils 无 stdin_data 时的降级方案）。

    带引号的定界符（``<<'__XHM_EOF__'``）保证内容不被远端 shell 再做变量/
    命令替换，键名与口令都能原样送达。

    Args:
        payload: 待远程执行的命令体（一行或多行）

    Returns:
        可直接作为 ssh 命令字符串的 heredoc 形式
    """
    body = str(payload).rstrip("\n")
    return "sh -s <<'__XHM_EOF__'\n{0}\n__XHM_EOF__".format(body)


def _remote_exec(
    host: str,
    command: str,
    *,
    timeout: int = 60,
    stdin_data: str | None = None,
    user: str | None = None,
) -> tuple[bool, str]:
    """远程执行适配层：兼容不支持 ``stdin_data`` 的旧版 run_remote_command。

    生产上出现过 ``common/ssh_utils.py`` 与 ``del_redis.py`` 版本不一致：
    前者是旧签名（没有 ``stdin_data`` 形参），后者按新签名调用，直接抛
    ``TypeError: run_remote_command() got an unexpected keyword argument
    'stdin_data'``，再被 @safe_main 压成「未知异常」，看起来像认证失败。

    处理策略（用 inspect 探测真实签名，不猜版本号）：
    1. 支持 ``stdin_data`` → 原样透传，命令体不进任何 argv；
    2. 不支持 → 降级为远端 heredoc，日志提示同步 ssh_utils.py。

    Args:
        host: 目标主机地址（IP 或别名）
        command: 远端命令
        timeout: 超时秒数
        stdin_data: 需要写入远端命令 stdin 的内容
        user: 远端用户

    Returns:
        (是否成功, 输出内容) 二元组。
    """
    import inspect

    try:
        params = inspect.signature(run_remote_command).parameters
        accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())

        def _supports(name: str) -> bool:
            """判断目标函数是否接受某个关键字参数。"""
            return accepts_kwargs or name in params
    except (TypeError, ValueError):  # 被装饰器包裹时取不到签名

        def _supports(name: str) -> bool:
            """签名不可用时按新版假设。"""
            return True

    kwargs: dict[str, Any] = {"host": host, "command": command}
    if _supports("timeout"):
        kwargs["timeout"] = timeout
    if user and _supports("user"):
        kwargs["user"] = user

    if stdin_data is not None:
        if _supports("stdin_data"):
            kwargs["stdin_data"] = stdin_data
        else:
            if not _STDIN_FALLBACK_WARNED[0]:
                _STDIN_FALLBACK_WARNED[0] = True
                safe_print(
                    "[!] 当前 common.ssh_utils.run_remote_command 不支持 stdin_data（旧版），"
                    "已降级为远端 heredoc 传参。建议同步 common/ssh_utils.py。"
                )
            kwargs["command"] = _heredoc_wrap(stdin_data)

    try:
        return run_remote_command(**kwargs)
    except TypeError:
        if stdin_data is None:
            raise
        # 签名探测失效时的兜底：强制改走 heredoc 再试一次
        kwargs.pop("stdin_data", None)
        kwargs["command"] = _heredoc_wrap(stdin_data)
        return run_remote_command(**kwargs)


# ==================== 命令构造 ====================


def _build_feed_line(cli: str, extra_args: list[str], args: list[str], password: str = "") -> str:
    """构造「把命令喂给 rediscli stdin」的 shell 片段。

    ``rediscli`` 是纯交互式入口：不带命令时打印提示符
    （``10.108.232.197:7006>``）等输入，命令行参数不是它认的地方。所以要操作
    缓存，必须像人进去后手敲一样，把命令写进它的标准输入：

        printf 'GET HSH:SYSTEMPARAM:X\\n' | bash -lc 'rediscli'

    Args:
        cli: redis 客户端命令（默认 ``rediscli``）
        extra_args: 附加参数（默认空；只在确实需要时追加到 rediscli 后面）
        args: 要喂进去的命令词，如 ``["GET", key]``
        password: 需要认证时的明文口令，注入到 ``rediscli`` 的环境里

    Returns:
        可直接执行的 shell 片段。

    Notes:
        口令通过 ``REDISCLI_AUTH`` 环境变量传给子进程，不写进命令行参数，
        避免出现在远端 argv（``ps aux`` 可见）里。
    """
    invocation = " ".join([cli] + [str(x) for x in extra_args])
    env_prefix = "REDISCLI_AUTH={0} ".format(shell_quote(password)) if password else ""
    return "printf '%s\\n' {0} | {1}bash -lc {2}".format(
        shell_quote(" ".join(args)), env_prefix, shell_quote(invocation)
    )


def _masked_cmd(cmd: str, password: str) -> str:
    """把命令中的明文口令替换为 ``'****'``，供日志展示命令形状。

    Args:
        cmd: 已构造的 redis 客户端命令
        password: 其中包含的明文口令

    Returns:
        口令已打码的命令字符串
    """
    if not password:
        return cmd
    return cmd.replace(shell_quote(password), "'****'")


def _parse_del_count(text: str) -> int | None:
    """从 DEL 的输出里取出删除条数。

    redis-cli 默认输出 ``(integer) 1``，加 ``--no-raw`` 时是 ``1``。

    Args:
        text: DEL 的标准输出

    Returns:
        删除条数；解析不出来时返回 None。
    """
    for token in reversed(str(text).split()):
        if token.startswith("("):
            continue
        if token.isdigit():
            return int(token)
    return None


# ==================== 远端 redis 调用 ====================


def _reply_text(body: str) -> str:
    """取出 redis-cli 的应答行。

    登录 shell 会加载 profile，可能带入 MOTD/欢迎语等噪声；redis-cli 的应答
    总是在最后一行，因此取最后一个非空行，避免把 ``PONG`` 判成噪声。

    Args:
        body: 去掉标记行后的输出

    Returns:
        最后一行非空内容（无内容时为空串）。
    """
    noise = ("Warning: Using a password", "Authorized users only", "Last login:")
    lines = []
    for raw in str(body).splitlines():
        text = raw.strip()
        if not text or text.startswith(noise):
            continue
        lines.append(text)
    return lines[-1] if lines else ""


def _remote_redis(
    host: str,
    cli: str,
    extra_args: list[str],
    args: list[str],
    password: str = "",
    show_identity: bool = False,
    timeout: int = 45,
) -> tuple[bool, str]:
    """在节点上执行一条 redis 命令（写进 rediscli 的 stdin）。

    Args:
        host: 节点地址（IP 或别名）
        cli: redis 客户端命令（默认 ``rediscli``）
        extra_args: 附加参数（默认空）
        args: 要执行的命令词，如 ``["GET", full_key]``
        password: 需要认证时的明文口令（默认空，不注入）
        show_identity: 是否回显远端 hostname/user（证明落点）
        timeout: SSH 超时

    Returns:
        (是否成功, 输出) 二元组；``show_identity`` 时输出含身份标记行。
    """
    host_ip = _resolve_host(host)
    feed = _build_feed_line(cli, extra_args, args, password)
    # exec 2>&1：客户端错误（NOAUTH / 连接失败）与 wrapper 的 warning 都走
    # stderr，不合并的话在「退出码为 0」的分支里会被整段丢掉。
    lines = ["exec 2>&1"]
    if show_identity:
        lines.append(_IDENTITY_ECHO)
    lines.append(feed)
    lines.append(_RC_ECHO)
    return _remote_exec(
        host_ip,
        "sh -s",
        user=DEFAULT_REMOTE_USER,
        timeout=timeout,
        stdin_data="\n".join(lines) + "\n",
    )


# ==================== 单节点处理 ====================


def _emit_node_line(output: list[str] | None, text: str) -> None:
    """输出一行节点日志：有缓冲时入队，否则直接安全打印。"""
    if output is None:
        safe_print(text)
    else:
        output.append(text)


def _ping_node(
    ip_num: str,
    node_host: str,
    node_ip: str,
    cli: str,
    extra_args: list[str],
    password: str,
    output: list[str] | None,
) -> bool:
    """连通性自检：PING 不通就不要往下走，避免把「连错实例」当成「键不存在」。"""
    ok_ping, ping_out = _remote_redis(
        node_host, cli, extra_args, ["PING"], password, show_identity=True, timeout=30
    )
    identity, ping_body, ping_rc = _parse_probe(ping_out)
    if identity:
        _emit_node_line(output, "[i] 节点 {0} 执行落点: {1}".format(ip_num, identity))
    ping_text = _reply_text(ping_body)
    if ping_rc is not None:
        ok_ping = ping_rc == 0
    if not ok_ping or ping_text.upper() != "PONG":
        _emit_node_line(
            output,
            "[!] 节点 {0}({1}) PING 失败，中止该节点: {2}".format(
                ip_num, node_ip, ping_text[:200] or "无输出"
            ),
        )
        if "NOAUTH" in ping_text.upper():
            _emit_node_line(
                output,
                "    该实例要求认证：加 --with-auth 并导出 XHM_REDIS_PASSWORD"
                "（或 XHM_REDIS_ENC_PASS）后重跑。",
            )
        return False
    return True


def _pre_read_node(
    ip_num: str,
    node_host: str,
    node_ip: str,
    cli: str,
    extra_args: list[str],
    password: str,
    full_key: str,
    output: list[str] | None,
) -> bool:
    """预读缓存值：读不成功就不允许删（否则真实根因会被 DEL 结果掩盖）。"""
    _emit_node_line(output, "--- 获取缓存值 ---")
    ok_get, get_out = _remote_redis(node_host, cli, extra_args, ["GET", full_key], password)
    _, get_body, get_rc = _parse_probe(get_out)
    if get_rc is not None:
        ok_get = get_rc == 0
    get_text = _reply_text(get_body)
    if not ok_get:
        _emit_node_line(
            output,
            "[!] 节点 {0}({1}) 预读缓存值失败，中止删除: {2}".format(
                ip_num, node_ip, get_text[:200] or "无输出"
            ),
        )
        return False
    _emit_node_line(output, "[GET] {0}".format(get_text or "(无输出)"))
    return True


def _delete_node_key(
    node_host: str,
    cli: str,
    extra_args: list[str],
    password: str,
    full_key: str,
    output: list[str] | None,
) -> bool:
    """删除缓存键；DEL 返回 0 只提示不中止（应用首次读取会重新写入）。"""
    _emit_node_line(output, "--- 删除缓存 ---")
    ok_del, del_out = _remote_redis(node_host, cli, extra_args, ["DEL", full_key], password)
    _, del_body, del_rc = _parse_probe(del_out)
    if del_rc is not None:
        ok_del = del_rc == 0
    del_text = _reply_text(del_body)
    if not ok_del:
        _emit_node_line(
            output, "[!] 删除失败，跳过重载等待: {0}".format(del_text[:200] or "无输出")
        )
        return False
    deleted = _parse_del_count(del_text)
    _emit_node_line(output, "[DEL] {0}".format(del_text or "(无输出)"))
    if deleted == 0:
        _emit_node_line(
            output,
            "[!] DEL 返回 0：键此前不存在。可能是键名/环境不对，或值本就没缓存；"
            "继续等待重载（应用首次读取时会写入）。",
        )
    return True


def _wait_reload(
    node_host: str,
    cli: str,
    extra_args: list[str],
    password: str,
    full_key: str,
    output: list[str] | None,
) -> bool:
    """轮询等待应用重新加载缓存键。"""
    from modules.tools.config import RELOAD_MAX_RETRIES, RELOAD_WAIT_SEC

    _emit_node_line(
        output,
        "--- 等待缓存从数据库重新加载（每{0}秒重试，最多{1}次） ---".format(
            RELOAD_WAIT_SEC, RELOAD_MAX_RETRIES
        ),
    )
    for retry in range(1, RELOAD_MAX_RETRIES + 1):
        time.sleep(RELOAD_WAIT_SEC)
        ok_poll, poll_out = _remote_redis(node_host, cli, extra_args, ["GET", full_key], password)
        _, poll_body, poll_rc = _parse_probe(poll_out)
        if poll_rc is not None:
            ok_poll = poll_rc == 0
        value = _reply_text(poll_body)
        # (nil) 是非空字符串，真值判断会在第一次 GET 就误报「已重新加载」；
        # 反之真实重载成的空串 "" 会被当成未加载一直重试到超时。显式比对哨兵。
        if ok_poll and value and value != "(nil)":
            _emit_node_line(
                output, "[+] 缓存已重新加载（第{0}次重试）: {1}".format(retry, value[:120])
            )
            return True
        if retry < RELOAD_MAX_RETRIES:
            _emit_node_line(output, "[i] 缓存未加载，{0}秒后重试...".format(RELOAD_WAIT_SEC))

    _emit_node_line(
        output, "[!] 缓存重载超时（{0}秒）".format(RELOAD_WAIT_SEC * RELOAD_MAX_RETRIES)
    )
    return False


def _process_single_node(
    ip_num: str,
    idx: int,
    total: int,
    cache_key: str,
    cli: str,
    extra_args: list[str],
    password: str = "",
    output: list[str] | None = None,
) -> bool:
    """处理单个 Redis 节点：PING 自检 → GET 预读 → DEL → 等待重载。

    Args:
        ip_num: 节点编号
        idx: 当前序号（从 0 开始）
        total: 节点总数
        cache_key: 缓存键名（不含前缀）
        cli: redis 客户端命令
        extra_args: 附加参数
        password: 需要认证时的口令
        output: 可选输出缓冲。非 None 时日志追加到该列表而不是直接打印，
            由调用方在全部节点完成后按节点顺序整块输出，避免线程日志交错。

    Returns:
        True 表示该节点成功；False 表示失败（调用方据此决定退出码）。
    """
    from modules.tools.config import IP_LABELS, IP_MAP, KEY_PREFIX

    node_host = IP_MAP[ip_num]
    node_ip = _resolve_host(node_host)
    label = IP_LABELS.get(ip_num, ip_num)
    if total > 1:
        _emit_node_line(
            output, "\n========== [{0}/{1}] {2} ==========".format(idx + 1, total, label)
        )

    full_key = "{prefix}{key}".format(prefix=KEY_PREFIX, key=cache_key)
    _emit_node_line(output, "[i] 节点 {0} 目标地址: {1}".format(ip_num, node_ip))
    _emit_node_line(
        output,
        "[i] 节点 {0} 执行方式: {1}".format(
            ip_num,
            _masked_cmd(
                "printf '{0}\\n' | {1}{2}".format(
                    "GET/DEL " + full_key, "REDISCLI_AUTH=**** " if password else "", cli
                ),
                password,
            ),
        ),
    )

    # 1) 连通性自检
    if not _ping_node(ip_num, node_host, node_ip, cli, extra_args, password, output):
        return False

    # 2) 预读
    if not _pre_read_node(ip_num, node_host, node_ip, cli, extra_args, password, full_key, output):
        return False

    # 3) 删除
    if not _delete_node_key(node_host, cli, extra_args, password, full_key, output):
        return False

    # 4) 轮询等待应用重新加载
    return _wait_reload(node_host, cli, extra_args, password, full_key, output)


def _parallel_node_workers(node_count: int) -> int:
    """节点并行度：framework.yaml ``defaults.parallel_workers``，clamp 到 1..节点数。"""
    try:
        from common.framework_config import get as get_config

        configured = int(get_config("defaults", "parallel_workers", 4))
    except (TypeError, ValueError):
        configured = 4
    return max(1, min(configured, node_count))


def _emit_node_starts(ip_num_list: list[str], want_auth: bool) -> None:
    """提交并行任务前，按节点顺序打印「开始」信息。

    并行后每节点的完整日志要等全部完成才整块输出，节点多/重载慢时用户
    长时间看不到任何进展，容易误以为卡死。这里在提交任务**之前**由主线程
    先打印一次开始信息（节点号/地址/认证方式），既不与工作线程日志交错，
    也让等待期间有明确预期；完成后的明细仍按 ``ip_num_list`` 顺序整块输出。

    Args:
        ip_num_list: 节点编号列表（输出顺序）
        want_auth: 是否注入 REDISCLI_AUTH
    """
    from modules.tools.config import IP_LABELS, IP_MAP

    auth_desc = (
        "注入 REDISCLI_AUTH（--with-auth）"
        if want_auth
        else "沿用节点本机 rediscli 配置（不注入口令）"
    )
    total = len(ip_num_list)
    for idx, ip_num in enumerate(ip_num_list):
        label = IP_LABELS.get(ip_num, ip_num)
        node_host = IP_MAP.get(ip_num, "?")
        node_ip = _resolve_host(node_host) if node_host != "?" else "?"
        safe_print(
            "[→] [{0}/{1}] {2} 开始处理: 地址={3} 认证={4}".format(
                idx + 1, total, label, node_ip, auth_desc
            )
        )


def _process_nodes(
    ip_num_list: list[str],
    cache_key: str,
    cli: str,
    extra_args: list[str],
    want_auth: bool,
) -> list[bool]:
    """并行处理全部节点，结果与日志均按 ip_num_list 顺序返回/输出。

    提交任务前先打印各节点开始信息；每节点详细日志写入各自缓冲，全部完成
    后再按节点顺序整块打印，避免多线程输出相互穿插。任一节点返回 False
    都保留在结果列表里，由调用方决定退出码。
    """
    passwords: dict[str, str] = {}
    if want_auth:
        # 口令获取放在工作线程之前：解密/环境变量错误是整体配置问题，
        # 且 _log_password_source 的输出不应与节点日志交错。
        for ip_num in ip_num_list:
            passwords[ip_num] = get_password(ip_num)

    _emit_node_starts(ip_num_list, want_auth)

    outputs: list[list[str]] = [[] for _ in ip_num_list]
    results = [False] * len(ip_num_list)

    def _run(index: int) -> bool:
        ip_num = ip_num_list[index]
        return _process_single_node(
            ip_num,
            index,
            len(ip_num_list),
            cache_key,
            cli,
            extra_args,
            passwords.get(ip_num, ""),
            output=outputs[index],
        )

    def _record_failure(index: int, exc: Exception) -> None:
        outputs[index].append("[!] 节点 {0} 执行异常: {1}".format(ip_num_list[index], exc))
        results[index] = False

    workers = _parallel_node_workers(len(ip_num_list))
    if workers == 1:
        for index in range(len(ip_num_list)):
            try:
                results[index] = _run(index)
            # 单节点删除失败不能中断整轮，记录失败后继续其余节点。
            except Exception as exc:
                _record_failure(index, exc)
    else:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {executor.submit(_run, index): index for index in range(len(ip_num_list))}
            for future in as_completed(futures):
                index = futures[future]
                try:
                    results[index] = future.result()
                # 单节点删除失败不能中断整轮，记录失败后继续其余节点。
                except Exception as exc:
                    _record_failure(index, exc)

    for lines in outputs:
        for line in lines:
            safe_print(line)
    return results


# ==================== 参数 / 确认 ====================


def _parse_args(argv: list[str]) -> tuple[str, list[str]]:
    """解析命令行参数。

    支持：
      1. ``python3 del_redis.py <cache_key>`` —— 使用默认节点
      2. ``python3 del_redis.py <cache_key> <ip_num>`` —— 指定节点
      3. ``python3 del_redis.py <cache_key> all`` / ``3`` —— 全部节点
    兼容 hshyj 菜单调用（菜单项传空串前缀，空串被自动忽略）。

    Args:
        argv: sys.argv 列表

    Returns:
        (cache_key, ip_num 列表)

    Raises:
        ValidationError: 有效参数不足或 ip_num 非法。
    """
    args = [a for a in argv[1:] if a and a not in ("--yes", "-y", "--with-auth")]
    if not args:
        raise ValidationError(
            "参数不足，用法: python3 del_redis.py <cache_key> [ip_num]\n"
            "  cache_key: 缓存键名\n"
            "  ip_num:\n"
            "    1   - Redis节点1(redisa1)（默认）\n"
            "    2   - Redis节点2(redisb1)\n"
            "    3   - 所有节点\n"
            "    all - 所有节点（兼容别名）"
        )
    from modules.tools.config import DEFAULT_IP_NUM

    selector = args[1] if len(args) > 1 else DEFAULT_IP_NUM
    return args[0], _resolve_node_selector(selector)


def _resolve_node_selector(selector: str) -> list[str]:
    """把节点选择器解析成节点编号列表。

    Args:
        selector: "1" / "2" / "3" / "all"

    Returns:
        节点编号列表

    Raises:
        ValidationError: 选择器非法
    """
    from modules.tools.config import IP_MAP

    if str(selector).lower() in ("all", "3"):
        return sorted(IP_MAP.keys())
    if selector not in IP_MAP:
        raise ValidationError(
            "Invalid ip_num: {0}. Must be one of 1, 2, 3, or 'all'".format(selector)
        )
    return [selector]


def _confirm_del(cache_key: str, nodes: list[str], assume_yes: bool) -> None:
    """DEL 前的人工确认。

    - ``--yes`` 跳过；
    - 非交互环境（cron/CI）必须显式 ``--yes``，否则直接退出，避免误删；
    - 交互环境要求输入 ``yes``。

    Args:
        cache_key: 缓存键名（用于提示）
        nodes: 待操作节点编号
        assume_yes: 是否已显式确认
    """
    if assume_yes:
        return
    if not sys.stdin.isatty():
        safe_print("[!] 非交互环境删除缓存需显式加 --yes")
        sys.exit(2)
    safe_print("\n即将删除缓存键: {0}，节点: {1}".format(cache_key, ",".join(nodes)))
    try:
        answer = input("确认删除？输入 yes 继续（其他任意输入取消）: ")
    except (EOFError, KeyboardInterrupt):
        safe_print("\n[i] 已取消")
        sys.exit(2)
    if answer.strip().lower() not in ("yes", "y"):
        safe_print("[i] 已取消")
        sys.exit(2)


# ==================== 调试模式 ====================


def _dbg_section(title: str) -> None:
    """打印调试分段标题。"""
    safe_print("\n=== [DBG] {0} ===".format(title))


def _dbg(level: str, text: str) -> None:
    """打印一条带级别的调试结论。

    Args:
        level: OK / FAIL / WARN / INFO
        text: 结论文本
    """
    safe_print("  [{0:<4}] {1}".format(level, text))


def _debug_targets(argv: list[str]) -> list[tuple[str, str]]:
    """解析 ``--host`` 参数得到待探测节点，缺省为 inventory 里的全部节点。

    Args:
        argv: sys.argv 列表

    Returns:
        (节点标识, 地址) 二元组列表
    """
    explicit: list[str] = []
    for idx, item in enumerate(argv):
        if item in ("--host", "--hosts") and idx + 1 < len(argv):
            explicit = [h for h in argv[idx + 1].replace(",", " ").split() if h]
    if explicit:
        return [(h, h) for h in explicit]
    from modules.tools.config import IP_MAP

    return [(n, IP_MAP[n]) for n in sorted(IP_MAP.keys())]


def _debug_cache_key(argv: list[str]) -> str:
    """从调试命令行里取出用于探测的缓存键名。

    Args:
        argv: sys.argv 列表

    Returns:
        缓存键名；未提供时返回占位键。
    """
    skip_next = False
    for item in argv[1:]:
        if skip_next:
            skip_next = False
            continue
        if item in ("--host", "--hosts"):
            skip_next = True
            continue
        if item.startswith("-") or item in ("all", "1", "2", "3"):
            continue
        return item
    return "__xhm_debug_probe__"


def _dbg_local(cli: str, extra_args: list[str], want_auth: bool) -> None:
    """0/4：本机身份、脚本版本、生效配置。"""
    _dbg_section("0/4 本机与生效配置")
    ok, out, _ = run_command(["hostname"], timeout=10)
    if ok:
        _dbg("INFO", "本机主机名: {0}".format(str(out).strip()))
    ok, out, _ = run_command(["hostname", "-I"], timeout=10)
    if ok and str(out).strip():
        _dbg("INFO", "本机地址: {0}".format(" ".join(str(out).split())))
    _dbg(
        "INFO",
        "本机执行用户: {0}".format(os.environ.get("USER") or os.environ.get("USERNAME") or "?"),
    )

    path = os.path.abspath(__file__)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            source = fh.read()
    except OSError as exc:
        _dbg("WARN", "读取脚本自身失败: {0}".format(exc))
        source = ""
    _dbg("INFO", "脚本路径: {0}（{1} 行）".format(path, len(source.splitlines())))
    ok, out, _ = run_command(["md5sum", path], timeout=10)
    if ok and str(out).split():
        _dbg("INFO", "md5: {0}".format(str(out).split()[0].lstrip("\\")))

    _dbg("OK", "远端命令: {0} {1}".format(cli, " ".join(extra_args)).strip())
    _dbg(
        "INFO",
        "认证方式: {0}".format(
            "注入 REDISCLI_AUTH（--with-auth）"
            if want_auth
            else "沿用节点本机 rediscli 配置（不注入口令）"
        ),
    )

    # 混装自查：这两个模块若来自别的目录，后面所有行为都不可信
    import common.config as _common_config
    import modules.tools.config as _tools_config

    for label, mod in (("common.config", _common_config), ("modules.tools.config", _tools_config)):
        path = os.path.abspath(getattr(mod, "__file__", "") or "")
        local = path.startswith(_REPO_ROOT + os.sep)
        _dbg("OK" if local else "FAIL", "{0} → {1}".format(label, path))


def _dbg_env(want_auth: bool) -> None:
    """1/4：口令变量现状（默认不参与，仅提示）。"""
    _dbg_section("1/4 口令变量")
    names = (
        "XHM_REDIS_PASSWORD",
        "XHM_REDIS_ENC_PASS",
        "XHM_REDIS_PASSWORD_1",
        "XHM_REDIS_PASSWORD_2",
        "XHM_REDIS_ENC_PASS_1",
        "XHM_REDIS_ENC_PASS_2",
    )
    found = [n for n in names if os.environ.get(n, "")]
    if not found:
        _dbg("OK", "未设置任何口令变量（默认路径不需要口令，符合预期）")
    else:
        _dbg(
            "WARN" if not want_auth else "INFO",
            "检测到口令变量 {0} —— {1}".format(
                "/".join(found),
                "将用于注入 REDISCLI_AUTH" if want_auth else "本次不会使用（未加 --with-auth）",
            ),
        )


def _dbg_cli_script(host: str, cli_path: str) -> None:
    """打印 wrapper 脚本内容（口令打码），确认它如何拼参数、是否吃 stdin。

    生产上的 ``rediscli`` 是 shell wrapper，常见写法是
    ``exec redis-cli -p 7006 -a <口令> "$@"``；也有把 "$@" 丢掉、直接进交互
    模式的写法 —— 后者会让内部的 redis-cli 去读 stdin，把我们的脚本剩余行
    当成命令吃掉（表现为 ``rc=None``、只回一行 warning）。看一眼脚本最快。

    Args:
        host: 节点地址
        cli_path: ``command -v`` 解析出的实际路径
    """
    probe = "\n".join(
        [
            "exec 2>&1",
            'if head -c 2 {0} 2>/dev/null | grep -q "#!"; then'.format(shell_quote(cli_path)),
            '  echo "__XHM_SCRIPT__"; head -20 {0}'.format(shell_quote(cli_path)),
            'else echo "__XHM_BINARY__"; fi',
        ]
    )
    ok, out = _remote_exec(
        _resolve_host(host), "sh -s", user=DEFAULT_REMOTE_USER, timeout=20, stdin_data=probe + "\n"
    )
    text = str(out)
    if "__XHM_BINARY__" in text or not ok:
        _dbg("INFO", "{0} 不是 shell 脚本（二进制或不可读），跳过内容查看".format(cli_path))
        return
    body = [ln for ln in text.splitlines() if ln.strip() and "__XHM_SCRIPT__" not in ln]
    if not body:
        _dbg("INFO", "wrapper 无内容可读（可能无读权限）")
        return
    _dbg("INFO", "wrapper 内容（口令已打码）：")
    for line in body[:15]:
        _dbg("INFO", "  | {0}".format(_mask_secrets(line)[:180]))


def _mask_secrets(text: str) -> str:
    """把一行文本里的口令/密钥类参数替换成 ``****``。

    Args:
        text: 待打码的一行脚本内容

    Returns:
        打码后的文本
    """
    import re

    out = str(text)
    # 引号包裹的值也要整体吃掉，否则 "abc def" 只会打掉前半个词
    quoted = r"(\"[^\"]*\"|'[^']*'|\S+)"
    out = re.sub(r"(\s-a\s+)" + quoted, r"\1****", out)
    out = re.sub(r"(--requirepass[=\s]+)" + quoted, r"\1****", out)
    out = re.sub(
        r"(\b[A-Za-z_]*(?:PASSWORD|PASSWD|PASS|SECRET|AUTH)[A-Za-z_]*=)" + quoted, r"\1****", out
    )
    return out


def _dbg_probe_ssh(host_ip: str) -> str | None:
    """探测 SSH 落点；成功返回 None，失败返回 ``"SSH"`` 标记。"""
    ok, out = _remote_exec(
        host_ip, "hostname; id -un; hostname -I", user=DEFAULT_REMOTE_USER, timeout=20
    )
    if not ok:
        _dbg("FAIL", "SSH 不通（命令未发出，仍停在控制机）: {0}".format(str(out).strip()[:200]))
        return "SSH"
    parts = [p.strip() for p in str(out).splitlines() if p.strip()]
    _dbg(
        "OK",
        "SSH 已登录远端 → 主机={0} 用户={1} 地址={2}".format(
            parts[0] if parts else "?",
            parts[1] if len(parts) > 1 else "?",
            " ".join(parts[2:]) if len(parts) > 2 else "?",
        ),
    )
    return None


def _dbg_probe_cli(host_ip: str, cli: str) -> str | None:
    """探测客户端命令是否可执行；成功返回 None，失败返回 ``"CONN"`` 标记。"""
    # cli 是否真能执行：走登录 shell 的 PATH（能顺带看出是二进制还是 wrapper）
    ok_cli, cli_out = _remote_exec(
        host_ip,
        "bash -lc {0} || echo __XHM_NOCLI__".format(shell_quote("command -v {0}".format(cli))),
        user=DEFAULT_REMOTE_USER,
        timeout=20,
    )
    cli_line = str(cli_out).strip().splitlines()
    cli_found = cli_line[0].strip() if cli_line else ""
    if not ok_cli or "__XHM_NOCLI__" in cli_found or not cli_found:
        _dbg("FAIL", "登录 shell 里找不到 {0}（可配 redis.cli_path 指定绝对路径）".format(cli))
        return "CONN"
    _dbg("OK", "{0} 实际路径: {1}".format(cli, cli_found[:160]))
    _dbg_cli_script(host_ip, cli_found)
    return None


def _dbg_probe_ping(host: str, cli: str, extra_args: list[str], password: str) -> str | None:
    """探测 PING；PONG 返回 None，认证/连接问题返回对应标记。"""
    ok_ping, ping_out = _remote_redis(
        host, cli, extra_args, ["PING"], password, show_identity=True, timeout=30
    )
    identity, body, rc = _parse_probe(ping_out)
    if identity:
        _dbg("OK", "命令执行落点（远端）: {0}".format(identity))
    if rc is not None:
        ok_ping = rc == 0
    ping_text = _reply_text(body)
    if ok_ping and ping_text.upper() == "PONG":
        _dbg("OK", "PING=PONG，{0} 可用".format(cli))
        return None
    if "NOAUTH" in ping_text.upper():
        _dbg("FAIL", "PING 被要求认证: {0}".format(ping_text[:160]))
        _dbg(
            "INFO", "该实例需要口令 → 加 --with-auth 并导出 XHM_REDIS_PASSWORD / XHM_REDIS_ENC_PASS"
        )
        return "AUTH"
    _dbg("FAIL", "PING 失败（rc={0}，无 __XHM_RC__ 标记说明脚本没跑完）".format(rc))
    for line in str(body).splitlines():
        if line.strip():
            _dbg("INFO", "  | {0}".format(line.strip()[:180]))
    if not str(body).strip():
        _dbg("INFO", "  | (无任何输出)")
    return "CONN"


def _dbg_probe_key(
    host: str, cli: str, extra_args: list[str], password: str, cache_key: str
) -> None:
    """只读探测目标键：GET 值与非集群模式下的 CLUSTER KEYSLOT。"""
    from modules.tools.config import KEY_PREFIX

    full_key = "{prefix}{key}".format(prefix=KEY_PREFIX, key=cache_key)
    ok_get, get_out = _remote_redis(host, cli, extra_args, ["GET", full_key], password)
    _, get_body, _ = _parse_probe(get_out)
    _dbg(
        "OK" if ok_get else "WARN",
        "GET {0} → {1}".format(full_key, _reply_text(get_body)[:160] or "(无输出)"),
    )

    ok_slot, slot_out = _remote_redis(
        host, cli, extra_args, ["CLUSTER", "KEYSLOT", full_key], password
    )
    _, slot_body, _ = _parse_probe(slot_out)
    if ok_slot:
        _dbg("INFO", "CLUSTER KEYSLOT → {0}".format(_reply_text(slot_body)[:60]))
    else:
        _dbg(
            "INFO",
            "CLUSTER KEYSLOT 不可用（非集群模式可忽略）: {0}".format(_reply_text(slot_body)[:100]),
        )


def _dbg_node_probe(
    host: str, cli: str, extra_args: list[str], password: str, cache_key: str
) -> str:
    """2/4 + 3/4：单节点的落点、cli 解析、PING、键值。"""
    host_ip = _resolve_host(host)
    safe_print("\n--- 节点 {0}{1} ---".format(host, "" if host_ip == host else " -> " + host_ip))

    mark = _dbg_probe_ssh(host_ip)
    if mark:
        return mark
    mark = _dbg_probe_cli(host_ip, cli)
    if mark:
        return mark
    mark = _dbg_probe_ping(host, cli, extra_args, password)
    if mark:
        return mark
    _dbg_probe_key(host, cli, extra_args, password, cache_key)
    return "OK"


def run_debug(argv: list[str]) -> None:
    """``--debug`` 入口：只读分层自检，不删除任何键。

    Args:
        argv: sys.argv 列表（识别 ``--with-auth`` 与 ``--host``）
    """
    want_auth = "--with-auth" in argv
    _assert_local_modules()
    cache_key = _debug_cache_key(argv)
    cli, extra_args = _get_redis_config()
    targets = _debug_targets(argv)
    safe_print("[i] 调试模式：只读探测（PING / GET / CLUSTER KEYSLOT），不会删除任何键")
    safe_print("[i] 待探测节点: {0}".format(", ".join("{0}({1})".format(n, h) for n, h in targets)))

    _dbg_local(cli, extra_args, want_auth)
    _dbg_env(want_auth)

    _dbg_section("2/4 节点连通性 / 3/4 键值")
    marks = []
    for ip_num, host in targets:
        password = ""
        if want_auth:
            try:
                password = get_password(ip_num)
            except XhmError as exc:
                _dbg("FAIL", "取口令失败: {0}".format(exc))
                marks.append("AUTH")
                continue
        marks.append(_dbg_node_probe(host, cli, extra_args, password, cache_key))

    _dbg_section("4/4 判定")
    if marks and all(m == "OK" for m in marks):
        _dbg("OK", "全链路正常：SSH 通、{0} 可用、PING=PONG、键可读".format(cli))
        _dbg("INFO", "可以回到菜单 3 直接刷新（会先打印「即将删除缓存键…输入 yes」）")
    elif all(m == "SSH" for m in marks):
        _dbg("FAIL", "全部节点 SSH 不通 → 命令没发出去，与 Redis 无关")
        _dbg("INFO", "若报 Could not resolve hostname，可用 --host 10.108.232.189 直连 IP")
    elif "AUTH" in marks:
        _dbg("FAIL", "节点要求认证但未通过 → 加 --with-auth 并确认口令变量")
    elif "CONN" in marks:
        _dbg("FAIL", "SSH 通但 rediscli 不可用或实例异常 → 看上面 PING 的输出")
    else:
        _dbg("WARN", "存在混合结果，逐节点看上面的 FAIL 行")
    safe_print("\n[i] 调试结束。")


# ==================== 主流程 ====================


@safe_main
def main() -> None:
    """删除 Redis 缓存并等待懒加载重载。"""
    if any(a in ("--debug", "-d") for a in sys.argv[1:]):
        run_debug(sys.argv)
        return

    _assert_local_modules()

    from modules.tools.config import IP_MAP, KEY_PREFIX

    assume_yes = any(a in ("--yes", "-y") for a in sys.argv[1:])
    want_auth = "--with-auth" in sys.argv[1:]
    cache_key, ip_num_list = _parse_args(sys.argv)
    cli, extra_args = _get_redis_config()

    safe_print("[i] 远端命令: {0} {1}".format(cli, " ".join(extra_args)).strip())
    safe_print("[i] 缓存键: {0}{1}".format(KEY_PREFIX, cache_key))
    safe_print(
        "[i] 目标节点: {0}".format(
            ", ".join(
                "{0}({1} -> {2})".format(n, IP_MAP[n], _resolve_host(IP_MAP[n]))
                for n in ip_num_list
            )
        )
    )
    safe_print(
        "[i] 认证方式: {0}".format(
            "注入 REDISCLI_AUTH（--with-auth）"
            if want_auth
            else "沿用节点本机 rediscli 配置（不注入口令）"
        )
    )

    _confirm_del(cache_key, ip_num_list, assume_yes)

    # 节点并行执行（并发度取 defaults.parallel_workers，clamp 到节点数）；
    # 每节点输出先缓冲，全部完成后按节点顺序整块打印，避免线程日志交错。
    results = _process_nodes(ip_num_list, cache_key, cli, extra_args, want_auth)

    if any(not r for r in results):
        safe_print("[!] 操作完成，但部分节点存在错误。")
        sys.exit(2)
    safe_print("[+] 操作完成。")


if __name__ == "__main__":
    main()
