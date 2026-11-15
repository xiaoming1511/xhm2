#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
模块功能：通过远程 SSH 方式访问 Redis 集群。
功能点：
1. 获取动态解密密码。
2. 查询（GET）指定的系统参数缓存。
3. 删除（DEL）指定的系统参数缓存。
环境要求：Python 3.7.9，内网环境，禁止第三方库。

密码来源（按优先级，均支持「按节点」覆盖，便于两节点口令不一致时灰度）：
1. 环境变量 ``XHM_REDIS_PASSWORD_<ip_num>`` / ``XHM_REDIS_PASSWORD``（明文）
2. 环境变量 ``XHM_REDIS_ENC_PASS_<ip_num>`` / ``XHM_REDIS_ENC_PASS``（密文，
   经 framework.yaml ``redis.decrypt_tool`` 解密）—— 生产默认方式
每次使用都会打印「来源 + 长度」（不打印明文，也不打印哈希指纹 ——
哈希前缀是可离线验证的猜测 oracle），报 WRONGPASS 时据此判断是否取错口令。
"""

import os
import sys
import time
from typing import Any, List, Tuple

from common.config import DEFAULT_REMOTE_USER
from common.exceptions import ValidationError, XhmError
from common.inventory_utils import get_raw_inventory, is_valid_ip
from common.ssh_utils import run_remote_command, shell_quote
from common.utils import run_command, safe_main, safe_print


def __getattr__(name: str) -> Any:
    """惰性导出 Redis 业务常量（兼容脚本模式，评审 P2-14）。

    Redis 业务常量集中在 framework.yaml 的 redis 节（modules.tools.config
    读取）；模块级常量改为经本函数按需导入，保持外部 ``del_redis.X``
    访问与测试引用不变。

    Args:
        name: 属性名（如 _DECRYPT_TOOL / IP_MAP）

    Returns:
        对应配置值

    Raises:
        AttributeError: 未知属性
    """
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


def _log_password_source(ip_num: str, source: str, password: str) -> None:
    """打印口令来源与长度（不打印明文/指纹），用于 WRONGPASS 自查。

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
    safe_print(
        "[i] 节点 {0} 口令来源: {1} 长度={2}".format(
            node, source, len(password)
        )
    )


def _env_value(ip_num: str, base_name: str) -> Tuple[str, str]:
    """按「节点优先、全局兜底」读取环境变量。

    Args:
        ip_num: 节点编号，非空时先查 ``<base_name>_<ip_num>``
        base_name: 基础变量名

    Returns:
        (值, 命中的变量名) 二元组，未命中时值为空串。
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
    """
    获取指定节点的 Redis 密码。

    优先级：
      1. ``XHM_REDIS_PASSWORD_<ip_num>`` / ``XHM_REDIS_PASSWORD``（明文，直接使用）
      2. ``XHM_REDIS_ENC_PASS_<ip_num>`` / ``XHM_REDIS_ENC_PASS``（密文，
         调用本地解密工具解出明文）

    明文变量用于排查与按节点覆盖（两节点口令不一致时），密文变量是生产默认方式
    （禁止把明文写进代码/Git）。解密工具路径来自 framework.yaml
    ``redis.decrypt_tool``。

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
            "未获取到 Redis 密码：请导出环境变量 XHM_REDIS_ENC_PASS=<密文>"
            "（生产，经 decrypt_tool 解密）或 XHM_REDIS_PASSWORD=<明文>"
            "（排查用）；按节点覆盖可加后缀 _1 / _2，如 XHM_REDIS_PASSWORD_2。"
        )

    from modules.tools.config import DECRYPT_TOOL as _DECRYPT_TOOL
    ok, stdout, stderr = run_command([_DECRYPT_TOOL, cipher], timeout=30)
    if not ok:
        raise XhmError(
            "解密工具执行失败",
            detail=stderr or stdout,
        )
    password = stdout.strip()
    if not password:
        raise XhmError("解密工具输出为空，无法获取密码")
    _log_password_source(ip_num, cipher_key + "（密文解密）", password)
    return str(password)


