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

# 兼容旧引用：tests/旧脚本按 ``remote_cmd._apply_clean_guard`` 取守卫。
# 守卫实现已移到 common/remote_ops.py（登记表挂载），下面两行只做别名再导出，
# 与 utils.py 门面同理——**不要被 ruff --fix 当成未使用导入删掉**。
from common.remote_ops import (
    apply_archive_guard as _apply_archive_guard,  # noqa: F401  门面再导出，勿删
)
from common.remote_ops import (
    apply_clean_guard as _apply_clean_guard,  # noqa: F401  门面再导出，勿删
)
from common.remote_ops import (
    get_remote_op,
    remote_ops_table,
    remote_usage,
)

# 兼容旧引用：子命令名 → ``common.ansible_ops`` 里登记的远程操作名。
# 真表在 ``common/remote_ops.py``（新增操作只在那里登记，本文件不用改）。
_REMOTE_OPS = remote_ops_table()

# 兼容旧引用：本入口认的子命令集合
_REMOTE_PLAYBOOKS = _REMOTE_OPS

# 本入口自己的选项（由 guard 从 argv 读取），不进入载荷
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


def _normalize_targets(extra_vars: Dict[str, object]) -> Dict[str, object]:
    """把 target/src_host/dest_host 转成清单可匹配的名字（IP→别名，组名保留）。"""
    from common.host_target import normalize_host_token

    resolved = dict(extra_vars)
    for key in _TARGET_KEYS:
        if key in resolved:
            resolved[key] = normalize_host_token(str(resolved[key]))
    return resolved


def _run_playbook(op, extra_vars: Dict[str, object]) -> int:
    """拼 ansible-playbook 命令行并执行。"""
    from common.ansible_ops import (
        get_ansible_bin,
        get_ansible_env,
        get_inventory_file,
        get_playbook_op_path,
    )

    playbook = get_playbook_op_path(op.playbook)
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
        print(remote_usage())
        return 0 if argv else 2

    sub = argv[0]
    op = get_remote_op(sub)
    if op is None:
        sys.stderr.write("[!] 未知子命令: {}\n\n{}".format(sub, remote_usage()))
        return 2

    # OCR 批次二十四：先分离本入口的选项，再按子命令语义区分载荷与 k=v。
    # 原实现对全部 token 一刀切：startswith("-") 把 cmd 透传的 -l/-n 等
    # flag 静默丢弃（剩余位置参数不够时还会误报 usage）；"=" in arg 把
    # echo a=b、sh -c 'export X=1' 这类载荷误解析成 ansible extra vars。
    # 「哪些子命令收 k=v」由登记表的 allow_kv_extras 决定，不再写死集合。
    payload = [arg for arg in argv[1:] if arg not in _OWN_FLAGS]
    if op.allow_kv_extras:
        positional = [arg for arg in payload
                      if "=" not in arg or arg.startswith("-")]
        extras = [arg for arg in payload
                  if "=" in arg and not arg.startswith("-")]
    else:
        positional = payload
        extras = []

    if len(positional) < op.min_args:
        print(remote_usage())
        return 2

    extra_vars: Dict[str, object] = op.build_extra_vars(positional)
    for item in extras:
        key, _, value = item.partition("=")
        if key and key not in extra_vars:
            extra_vars[key] = value

    # 安全校验钩子由登记表挂载（clean / archive 各自一份，新增操作自带即可）
    if op.guard is not None:
        rc = op.guard(extra_vars, argv)
        if rc is not None:
            return rc

    resolved = _normalize_targets(extra_vars)
    rc = _run_playbook(op, resolved)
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

