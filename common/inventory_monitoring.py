#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Monitoring helpers extracted from inventory utilities."""

from __future__ import annotations

import datetime
import os
import re
import shlex
from typing import Any, Sequence

# 批量探测的分段标记与端口提取（batch_probe_host 使用）
_MARK_PROC = "@@XHM_PROC@@"
_MARK_PORT = "@@XHM_PORT@@"
_PORT_RE = re.compile(r":(\d+)\s")

# ==================== 环境拓扑登记表 ====================
#
# 「哪个应用组代表某个环境是活的」这件事随部署形态而变：
# 现在是 nginx_a / nginx_b / nginx_c，活跃的那个对应 jar_a / jar_b / jar_c 的
# 应用主机。换一套拓扑（例如 keepalived_* 代表环境、应用组叫 app_*）时，只要
# 在启动处登记一行，不用改本模块的判断逻辑：
#
#     register_env_service("keepalived", companion_group="app_{suffix}")
#
# 本表只描述「命名约定」，探测方式（进程/端口）仍由分层配置里的
# process_name / ports / process_match 决定。

#: 默认用于判定环境活跃度的服务（历史拓扑：nginx）
DEFAULT_ENV_SERVICE = "nginx"

#: 默认伴随组模板：活跃环境后缀 -> 应用主机组名
DEFAULT_COMPANION_TEMPLATE = "jar_{suffix}"

#: 组名里环境后缀的分隔符（``nginx_a`` -> ``a``）
GROUP_SUFFIX_SEPARATOR = "_"

#: service -> 伴随组模板（占位符 ``{suffix}``）
_ENV_SERVICES: dict[str, str] = {DEFAULT_ENV_SERVICE: DEFAULT_COMPANION_TEMPLATE}


def register_env_service(
    service: str, companion_group: str = DEFAULT_COMPANION_TEMPLATE, *, replace: bool = False
) -> None:
    """登记一个「代表环境活跃度」的服务组及其伴随应用组。

    Args:
        service: 组名前缀（如 ``nginx`` 对应 ``nginx_a``/``nginx_b``）
        companion_group: 活跃后缀对应的应用组模板，必须含 ``{suffix}``
            占位符（如 ``jar_{suffix}``）
        replace: 已登记时是否覆盖

    Raises:
        ValueError: 参数非法或重名且未指定 replace
    """
    name = str(service or "").strip()
    template = str(companion_group or "").strip()
    if not name or GROUP_SUFFIX_SEPARATOR in name:
        raise ValueError("环境服务名非法: {!r}".format(service))
    if "{suffix}" not in template:
        raise ValueError("伴随组模板必须包含 {{suffix}} 占位符: {!r}".format(companion_group))
    if name in _ENV_SERVICES and not replace:
        raise ValueError("环境服务已登记: {}".format(name))
    _ENV_SERVICES[name] = template


def available_env_services() -> list[str]:
    """返回已登记的环境服务名（排序，便于日志/报错展示）。"""
    return sorted(_ENV_SERVICES)


def get_companion_group(service: str, suffix: str) -> str:
    """按登记表把环境后缀映射成应用主机组名。

    Args:
        service: 环境服务名（未登记时抛 ValueError）
        suffix: 环境后缀，如 ``a``
    """
    template = _ENV_SERVICES.get(str(service or "").strip())
    if template is None:
        raise ValueError(
            "未登记的环境服务: {}（已登记: {}）".format(
                service, ",".join(available_env_services()) or "-"
            )
        )
    return template.format(suffix=suffix)


def env_group_suffix(group: str, *, separator: str = GROUP_SUFFIX_SEPARATOR) -> str:
    """从组名取环境后缀（``nginx_a`` -> ``a``）。"""
    text = str(group or "")
    if separator in text:
        return text.rsplit(separator, 1)[-1]
    return text


# ==================== 进程匹配策略登记表 ====================
#
# 「怎么判断远端有这个进程」不止一种做法：``pgrep -x`` 只比进程名（comm），
# ``pgrep -f`` 比完整命令行；将来还可能按启动用户（``pgrep -u``）或按启动
# 脚本路径匹配。每种策略在这里登记一次，调用方只传策略名（配置里的
# ``process_match``），不再在业务代码里写 ``if process_match == "exact"``：
#
#     register_process_match("by_user", ("-u",), description="按启动用户过滤")
#
# 新增策略后配置写 ``process_match: by_user`` 即可生效，本模块与
# check_nginx / process_monitor 都不用改。