def _resolve_cli_candidates(deploy_base: str) -> str:
    """派生 redis-cli 路径（_get_redis_config 辅助）。

    OCR 批次二十七：删除本地 ``os.path.exists`` 探测——被探测的是**控制机**
    文件系统，而该路径最终在**远端 Redis 节点**上执行，探测结果只取决于
    运维本机是否恰好有该目录，毫无意义还引入遍历风险。改为直接派生约定
    路径（bin 优先语义保留为固定顺序），路径是否存在由远端 ``sh -s`` 执行
    时判定，失败会作为 redis-cli 调用错误显式暴露。

    Args:
        deploy_base: Redis 部署根目录

    Returns:
        派生的远端 redis-cli 路径
    """
    return "{}/bin/redis-cli".format(deploy_base.rstrip("/"))


def _get_redis_config() -> Tuple[int, str]:
    """
    从 Ansible inventory 的 redis group_vars 读取端口和 redis-cli 路径。

    读取 redis group_vars 的 ports 列表第一个端口。
    redis-cli 路径优先使用 redis_cli_path（若配置），否则按
    {deploy_base}/bin/redis-cli 派生（OCR 批次二十七：不再做本地探测——
    路径有效性由远端节点执行时判定）。

    Returns:
        (端口, redis-cli 完整路径) 二元组。

    Notes:
        读取失败时回退到 _DEFAULT_REDIS_PORT 和 _DEFAULT_REDIS_CLI_PATH，
        保持向后兼容。
    """
    from modules.tools.config import (
        DEFAULT_REDIS_CLI_PATH as _DEFAULT_REDIS_CLI_PATH,
    )
    from modules.tools.config import (
        DEFAULT_REDIS_PORT as _DEFAULT_REDIS_PORT,
    )
    port = _DEFAULT_REDIS_PORT
    cli_path = _DEFAULT_REDIS_CLI_PATH

    try:
        from common.inventory_utils import get_raw_inventory

        raw = get_raw_inventory()
        redis_vars = (raw.get("group_vars", {}) or {}).get("redis", {}) or {}

        ports = redis_vars.get("ports")
        if isinstance(ports, list) and ports:
            port = int(ports[0])

        explicit_cli = redis_vars.get("redis_cli_path")
        if explicit_cli:
            cli_path = explicit_cli
        else:
            deploy_base = redis_vars.get("deploy_base")
            if deploy_base:
                cli_path = _resolve_cli_candidates(str(deploy_base))
    except Exception as exc:
        safe_print("[i] 读取 Ansible redis 配置失败，使用默认值: {}".format(exc))

    return port, cli_path


def _build_redis_cli_cmd(host: str, password: str, action: str, full_key: str,
                         port: int, cli_path: str) -> str:
    """
    构建 redis-cli 远程命令字符串。

    参数:
        host: 目标主机 IP
        password: 解密后的 Redis 密码
        action: 操作类型（GET 或 DEL）
        full_key: 完整的 Redis 键名
        port: Redis 端口（来自 Ansible inventory）
        cli_path: redis-cli 路径（来自 Ansible inventory 的 deploy_base 派生）

    Returns:
        拼接完成的 redis-cli 命令字符串。

    Notes:
        口令通过 ``REDISCLI_AUTH`` 环境变量传递，不再用 ``-a``：``-a`` 会把
        明文口令留在远端 argv 上，同机任意用户 ``ps aux`` 即可读到
        （评审 P2-⑤）。

        评审 L8：``REDISCLI_AUTH=xxx cmd`` 这种前缀写法同样会进远端 shell 的
        argv，因此该命令字符串**不再直接作为 ssh 命令**，而是经 stdin 交给
        远端 ``sh -s`` 执行（见 ``execute_remote_redis``），口令只存在于管道里。

        要求 redis-cli >= 5.0；更低版本不支持该变量，会表现为认证失败，
        可按提示核对版本后临时改用 ``-a``。
    """
    # OCR：cli_path 与 host 此前裸拼——含空格静默破坏命令，含 shell 元字符
    # （; $() 反引号）会被远端 sh -s 当语法执行，即来自 inventory/配置值的
    # 命令注入。与 pwd/key 一并 shell_quote。
    return "REDISCLI_AUTH={pwd} {cli} -h {host} -p {port} -c {action} {key}".format(
        cli=shell_quote(cli_path),
        host=shell_quote(host),
        port=port,
        pwd=shell_quote(password),
        action=action,
        key=shell_quote(full_key),
    )


