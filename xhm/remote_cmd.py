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

from __future__ import annotations

import json
import os
import sys
from typing import Sequence

from common.remote_ops import (
    REJECT_REASON_KEY,
    RemoteOp,
    get_remote_op,
    remote_ops_table,
    remote_usage,
)

# 兼容旧引用：tests/旧脚本按 ``remote_cmd._apply_clean_guard`` 取守卫。
# 守卫实现已移到 common/remote_ops.py（登记表挂载），下面两行只做别名再导出，
# 与 utils.py 门面同理——**不要被 ruff --fix 当成未使用导入删掉**。
from common.remote_ops import (
    apply_archive_guard as _apply_archive_guard,  # noqa: F401  门面再导出，勿删
)
from common.remote_ops import (
    apply_clean_guard as _apply_clean_guard,  # noqa: F401  门面再导出，勿删
)

# 兼容旧引用：子命令名 → ``common.ansible_ops`` 里登记的远程操作名。
# 真表在 ``common/remote_ops.py``（新增操作只在那里登记，本文件不用改）。
_REMOTE_OPS = remote_ops_table()

# 本入口自己的选项（由 guard 从 argv 读取），不进入载荷
_OWN_FLAGS = frozenset({"--yes", "-y"})

# 需要转成清单主机名的 extra vars 键
_TARGET_KEYS = ("target", "src_host", "dest_host")


def _resolve_ansible_playbook() -> str | None:
    """定位 ansible-playbook：只认 framework.yaml ``ansible.playbook_bin``。

    ``bin/ansible-bin`` 转接脚本兜底已移除：那与全局 ``~/bin/*221``、``
    ansible-current`` 软链构成三套并行机制，PATH 顺序一变就静默跑错版本。
    现在唯一权威是配置 + 软链，找不到就明确报错。
    """
    from common.ansible_ops import get_ansible_bin, is_executable

    binary = get_ansible_bin("playbook")
    return binary if is_executable(binary) else None


def _normalize_targets(extra_vars: dict[str, object]) -> dict[str, object]:
    """把 target/src_host/dest_host 转成清单可匹配的名字（IP→别名，组名保留）。"""
    from common.host_target import normalize_host_token

    resolved = dict(extra_vars)
    for key in _TARGET_KEYS:
        if key in resolved:
            resolved[key] = normalize_host_token(str(resolved[key]))
    return resolved


def _run_playbook(op: RemoteOp, extra_vars: dict[str, object]) -> int:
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
                get_ansible_bin("playbook")
            )
        )
        return 1

    cmd: list[str] = [binary, playbook]

    inventory = get_inventory_file()
    # OCR 批次二十七：清单文件不存在时原先静默不带 -i，ansible 会回落到
    # /etc/ansible/hosts——默认清单里恰好有同名组（如 jar_a）时，playbook
    # 就在非预期主机上执行（cmd/clean/archive 属破坏性操作，尤为危险）。
    # 缺清单属于配置错误，显式报错退出而不是降级。
    if not os.path.isfile(inventory):
        sys.stderr.write(
            "[!] 清单文件不存在: {}（检查 framework.yaml inventory.base_path）\n".format(inventory)
        )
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
            _display_cmd[_idx + 1] = json.dumps(redact_config(extra_vars), ensure_ascii=False)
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