#: 默认策略：匹配完整命令行（java 应用名、redis-server 等进程名与 comm 不一致）
DEFAULT_PROCESS_MATCH = "cmdline"

#: pgrep 参数模板：策略名 -> pgrep 参数元组
_PROCESS_MATCH_ARGS: dict[str, tuple[str, ...]] = {
    "cmdline": ("-f",),
    "exact": ("-x",),
}

#: 策略名 -> 一句话说明（日志/告警展示用）
_PROCESS_MATCH_DOCS: dict[str, str] = {
    "cmdline": "匹配完整命令行（java 应用、redis-server 等）",
    "exact": "精确匹配进程名 comm（nginx 这类二进制名）",
}


def register_process_match(
    name: str, pgrep_args: tuple[str, ...], *, description: str = "", replace: bool = False
) -> None:
    """登记一种进程匹配策略。

    Args:
        name: 策略名（配置里 ``process_match: <name>`` 触发）
        pgrep_args: 传给 ``pgrep`` 的参数，如 ``("-x",)``、``("-f",)``
        description: 一句话说明，仅用于展示
        replace: 已存在同名策略时是否覆盖

    Raises:
        ValueError: 策略名为空/含空白，或 pgrep 参数为空，或重名未 replace
    """
    key = str(name or "").strip().lower()
    if not key or any(ch.isspace() for ch in key):
        raise ValueError("进程匹配策略名非法: {!r}".format(name))
    args = [str(a) for a in (pgrep_args or ()) if str(a)]
    if not args:
        raise ValueError("进程匹配策略 {} 的 pgrep 参数不能为空".format(key))
    if key in _PROCESS_MATCH_ARGS and not replace:
        raise ValueError("进程匹配策略已登记: {}（如需覆盖请传 replace=True）".format(key))
    _PROCESS_MATCH_ARGS[key] = tuple(args)
    _PROCESS_MATCH_DOCS[key] = str(description or "")


def available_process_matches() -> list[str]:
    """返回已登记的进程匹配策略名（排序，便于报错展示）。"""
    return sorted(_PROCESS_MATCH_ARGS)


#: 监听端口探测命令链：按顺序尝试，第一条能出结果的就是准。
#: 老机器可能只有 ``netstat``（net-tools），新机器只有 ``ss``（iproute2）。
#: 探测方式集中在登记表里，业务代码不再各写一遍 ``ss 失败退 netstat``。
_PORT_PROBE_COMMANDS: list[tuple[str, str]] = [
    ("ss", "ss -lnt"),
    ("netstat", "netstat -lnt"),
]


def register_port_probe_command(
    name: str, command: str, *, replace: bool = False, prepend: bool = False
) -> None:
    """登记一条监听端口探测命令（如容器里只能用的 ``lsof -iTCP -sTCP:LISTEN``）。

    Args:
        name: 命令标识（报错/展示用）
        command: 远端执行的命令，需以 ``-lnt`` 类表格形式输出（解析依赖
            ``地址:端口`` 的形状，见 :data:`_PORT_RE`）
        replace: 同名命令已存在时是否覆盖
        prepend: 是否插到链首（优先级更高，例如更精确的工具）

    Raises:
        ValueError: 名字或命令为空、重名且未 ``replace``
    """
    key = str(name or "").strip()
    cmd = str(command or "").strip()
    if not key or any(ch.isspace() for ch in key):
        raise ValueError("端口探测命令名非法: {!r}".format(name))
    if not cmd:
        raise ValueError("端口探测命令 {} 不能为空".format(key))
    for idx, (existing, _) in enumerate(_PORT_PROBE_COMMANDS):
        if existing == key:
            if not replace:
                raise ValueError("端口探测命令已登记: {}（如需覆盖请传 replace=True）".format(key))
            _PORT_PROBE_COMMANDS[idx] = (key, cmd)
            return
    if prepend:
        _PORT_PROBE_COMMANDS.insert(0, (key, cmd))
    else:
        _PORT_PROBE_COMMANDS.append((key, cmd))