def _masked_cmd(cmd: str, password: str) -> str:
    """把命令中的明文口令替换为 ``'****'``，供日志展示真实命令形状。

    Args:
        cmd: 已构造的 redis-cli 命令
        password: 其中包含的明文口令

    Returns:
        口令已打码的命令字符串
    """
    if not password:
        return cmd
    return cmd.replace(shell_quote(password), "'****'")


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
        hosts_addr = raw.get("hosts_addr_map", {}) or {}
        resolved = hosts_addr.get(host)
        if resolved:
            return str(resolved)
        safe_print("[!] 主机名 {0} 未在 Ansible 清单中解析到 IP（清单缺失或别名不存在），"
                   "将原样交给 ssh，可能报 Could not resolve hostname".format(host))
    except Exception as exc:
        safe_print("[!] 主机名 {0} 解析失败: {1}".format(host, exc))
    return host


def _is_auth_error(text: str) -> bool:
    """判断 redis-cli 输出是否为认证类失败（WRONGPASS / NOAUTH）。"""
    upper = (text or "").upper()
    return "WRONGPASS" in upper or "NOAUTH" in upper or "AUTH FAILED" in upper


def execute_remote_redis(host: str, password: str, redis_action: str, cache_key: str,
                         port: int, cli_path: str) -> Tuple[bool, str]:
    """
    通用远程 Redis 执行函数。

    参数:
        host: 目标主机地址（IP 或 Ansible 别名，内部经 _resolve_host 解析为 IP）
        password: 解密后的密码
        redis_action: 操作类型，GET 或 DEL
        cache_key: 缓存键名（不含前缀）
        port: Redis 端口（来自 Ansible inventory）
        cli_path: redis-cli 路径（来自 Ansible inventory 的 deploy_base 派生）

    Returns:
        (是否成功, 输出内容) 二元组。

    Notes:
        SSH 远程命令通过 common.ssh_utils.run_remote_command 执行，
        自动处理编码回退和连接超时。
    """
    # 别名（如 redisb1）必须先解析成 IP 再交给 ssh：ssh 自身不做清单解析，
    # 直接传别名会报 `ssh: Could not resolve hostname redisb1`。
    host_ip = _resolve_host(host)
    from modules.tools.config import KEY_PREFIX as _REDIS_KEY_PREFIX
    full_key = "{prefix}{key}".format(prefix=_REDIS_KEY_PREFIX, key=cache_key)
    redis_cmd = _build_redis_cli_cmd(host_ip, password, redis_action, full_key, port, cli_path)

    # 评审 L8：命令体经 stdin 交给远端 `sh -s` 执行。
    # 原实现把 `REDISCLI_AUTH=<明文>` 拼进命令字符串，sshd 会以
    # `sh -c 'REDISCLI_AUTH=... redis-cli ...'` 启动，口令因此出现在
    # **远端** ps 的 argv 里。改走 stdin 后，远端进程表只看到 `sh -s`。
    ok, output = run_remote_command(
        host=host_ip,
        command="sh -s",
        user=DEFAULT_REMOTE_USER,
        timeout=60,
        stdin_data=redis_cmd + "\n",
    )

    # 过滤 redis-cli 的 WARNING 安全提示
    lines = []
    for line in output.splitlines():
        if "Warning" in line and "using a password" in line.lower():
            continue
        if "Authorized users only" in line:
            continue
        stripped = line.strip()
        if stripped:
            lines.append(stripped)

    result = "\n".join(lines)
    if ok:
        safe_print("[{0}] Result: {1}".format(redis_action, result))
    else:
        safe_print("[{0}] Error: {1}".format(redis_action, result or "unknown error"))

    return ok, result