def _split_own_flags(args: Sequence[str], *, guarded: bool, consume_flags: bool) -> list[str]:
    """按子命令语义剥离本入口自己的选项（``--yes`` / ``-y``）。

    只有带 guard 的子命令才认这两个选项，且总是只剥离**选项区**（首个
    位置参数之前）里的：这样 ``xhm remote cmd --yes all echo hi`` 的前导
    ``--yes`` 不会变成 target，而 ``xhm remote cmd host echo --yes`` 的载荷
    尾部 ``--yes`` 仍原样透传。

    ``consume_flags``（clean/archive/copy/fetch）额外剥离载荷尾部的
    ``--yes``/``-y``：这些子命令把它当自己的确认选项，留在载荷里会变成
    路径/目标参数（如 ``fetch a /src --yes`` 把文件抓到 ``--yes``）。

    Args:
        args: 子命令之后的原始参数
        guarded: 该子命令是否挂了安全 guard
        consume_flags: 是否把 ``--yes``/``-y`` 当本子命令自己的选项（全程剥离）

    Returns:
        过滤后的参数列表
    """
    if not guarded:
        return list(args)
    kept: list[str] = []
    in_option_region = True
    for arg in args:
        if arg in _OWN_FLAGS and (in_option_region or consume_flags):
            continue
        kept.append(arg)
        # k=v 额外变量仍属于选项区；第一个真正的目标/路径 token 结束选项区。
        if "=" not in arg:
            in_option_region = False
    return kept


def _split_payload(op: RemoteOp, argv: Sequence[str]) -> tuple[list[str], list[str]]:
    """按子命令语义把参数拆成位置参数与 k=v 额外变量。

    OCR 批次二十四：先分离本入口的选项，再按子命令语义区分载荷与 k=v。
    原实现对全部 token 一刀切：startswith("-") 把 cmd 透传的 -l/-n 等
    flag 静默丢弃（剩余位置参数不够时还会误报 usage）；"=" in arg 把
    echo a=b、sh -c 'export X=1' 这类载荷误解析成 ansible extra vars。
    「哪些子命令收 k=v」由登记表的 allow_kv_extras 决定，不再写死集合。

    后续遗留项：--yes/-y 只属于带 guard 的子命令，且只有把 --yes 当自己
    选项的子命令（clean/archive/copy/fetch，``RemoteOp.strips_own_flags``）
    会连同载荷尾部一起摘掉。cmd/cfg 也挂了 guard（广播目标校验），但
    ``remote cmd host echo --yes`` 的 --yes 是命令载荷，必须原样透传：
    它们只在选项区剥离前导 --yes，目标之后的 --yes 全部保留。
    """
    guarded = op.guard is not None
    consume_flags = guarded and op.strips_own_flags
    payload = _split_own_flags(argv[1:], guarded=guarded, consume_flags=consume_flags)
    if not op.allow_kv_extras:
        return payload, []
    positional = [arg for arg in payload if "=" not in arg or arg.startswith("-")]
    extras = [arg for arg in payload if "=" in arg and not arg.startswith("-")]
    return positional, extras


def _build_extra_vars(op: RemoteOp, positional: list[str], extras: list[str]) -> dict[str, object]:
    """调用登记表的 build_extra_vars，并按显式白名单合入命令行 k=v 额外变量。

    安全关键（F1）：Ansible ``-e`` extra vars 优先级高于 play ``vars:``，若任意
    ``k=v`` 都能进入 extra vars，调用方就能用 ``clean_deny_exact=x``、
    ``_src_norm=/etc``、``_cfg_allow_re=^/`` 等键覆盖 playbook 内部安全变量并
    绕过 clean/archive/cfg 守卫。因此这里在**进入 guard 之前**强制校验：
    key 必须以 ``key=value`` 形式给出、不得以 ``_`` 开头（保留给 CLI 放行标记
    与 playbook 内部变量）、必须在该操作登记的 ``allowed_kv_keys`` 白名单内，
    且不得覆盖位置参数已确定的键；任一不满足即抛 ValueError（run() 捕获后以
    rc=2 报错、写审计并中止，guard 永远不会看到被污染的 extra vars）。
    """
    extra_vars: dict[str, object] = op.build_extra_vars(positional)
    allowed = op.allowed_kv_keys if op.allow_kv_extras else frozenset()
    for item in extras:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise ValueError("额外变量格式非法: {!r}（应为 key=value）".format(item))
        if key.startswith("_"):
            raise ValueError("额外变量不允许覆盖下划线开头的内部/安全变量: {}".format(key))
        if key not in allowed:
            allowed_text = ", ".join(sorted(allowed)) or "（无）"
            raise ValueError(
                "额外变量 {} 不在允许列表中；{} 仅接受: {}".format(key, op.name, allowed_text)
            )
        if key in extra_vars:
            raise ValueError("额外变量 {} 与已确定的参数冲突".format(key))
        extra_vars[key] = value
    return extra_vars