def available_port_probe_commands() -> list[str]:
    """返回已登记的端口探测命令名（按尝试顺序）。"""
    return [name for name, _ in _PORT_PROBE_COMMANDS]


def _port_probe_chain(pipe: str = "") -> str:
    """生成端口探测命令链 ``(cmd1 2>/dev/null | pipe) || (cmd2 ...)``。"""
    parts = []
    for _, cmd in _PORT_PROBE_COMMANDS:
        if pipe:
            parts.append("({} 2>/dev/null | {})".format(cmd, pipe))
        else:
            parts.append("({} 2>/dev/null)".format(cmd))
    return " || ".join(parts)


def get_process_match(name: str | None) -> str:
    """把配置值解析成已登记的策略名。

    未登记/留空时回退到 :data:`DEFAULT_PROCESS_MATCH` 并给出提示——监控类
    任务不能因为一个配置笔误就整轮失败（但也不能静默，否则写错的策略名
    永远不生效、没人发现）。
    """
    key = str(name or "").strip().lower()
    if not key:
        return DEFAULT_PROCESS_MATCH
    if key not in _PROCESS_MATCH_ARGS:
        from common.utils import safe_print

        safe_print(
            "[!] 未登记的进程匹配策略 '{}'（可用: {}），按 {} 处理".format(
                key, ", ".join(available_process_matches()), DEFAULT_PROCESS_MATCH
            )
        )
        return DEFAULT_PROCESS_MATCH
    return key


def process_match_args(name: str | None) -> tuple[str, ...]:
    """返回策略对应的 pgrep 参数（未登记时按默认策略，见 :func:`get_process_match`）。"""
    return _PROCESS_MATCH_ARGS[get_process_match(name)]


def _match_marker(strategy: str) -> str:
    """批量探测输出里区分策略用的单字符标记（解析侧不依赖它，仅便于人工看）。"""
    return {"exact": "E", "cmdline": "F"}.get(strategy, strategy[:1].upper() or "X")


def check_remote_process(
    host: str,
    process_name: str,
    user: str | None = None,
    exact: bool = False,
    *,
    match: str | None = None,
) -> tuple[bool, list[str]]:
    """Return whether the remote process exists and its PID list.

    ``match`` 指定进程匹配策略（见 :func:`register_process_match`）：
    ``exact`` 用 ``pgrep -x`` 比进程名（comm），适用于进程名就是二进制名的
    服务（如 nginx）；``cmdline``（默认）用 ``pgrep -f`` 比完整命令行，适用于
    java 应用名、redis-server 这类进程名与 comm 不一致的场景。

    ``exact=True/False`` 是历史参数，等价于 ``match="exact"/None``；两者都
    给时 ``match`` 优先。

    注意：``pgrep -f nginx`` 会把 ``nginx-prometheus-exporter`` 这类命令行里
    带 nginx 的进程一起匹配进来，导致“没起 nginx 却显示进程在跑”。
    """
    from common import inventory_utils as inv_utils

    utils = inv_utils._lazy_import_utils()
    if not host or not process_name:
        return False, []
    strategy = match if match else ("exact" if exact else DEFAULT_PROCESS_MATCH)
    args = process_match_args(strategy)
    # 用 shlex.quote 取代黑名单过滤（评审 P3-8）：原来的
    # re.sub(r"[;'\"|&$()]", "", ...) 只挡了这几个字符，漏掉反引号、换行、
    # 重定向符与通配符；其中换行能直接逃出单引号，把后面的内容变成新命令。
    # quote 后整段作为单个 shell 词传入，引号/换行/空白都会被安全包裹。
    quoted_name = shlex.quote(str(process_name).strip())
    _ok, out = utils.run_remote_command(
        host,
        "pgrep {} {}".format(" ".join(args), quoted_name),
        inv_utils._resolve_user(user),
    )
    pids = [x for x in out.splitlines() if x.strip().isdigit()]
    return bool(pids), pids


def _add_probe_names(probes: dict[str, list[str]], strategy: str, names: list[str] | None) -> None:
    """把一批进程名并入对应策略桶，同名时从其他策略桶移除（后写优先）。"""
    key = get_process_match(strategy)
    bucket = probes.setdefault(key, [])
    for name in names or []:
        if not name:
            continue
        name = str(name)
        for other in probes.values():
            if name in other and other is not bucket:
                other.remove(name)
        if name not in bucket:
            bucket.append(name)