def _parse_args(argv: List[str]) -> Tuple[str, List[str]]:
    """
    解析命令行参数。

    支持以下调用方式：
      1. python3 del_redis.py <cache_key>
         - 单参数，仅传缓存键名，ip_num 使用默认值 _DEFAULT_IP_NUM
      2. python3 del_redis.py <cache_key> <ip_num>
         - 双参数，显式指定单个 ip_num
      3. python3 del_redis.py <cache_key> all
         - 对所有节点（IP_MAP 中全部 ip_num）执行操作
      兼容 hshyj 菜单调用（菜单项传空串前缀，空串被自动忽略）。

    参数:
        argv: sys.argv 列表

    Returns:
        (cache_key, ip_num_list) 二元组，ip_num_list 是待操作的编号列表。

    Raises:
        ValidationError: 有效参数不足或 ip_num 非法。
    """
    args = [a for a in argv[1:] if a and a not in ("--yes", "-y")]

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

    from modules.tools.config import DEFAULT_IP_NUM as _DEFAULT_IP_NUM
    selector = args[1] if len(args) > 1 else _DEFAULT_IP_NUM
    return args[0], _resolve_node_selector(selector)


def _resolve_node_selector(selector: str) -> List[str]:
    """Resolve one Redis node selector into configured node identifiers."""
    if selector.lower() in ("all", "3"):
        from modules.tools.config import IP_MAP
        return sorted(IP_MAP.keys())
    from modules.tools.config import IP_MAP
    if selector not in IP_MAP:
        raise ValidationError(
            "Invalid ip_num: {0}. Must be one of 1, 2, 3, or 'all'".format(
                selector
            )
        )
    return [selector]