def _find_invalid_target(extra_vars: dict[str, object]) -> str | None:
    """返回第一个空串 target 键（非法），全部合法时返回 None。"""
    for key in _TARGET_KEYS:
        if key in extra_vars and not str(extra_vars[key]).strip():
            return key
    return None


def _apply_guard(
    op: RemoteOp, sub: str, extra_vars: dict[str, object], argv: Sequence[str]
) -> int | None:
    """执行登记表挂载的安全校验钩子；拒绝/取消时写审计并返回退出码。"""
    if op.guard is None:
        return None
    rc = op.guard(extra_vars, argv)
    # guard 拒绝/取消时也会写审计：动作、目标、原因、退出码都要能追溯。
    # 原因由 guard 暂存在 REJECT_REASON_KEY，这里读走后删除，绝不进 playbook。
    reason = extra_vars.pop(REJECT_REASON_KEY, None)
    if rc is None:
        return None
    _audit_remote(
        sub,
        extra_vars,
        rc,
        detail="guard 拒绝 (rc={}): {}".format(rc, reason or "未说明原因"),
    )
    return rc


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

    positional, extras = _split_payload(op, argv)
    if len(positional) < op.min_args:
        print(remote_usage())
        _audit_remote(sub, {}, 2, detail="参数不足，未执行 (rc=2)")
        return 2

    try:
        extra_vars = _build_extra_vars(op, positional, extras)
    except ValueError as exc:
        # 参数语义错误（如 clean 位置参数过多）：给出明确原因而不是 traceback。
        sys.stderr.write("[!] {}\n".format(exc))
        print(remote_usage())
        _audit_remote(sub, {}, 2, detail="参数校验失败 (rc=2): {}".format(exc))
        return 2

    # 非法 target（空串）：playbook 会以空 hosts 运行或直接报错，这里提前拒绝
    # 并写审计（动作/原因/退出码可追溯）。
    invalid_target = _find_invalid_target(extra_vars)
    if invalid_target is not None:
        sys.stderr.write("[!] {} 不能为空\n".format(invalid_target))
        _audit_remote(
            sub,
            extra_vars,
            2,
            detail="非法 target: {} 为空 (rc=2)".format(invalid_target),
        )
        return 2

    # 安全校验钩子由登记表挂载（clean/archive/copy/fetch 各自一份，新增操作自带即可）
    guard_rc = _apply_guard(op, sub, extra_vars, argv)
    if guard_rc is not None:
        return guard_rc

    resolved = _normalize_targets(extra_vars)
    rc = _run_playbook(op, resolved)
    _audit_remote(sub, resolved, rc)
    return rc


def _audit_remote(
    sub: str, extra_vars: dict[str, object], rc: int, detail: str | None = None
) -> None:
    """记录一次远程操作审计（评审 H5 / 后续遗留项）。

    旧实现整条 ``xhm remote`` 链路（cmd/clean/cfg/copy/fetch/archive）
    没有任何审计，恰恰是最高危的任意命令/删除通道，事后无法追溯。
    现在 guard 拒绝、用户取消、参数错误也会落审计（``ok=False``，
    ``detail`` 记录原因与退出码）。敏感键（含 pass/secret/token 等）
    先脱敏再落盘。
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
            detail=detail if detail is not None else "rc={}".format(rc),
        )
    except Exception as exc:  # 审计失败不阻塞主流程
        sys.stderr.write("[!] 审计写入失败（不影响主流程）: {}\n".format(exc))