def _collect_probe_names(
    exact_names: list[str] | None,
    fuzzy_names: list[str] | None,
    matches: dict[str, str | None] | None,
) -> dict[str, list[str]]:
    """把 exact/fuzzy/matches 三类入参归并成 {策略: [进程名]}。"""
    probes: dict[str, list[str]] = {}
    _add_probe_names(probes, "exact", exact_names)
    _add_probe_names(probes, DEFAULT_PROCESS_MATCH, fuzzy_names)
    for name, strategy in (matches or {}).items():
        if name:
            _add_probe_names(probes, strategy or DEFAULT_PROCESS_MATCH, [str(name)])
    return {key: names for key, names in probes.items() if names}


def _build_probe_script(probes: dict[str, list[str]]) -> str:
    """拼装一次 SSH 批量探测脚本（进程段 + 端口段）。"""

    def _quote_all(names: list[str]) -> str:
        return " ".join(shlex.quote(n) for n in names)

    script: list[str] = [
        "printf '%s\\n' {!r}".format(_MARK_PROC),
    ]
    # 每个策略一段循环；pgrep 参数来自登记表，新增策略无需改这里
    for strategy in sorted(probes):
        script.append(
            "for n in {}; do printf '{}\\t%s\\t' \"$n\"; "
            "pgrep {} \"$n\" 2>/dev/null | tr '\\n' ','; printf '\\n'; done".format(
                _quote_all(probes[strategy]),
                _match_marker(strategy),
                " ".join(_PROCESS_MATCH_ARGS[strategy]),
            )
        )
    script.append("printf '%s\\n' {!r}".format(_MARK_PORT))
    script.append("({}) 2>/dev/null".format(_port_probe_chain()))
    return "; ".join(script)


def _parse_proc_line(line: str, result: dict[str, Any]) -> None:
    """解析 ``<标记>\t<进程名>\t<pid,pid,>`` 一行。"""
    parts = line.split("\t")
    if len(parts) < 2:
        return
    name = parts[1]
    pids_text = parts[2] if len(parts) > 2 else ""
    result["processes"][name] = [pid for pid in pids_text.split(",") if pid.strip().isdigit()]


def _parse_port_line(line: str, result: dict[str, Any]) -> None:
    """解析监听端口快照中的一行。"""
    match = _PORT_RE.search(line)
    if match:
        result["listening"].add(int(match.group(1)))


def _parse_probe_output(output: str, requested_ports: set[int]) -> dict[str, Any]:
    """解析批量探测输出；无输出时 ok=False（调用方按「探测不可用」处理）。"""
    result: dict[str, Any] = {"ok": True, "processes": {}, "listening": set()}
    section = "proc"
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line == _MARK_PORT:
            section = "port"
            continue
        if line == _MARK_PROC or not line:
            continue
        if section == "proc":
            _parse_proc_line(line, result)
        else:
            _parse_port_line(line, result)
    if requested_ports:
        result["listening"] &= requested_ports
    return result