def _process_single_node(ip_num: str, idx: int, total: int,
                          cache_key: str, port: int, cli_path: str) -> bool:
    """处理单个 Redis 节点：取口令→GET→DEL→等待重载。返回 False 表示失败。"""
    from modules.tools.config import (
        IP_LABELS,
        IP_MAP,
    )
    from modules.tools.config import (
        RELOAD_MAX_RETRIES as _RELOAD_MAX_RETRIES,
    )
    from modules.tools.config import (
        RELOAD_WAIT_SEC as _RELOAD_WAIT_SEC,
    )
    node_host = IP_MAP[ip_num]
    node_ip = _resolve_host(node_host)
    label = IP_LABELS.get(ip_num, ip_num)
    if total > 1:
        safe_print("\n========== [{0}/{1}] {2} ==========".format(idx + 1, total, label))

    # 每个节点单独取口令：允许两节点口令不一致（用 XHM_REDIS_PASSWORD_<n> / _ENC_PASS_<n> 覆盖）
    pwd = get_password(ip_num)
    from modules.tools.config import KEY_PREFIX as _REDIS_KEY_PREFIX
    _full_key = "{prefix}{key}".format(prefix=_REDIS_KEY_PREFIX, key=cache_key)
    safe_print("[i] 节点 {0} 目标地址: {1}".format(ip_num, node_ip))
    safe_print("[i] 节点 {0} 执行命令: {1}".format(
        ip_num,
        _masked_cmd(
            _build_redis_cli_cmd(node_ip, pwd, "GET/DEL", _full_key, port, cli_path),
            pwd,
        ),
    ))

    safe_print("--- 获取缓存值 ---")
    # 评审：预读的成功标志此前被丢弃（_）。SSH/连接失败等非认证错误会让
    # get_result 拿着 stderr 文本继续往下走并照样 DEL——读都读不成功就删，
    # 真实根因被 DEL 的结果掩盖。读失败时中止该节点。
    ok_get, get_result = execute_remote_redis(node_host, pwd, "GET", cache_key, port, cli_path)
    if _is_auth_error(get_result):
        safe_print(
            "[!] 节点 {0}({1}) Redis 认证失败：当前口令与该节点不匹配。\n"
            "    排查：1) 用 XHM_REDIS_PASSWORD_{0}='<该节点明文口令>' 单独覆盖后重跑；\n"
            "         2) 与节点 1({2}) 对比上面打印的「口令来源/长度」，确认是否两节点口令不同。".format(
                ip_num, node_ip, IP_MAP.get("1", "?"))
        )
        return False
    if not ok_get:
        safe_print("[!] 节点 {0}({1}) 预读缓存值失败，中止删除: {2}".format(
            ip_num, node_ip, (get_result or "").strip()[:200]))
        return False

    safe_print("--- 删除缓存 ---")
    ok_del, _ = execute_remote_redis(node_host, pwd, "DEL", cache_key, port, cli_path)
    if not ok_del:
        safe_print("[!] 删除失败，跳过重载等待")
        return False

    safe_print("--- 等待缓存从数据库重新加载（每{0}秒重试，最多{1}次） ---".format(
        _RELOAD_WAIT_SEC, _RELOAD_MAX_RETRIES))
    for retry in range(1, _RELOAD_MAX_RETRIES + 1):
        time.sleep(_RELOAD_WAIT_SEC)
        ok_get, result = execute_remote_redis(node_host, pwd, "GET", cache_key, port, cli_path)
        # 评审：(nil) 是非空字符串，真值判断会在 DEL 后第一次 GET（缓存
        # 惰性重建前通常返回 (nil)）就误报「已重新加载」；反之真实重载成
        # 的空串值 "" 被当成未加载一直重试到超时。显式比对哨兵。
        if ok_get and result is not None and result.strip() != "(nil)":
            safe_print("[+] 缓存已重新加载（第{0}次重试）".format(retry))
            return True
        if retry < _RELOAD_MAX_RETRIES:
            safe_print("[i] 缓存未加载，{0}秒后重试...".format(_RELOAD_WAIT_SEC))

    safe_print("[!] 缓存重载超时（{0}秒）".format(_RELOAD_WAIT_SEC * _RELOAD_MAX_RETRIES))
    return False


def _confirm_del(cache_key: str, nodes: List[str], assume_yes: bool) -> None:
    """DEL 前的人工确认（评审 P2-⑤ 附带项）。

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


@safe_main
def main() -> None:
    """删除 Redis 缓存并等待懒加载重载。"""
    from modules.tools.config import IP_MAP
    assume_yes = any(a in ("--yes", "-y") for a in sys.argv[1:])
    cache_key, ip_num_list = _parse_args(sys.argv)
    port, cli_path = _get_redis_config()

    safe_print("[i] redis-cli: {0}, 端口: {1}, 缓存键: {2}".format(cli_path, port, cache_key))
    safe_print("[i] 目标节点: {0}".format(
        ", ".join("{0}({1} -> {2})".format(n, IP_MAP[n], _resolve_host(IP_MAP[n]))
                  for n in ip_num_list)))

    _confirm_del(cache_key, ip_num_list, assume_yes)

    results = [_process_single_node(n, i, len(ip_num_list), cache_key, port, cli_path)
               for i, n in enumerate(ip_num_list)]
    any_failed = any(not r for r in results)

    if any_failed:
        safe_print("[!] 操作完成，但部分节点存在错误。")
        sys.exit(2)
    safe_print("[+] 操作完成。")


if __name__ == "__main__":
    main()
