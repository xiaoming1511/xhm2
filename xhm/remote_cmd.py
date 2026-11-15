#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""``xhm remote`` 子命令实现（远程操作 → ansible-playbook）。

从 ``xhm/__main__.py`` 拆出：入口文件只保留命令表与分发，具体子命令逻辑放这里，
避免 CLI 入口因各子命令实现膨胀而不断突破文件长度上限。

统一处理三件事，调用方不需要关心：

- **清单**：显式 ``-i``（``ansible.cfg`` 里的 inventory 已注释，相对路径随 cwd 失效）
- **extra vars**：整体走 JSON。``-e key=value`` 会被 Ansible 的 parse_kv 再分词，
  含空格/引号/分号的远程命令会被截断成 ``cmd=echo`` 这种半截值
- **locale**：``get_ansible_env()`` 注入 UTF-8，否则 GBK 终端下 ansible 直接拒跑
"""

import json
import os
import sys
from typing import Dict, List, Optional, Sequence

_REMOTE_PLAYBOOKS = {
    "cmd": "remote_command.yml",
    "cfg": "remote_config.yml",
    "copy": "remote_copy.yml",
    "fetch": "remote_copy.yml",
    "clean": "remote_clean.yml",
    "archive": "remote_archive.yml",
}

_REMOTE_USAGE = """\
远程操作（经 ansible-playbook 执行）

  xhm remote cmd     <target> <shell 命令...>          执行任意命令
  xhm remote cfg     <target> <config_path> <k=v...>   改配置行/块
  xhm remote copy    <src_host> <src_path> <dest_host> <dest_path>
  xhm remote fetch   <src_host> <src_path> <dest_path> 远端→控制机
  xhm remote clean   <target> <clean_path> [k=v...]    清理路径
  xhm remote archive <target> <src> <dest> [k=v...]    打包归档

  clean 支持 --yes / -y 跳过逐台确认；非交互环境（cron/CI）自动跳过。
  target 用清单里的主机组（jar_a）、主机别名（jara1）或 IP；
  IP 会自动反查清单别名，解析不出或多台主机时直接报错退出。
  ansible 版本、清单路径、UTF-8 locale 由框架自动处理，无需手工指定。