def batch_probe_host(
    host: str,
    exact_names: list[str] | None = None,
    fuzzy_names: list[str] | None = None,
    ports: list[int] | None = None,
    user: str | None = None,
    *,
    matches: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """一次 SSH 采集一台主机上多个进程与监听端口（评审 P2-⑥）。

    原实现每个应用一次 ``pgrep``、每个端口一次 ``ss``，10 台×10 应用×2 端口
    约 300 次串行 SSH。这里把「同一主机」的探测合并成一条远程脚本：
    批量 ``pgrep`` + 一次 ``ss/netstat`` 快照，Python 侧解析。

    远端脚本用 ``printf`` 输出分段标记；进程名经 ``shlex.quote`` 引用后
    拼进 ``for n in ...`` 列表（不参与代码解析），与 pgrep 的匹配语义一致。

    Args:
        host: 目标主机
        exact_names: 用 ``pgrep -x`` 精确匹配（comm）的进程名
        fuzzy_names: 用 ``pgrep -f`` 匹配完整命令行的进程名
        ports: 需要判断监听状态的端口列表；给定时 ``listening`` 只保留
            这些端口（空/None 时返回全部监听端口，行为兼容）
        user: SSH 用户
        matches: 进程名 -> 匹配策略名（见 :func:`register_process_match`）；
            与 ``exact_names``/``fuzzy_names`` 等价但直接按策略名表达，
            新增策略时调用方无需再加分支。同名时 ``matches`` 优先。

    Returns:
        ``{"ok": bool, "processes": {name: [pid, ...]}, "listening": set(int)}``；
        ``ok=False`` 表示本轮 SSH 失败，调用方按「进程不存在」处理。
    """
    from common import inventory_utils as inv_utils

    utils = inv_utils._lazy_import_utils()
    # strategy -> [进程名]，保持调用方给出的顺序；同名后写覆盖先写
    probes = _collect_probe_names(exact_names, fuzzy_names, matches)

    # OCR 批次二十八：ports 原先只在函数内规范化却从未参与后续逻辑（纯死工
    # 作），docstring 又暗示会按端口过滤，误导调用方。现按文档语义真正生效：
    # 非空时把解析出的 listening 收窄到请求端口；空/None 保持全量快照不变。
    requested_ports = {int(p) for p in (ports or [])}

    command = _build_probe_script(probes)
    ok, output = utils.run_remote_command(host, command, inv_utils._resolve_user(user))
    result: dict[str, Any] = {"ok": ok, "processes": {}, "listening": set()}
    if not ok:
        return result
    # OCR：SSH 成功但无任何可用输出（ss 与 netstat 都失败、shell 异常）
    # 时 ok=True 会让调用方把「探测不到」当「未运行」，且不再回退逐项
    # 探测——所有 nginx 主机被误判 inactive。无 marker 视为探测不可用。
    if not output or (_MARK_PROC not in output and _MARK_PORT not in output):
        result["ok"] = False
        return result

    return _parse_probe_output(output, requested_ports)


def check_remote_port(
    host: str,
    port: int | None,
    user: str | None = None,
) -> bool:
    """Return whether the remote port is listening.

    单端口场景的兼容接口；多端口/多服务请用 :func:`batch_probe_host`，
    避免每个端口各开一次 SSH。
    """
    from common import inventory_utils as inv_utils

    utils = inv_utils._lazy_import_utils()
    if port is None:
        return False
    # OCR 批次二十六：port 注解只是 Optional[int]，若调用方传入未校验的
    # YAML 字符串，shell 元字符会被拼进远端命令在目标主机执行。先强制转
    # int 复核（非法值抛 ValueError 中止），再拼命令。
    port = int(port)
    resolved_user = inv_utils._resolve_user(user)
    # 评审（重复实现 + 性能）：原来本函数与 batch_probe_host 各写一遍
    # 「ss 失败退 netstat」，而且这里是两次 SSH——第一次连上就为了试命令。
    # 现在统一走 _port_probe_chain()：一条 SSH、一条链路，探测工具变了只需
    # register_port_probe_command 登记，两处调用方都不用改。
    ok, out = utils.run_remote_command(
        host,
        "{} 2>/dev/null".format(_port_probe_chain("grep ':{} '".format(port))),
        resolved_user,
    )
    return ok and bool(out.strip())


def normalize_ports(value: Any) -> list[int]:
    """Normalize a port value into a list of integers."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [int(v) for v in value if str(v).strip().isdigit()]
    if isinstance(value, str):
        return [int(p) for p in value.split(",") if p.strip().isdigit()]
    try:
        return [int(value)]
    except (TypeError, ValueError):
        return []


def _merge_host_extra_ports(host_cfg: dict[str, Any], service: str, ports: list[int]) -> None:
    """合并主机独立配置中的额外端口（build_layered_service_config 辅助）。"""
    extra_key = "{}_extra".format(service)
    if not host_cfg.get(extra_key):
        return
    for item in host_cfg[extra_key]:
        ports.extend(normalize_ports(item.get("ports") or item.get("port")))


def _read_group_vars(name: str) -> dict[str, Any]:
    """按需读取 group_vars/<name>.yml；文件不存在时返回空字典且不告警。"""
    from common import inventory_utils as inv_utils

    path = os.path.join(inv_utils.ANSIBLE_GROUP_VARS_DIR, "{}.yml".format(name))
    if not os.path.exists(path):
        return {}
    return inv_utils._yaml_load(path) or {}


def _layered_group_cfg(service: str, group_name: str) -> dict[str, Any]:
    """按层合并 group_vars：服务级 <service>.yml ← 集群级 <group>.yml。

    集群级（如 nginx_a.yml）覆盖服务级（如 nginx.yml），未覆盖的键继续继承。
    这样同一服务在主备集群上端口/进程名不同时，无需在代码里特判。
    """
    merged = dict(_read_group_vars(service))
    merged.update(_read_group_vars(group_name))
    return merged


def build_layered_service_config(
    service: str, group_name: str, host_name: str | None
) -> dict[str, Any]:
    """Merge group and host overrides for a monitored service."""
    from common import inventory_utils as inv_utils

    raw = inv_utils.get_raw_inventory()
    # OCR：or 短路——raw 清单里有该组（jar/log/all 等常见组）时会跳过
    # _layered_group_cfg，service 级默认（process_name/ports 等）被静默
    # 跳过。先构建分层配置，再用 raw 组变量覆盖。
    group_cfg = _layered_group_cfg(service, group_name)
    raw_group = raw.get("group_vars", {}).get(group_name) or {}
    if isinstance(raw_group, dict):
        group_cfg = dict(group_cfg)
        group_cfg.update(raw_group)
    host_cfg = raw.get("host_vars", {}).get(host_name) or {}
    ports = normalize_ports(group_cfg.get("ports") or group_cfg.get("port"))
    _merge_host_extra_ports(host_cfg, service, ports)
    return {
        "service": service,
        "process_name": group_cfg.get("process_name") or service,
        # exact=按进程名精确匹配（nginx 这类二进制名）；cmdline=匹配完整命令行（默认）
        "process_match": str(group_cfg.get("process_match") or "cmdline"),
        "ports": sorted(set(ports)),
        "group_vars": group_cfg,
        "host_vars": host_cfg,
    }


def parse_compact_datetime(
    time_str: str,
    fmt: str = "%Y%m%d%H%M",
) -> datetime.datetime | None:
    """Parse a compact timestamp such as 202310101200."""
    try:
        if len(time_str) == len(datetime.datetime.now().strftime(fmt)):
            return datetime.datetime.strptime(time_str, fmt)
    except (TypeError, ValueError):
        pass
    return None


def format_compact_minute(raw_time: Any) -> str:
    """Format a compact minute string into YYYY-mm-dd HH:MM."""
    text = str(raw_time)
    if len(text) == 12 and text.isdigit():
        return "{}-{}-{} {}:{}".format(text[:4], text[4:6], text[6:8], text[8:10], text[10:12])
    return text


def validate_config(
    config: dict[str, Any] | None = None,
    strict: bool = False,
) -> bool:
    """Validate the legacy monitoring configuration shape."""
    from common import inventory_utils as inv_utils

    # OCR：config 显式传 {} 时 `config or ...` 会当作未提供、绕过校验；
    # jar_clusters 显式 null / list / 条目非 dict 时 .values()/.get() 抛
    # AttributeError 而非返回 False。统一守卫。
    cfg = config if config is not None else inv_utils.get_monitoring_config()
    jars = cfg.get("jar_clusters") if isinstance(cfg, dict) else None
    if not isinstance(jars, dict):
        return not strict
    if not jars and strict:
        return False
    return all(
        isinstance(v, dict) and isinstance(v.get("service_port_map"), dict) for v in jars.values()
    )


def _host_active_from_batch_probe(
    probe: dict[str, Any],
    process_name: str,
    check_ports: bool,
    ports: Sequence[int],
) -> bool:
    """批量探测结果显示服务进程（及可选端口）是否活跃。"""
    proc_ok = bool(probe.get("processes", {}).get(process_name))
    if not proc_ok:
        return False
    if check_ports and ports:
        listening = probe.get("listening", set())
        if not any(int(p) in listening for p in ports):
            return False
    return True


def _host_active_by_fallback(
    ip: str,
    process_name: str,
    match: str | None,
    check_ports: bool,
    ports: Sequence[int],
) -> bool:
    """批量探测失败时逐项探测服务进程（及可选端口）是否活跃。"""
    proc_ok, _ = check_remote_process(ip, process_name, match=match)
    if not proc_ok:
        return False
    if check_ports and ports:
        port_ok = any(check_remote_port(ip, port) for port in ports)
        if not port_ok:
            return False
    return True


def _check_host_active(
    host_item: dict[str, str],
    group: str,
    check_ports: bool,
    service: str = DEFAULT_ENV_SERVICE,
) -> str | None:
    """Return the active environment suffix for one host of ``service`` group."""
    host_name = host_item.get("name") or ""
    ip = host_item.get("ansible_host") or host_name

    layered = build_layered_service_config(service, group, host_name)
    process_name = layered.get("process_name", service)
    ports = layered.get("ports", [])

    # 评审（性能）：原实现 1 次 pgrep + 每端口最多 2 次 SSH（ss 失败退 netstat），
    # 一台机 2 个端口就是 5 次连接。改用 batch_probe_host，一台机只建 1 次 SSH。
    # 匹配策略直接交给登记表解析，新增策略无需在这里加分支。
    match = layered.get("process_match")
    probe = batch_probe_host(
        ip,
        matches={process_name: match},
        ports=list(ports or []) if check_ports else [],
    )
    if probe.get("ok"):
        active = _host_active_from_batch_probe(probe, process_name, check_ports, ports)
    else:
        # 批量探测失败时回退到逐项探测，保持原有语义
        active = _host_active_by_fallback(ip, process_name, match, check_ports, ports)
    if not active:
        return None
    return env_group_suffix(group)


def detect_active_env_suffixes(
    labels: list[str] | None = None,
    check_ports: bool = True,
    *,
    service: str = DEFAULT_ENV_SERVICE,
) -> list[str]:
    """Scan ``service`` groups and return active environment suffixes.

    Args:
        labels: 只检查这些后缀（``["a","b","c"]``），None 表示自动发现
        check_ports: 是否额外校验端口在监听
        service: 环境服务组前缀（默认 ``nginx``，可用
            :func:`register_env_service` 换拓扑）
    """
    from common import inventory_utils as inv_utils

    raw = inv_utils.get_raw_inventory()
    hosts_by_group = raw.get("hosts_by_group", {})
    prefix = "{}_".format(service)

    if labels is not None:
        service_subgroups = [
            "{}{}".format(prefix, lbl)
            for lbl in labels
            if "{}{}".format(prefix, lbl) in hosts_by_group
        ]
    else:
        service_subgroups = [
            group
            for group in hosts_by_group
            if GROUP_SUFFIX_SEPARATOR in group and group.lower().startswith(prefix.lower())
        ]

    active_suffixes: set[str] = set()
    for group in service_subgroups:
        for host_item in hosts_by_group.get(group, []):
            suffix = _check_host_active(host_item, group, check_ports, service)
            if suffix is not None:
                active_suffixes.add(suffix)
                break

    return sorted(active_suffixes)


def get_active_cluster_jar_hosts(*, service: str = DEFAULT_ENV_SERVICE) -> list[str]:
    """通过 ``service`` 进程状态判断活跃集群，返回对应应用主机 IP 列表。

    Args:
        service: 环境服务组前缀（默认 ``nginx``）；伴随应用组名由登记表决定
    """
    from common import inventory_utils as inv_utils

    active_suffixes = detect_active_env_suffixes(service=service)
    if not active_suffixes:
        raise ValueError("未检测到活跃的 {} 集群".format(service))
    if len(active_suffixes) > 1:
        # OCR：suffix 决定返回哪个 jar_<suffix> 主机列表——多环境同时
        # 活跃时静默取第一个会让调用方操作错误集群且毫无信号。
        # 至少显式告警；如有确定性依据（如配置指定），应在此扩展。
        from common.utils import safe_print

        safe_print(
            "[!] 检测到多个活跃环境 {}，默认取第一个: {}".format(
                ",".join(active_suffixes), active_suffixes[0]
            )
        )

    active_cluster = active_suffixes[0]
    companion = get_companion_group(service, active_cluster)
    raw = inv_utils.get_raw_inventory()
    jar_hosts = inv_utils.expand_target_hosts(companion, raw)
    if not jar_hosts:
        raise ValueError("活跃集群 {} 无 JAR 主机（组 {}）".format(active_cluster, companion))
    return jar_hosts