"""

# 每个子命令要求的最少位置参数
_MIN_ARGS = {"cmd": 2, "cfg": 2, "copy": 4, "fetch": 3, "clean": 2, "archive": 3}

# OCR 批次二十四：k=v 只对用法里声明了 [k=v...] 的子命令解析。
# cmd/copy/fetch 的载荷里完全可以出现 a=b（echo a=b、sh -c 'export X=1'、
# 含 = 的路径），把它们当 extra vars 会覆盖 playbook 变量名；
# 这三个子命令一律按位置参数原样透传。
_KV_EXTRAS_SUBS = frozenset({"cfg", "clean", "archive"})

# 本入口自己的选项（由 _apply_clean_guard/_apply_archive_guard 从 argv 读取），
# 不进入载荷
_OWN_FLAGS = frozenset({"--yes", "-y"})

# 需要转成清单主机名的 extra vars 键
_TARGET_KEYS = ("target", "src_host", "dest_host")


def _resolve_ansible_playbook() -> Optional[str]:
    """定位 ansible-playbook：只认 framework.yaml ``ansible.playbook_bin``。

    ``bin/ansible-bin`` 转接脚本兜底已移除：那与全局 ``~/bin/*221``、``
    ansible-current`` 软链构成三套并行机制，PATH 顺序一变就静默跑错版本。
    现在唯一权威是配置 + 软链，找不到就明确报错。
    """
    from common.ansible_ops import get_ansible_bin, is_executable

    binary = get_ansible_bin("playbook")
    return binary if is_executable(binary) else None


def _build_extra_vars(sub: str, positional: Sequence[str]) -> Dict[str, object]:
    """按子命令把位置参数转成 extra vars（调用方已校验数量）。"""
    if sub == "cmd":
        return {"target": positional[0], "cmd": " ".join(positional[1:])}
    if sub == "cfg":
        return {"target": positional[0], "config_path": positional[1]}
    if sub == "copy":
        return {
            "src_host": positional[0], "src_path": positional[1],
            "dest_host": positional[2], "dest_path": positional[3],
        }
    if sub == "fetch":
        return {
            "src_host": positional[0], "src_path": positional[1],
            "dest": "local", "dest_path": positional[2],
        }
    if sub == "clean":
        return {"target": positional[0], "clean_path": positional[1]}
    return {"target": positional[0], "src": positional[1], "dest": positional[2]}


def _normalize_targets(extra_vars: Dict[str, object]) -> Dict[str, object]:
    """把 target/src_host/dest_host 转成清单可匹配的名字（IP→别名，组名保留）。"""
    from common.host_target import normalize_host_token

    resolved = dict(extra_vars)
    for key in _TARGET_KEYS:
        if key in resolved:
            resolved[key] = normalize_host_token(str(resolved[key]))
    return resolved


def _run_playbook(sub: str, extra_vars: Dict[str, object]) -> int:
    """拼 ansible-playbook 命令行并执行。"""
    from common.ansible_ops import get_ansible_bin, get_ansible_env, get_inventory_file
    from common.paths import get_playbook_path

    playbook = get_playbook_path(_REMOTE_PLAYBOOKS[sub])
    if not os.path.isfile(playbook):
        sys.stderr.write("[!] playbook 不存在: {}\n".format(playbook))
        return 1

    binary = _resolve_ansible_playbook()
    if binary is None:
        sys.stderr.write(
            "[!] 找不到 ansible-playbook：framework.yaml ansible.playbook_bin={} "
            "不可执行（检查 /projects/venvs/ansible-current 软链）\n".format(
                get_ansible_bin("playbook")))
        return 1

    cmd: List[str] = [binary, playbook]

    inventory = get_inventory_file()
    # OCR 批次二十七：清单文件不存在时原先静默不带 -i，ansible 会回落到
    # /etc/ansible/hosts——默认清单里恰好有同名组（如 jar_a）时，playbook
    # 就在非预期主机上执行（cmd/clean/archive 属破坏性操作，尤为危险）。
    # 缺清单属于配置错误，显式报错退出而不是降级。
    if not os.path.isfile(inventory):
        sys.stderr.write(
            "[!] 清单文件不存在: {}（检查 framework.yaml inventory.base_path）\n".format(
                inventory))
        return 1
    cmd.extend(["-i", inventory])

    cmd.extend(["-e", json.dumps(extra_vars, ensure_ascii=False)])

    # OCR：完整 extra vars JSON 直接打 stdout——`xhm remote cfg host /path
    # password=xxx`、token=... 这类 k=v 会明文进终端与流水线日志。打印前
    # 统一走 redact_config 脱敏（config_line/config_block 等值整体打码）。
    from common.framework_config import redact_config
    _display_cmd = list(cmd)
    for _idx, _tok in enumerate(_display_cmd[:-1]):
        if _tok == "-e":
            _display_cmd[_idx + 1] = json.dumps(
                redact_config(extra_vars), ensure_ascii=False)
            break
    print("[*] {}".format(" ".join(_display_cmd)))

    # 输出要经管道转码（ansible 出 UTF-8，终端是 GBK），ansible 会因此认为
    # 自己不在 TTY 上而关掉颜色；终端场景显式打开，保持可读性。
    from common.framework_config import get as get_config
    from common.utils import run_command_streaming

    env = get_ansible_env()
    if sys.stdout.isatty():
        env.setdefault("ANSIBLE_FORCE_COLOR", "1")
    # 评审 L2：streaming 现在支持超时，避免 playbook 挂死永久阻塞
    # OCR 批次二十七：playbook_timeout 配空值（None）或带单位字符串时
    # int() 裸抛 TypeError/ValueError，把一次远程操作变成 traceback。
    # 与 common/ansible_ops._playbook_timeout 同口径：异常一律回 600。
    try:
        timeout = int(get_config("defaults", "playbook_timeout", 600) or 600)
    except (TypeError, ValueError):
        timeout = 600
    return run_command_streaming(cmd, env=env, timeout=timeout)


def run(argv: Sequence[str]) -> int:
    """``xhm remote`` 入口。

    Args:
        argv: 子命令及其参数（不含 ``remote`` 本身）

    Returns:
        进程退出码
    """
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(_REMOTE_USAGE)
        return 0 if argv else 2

    sub = argv[0]
    if sub not in _REMOTE_PLAYBOOKS:
        sys.stderr.write("[!] 未知子命令: {}\n\n{}".format(sub, _REMOTE_USAGE))
        return 2

    # OCR 批次二十四：先分离本入口的选项，再按子命令语义区分载荷与 k=v。
    # 原实现对全部 token 一刀切：startswith("-") 把 cmd 透传的 -l/-n 等
    # flag 静默丢弃（剩余位置参数不够时还会误报 usage）；"=" in arg 把
    # echo a=b、sh -c 'export X=1' 这类载荷误解析成 ansible extra vars。
    payload = [arg for arg in argv[1:] if arg not in _OWN_FLAGS]
    if sub in _KV_EXTRAS_SUBS:
        positional = [arg for arg in payload
                      if "=" not in arg or arg.startswith("-")]
        extras = [arg for arg in payload
                  if "=" in arg and not arg.startswith("-")]
    else:
        positional = payload
        extras = []

    if len(positional) < _MIN_ARGS[sub]:
        print(_REMOTE_USAGE)
        return 2

    extra_vars: Dict[str, object] = _build_extra_vars(sub, positional)
    for item in extras:
        key, _, value = item.partition("=")
        if key and key not in extra_vars:
            extra_vars[key] = value

    if sub == "clean":
        rc = _apply_clean_guard(extra_vars, argv)
        if rc is not None:
            return rc

    if sub == "archive":
        rc = _apply_archive_guard(extra_vars, argv)
        if rc is not None:
            return rc

    resolved = _normalize_targets(extra_vars)
    rc = _run_playbook(sub, resolved)
    _audit_remote(sub, resolved, rc)
    return rc


def _audit_remote(sub: str, extra_vars: Dict[str, object], rc: int) -> None:
    """记录一次远程操作审计（评审 H5）。

    旧实现整条 ``xhm remote`` 链路（cmd/clean/cfg/copy/fetch/archive）
    没有任何审计，恰恰是最高危的任意命令/删除通道，事后无法追溯。
    敏感键（含 pass/secret/token 等）先脱敏再落盘。
    """
    try:
        from common.audit import log_audit
        from common.framework_config import redact_config

        target = "-"
        for key in ("target", "src_host", "dest_host"):
            if extra_vars.get(key):
                target = str(extra_vars[key])
                break

        safe_vars = redact_config(extra_vars)
        log_audit(
            action="remote.{}".format(sub),
            target=target,
            command=json.dumps(safe_vars, ensure_ascii=False),
            ok=(rc == 0),
            detail="rc={}".format(rc),
        )
    except Exception as exc:  # 审计失败不阻塞主流程
        sys.stderr.write("[!] 审计写入失败（不影响主流程）: {}\n".format(exc))


# 删除源/清理时必须拒绝的系统与顶层目录（与 playbook 侧黑名单保持一致）
_DENY_EXACT_PATHS = frozenset({
    "/", "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot", "/dev",
    "/proc", "/sys", "/root", "/var", "/home", "/tmp", "/projects", "/app",
    "/data", "/opt",
})


def _apply_archive_guard(extra_vars: Dict[str, object], argv: Sequence[str]) -> Optional[int]:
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
    if normalized in _DENY_EXACT_PATHS:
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


def _apply_clean_guard(extra_vars: Dict[str, object], argv: Sequence[str]) -> Optional[int]:
    """clean 子命令的安全校验与确认策略（评审 P1-③ / P2-④）。

    - 参数含 shell 元字符或指向 log：直接拒绝（playbook 侧已是 argv 传参，
      这里再拦一道，避免 playbook 被改回 shell 写法时重新暴露）；
    - ``--yes``：跳过逐台 ``pause``；
    - 非交互（cron/CI）：自动跳过确认并提示，否则 playbook 会卡在等待输入。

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
        print("[i] 非交互环境，已自动跳过清理确认（等同 --yes）")
        skip_confirm = True
    extra_vars["confirm"] = "true" if skip_confirm else "false"
    return None
