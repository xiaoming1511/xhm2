#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生产只读 smoke 护栏：默认拒绝，不内置任何生产主机。

这是一个**手动运行**的运维自检脚本，不在 CI 中执行，也不由单元测试发现
（文件名不是 ``test_*.py``）。它只做只读探测：

- SSH：``true`` 与 ``uname -a``，单条命令超时 8 秒；
- Nacos：登录 + 指定应用的实例查询（复用 ``check_nacos`` 的生产实现）。

安全契约（三道闸门，全部满足才继续）：

1. ``XHM_PROD_SMOKE=1``；
2. 显式提供 ``XHM_PROD_HOSTS`` 逗号清单（没有默认值，空清单直接拒绝）；
3. 命令行 ``--confirm-hosts`` 与 ``XHM_PROD_HOSTS`` 完全一致。

任何一条不满足都打印明确原因并以退出码 2 拒绝，**不会发起任何连接**。
脚本不写文件、不改服务、不执行变更命令；日志与错误信息不打印口令、
token 或私钥。

运行示例（实际执行需主人授权并提供目标主机）::

    XHM_PROD_SMOKE=1 \\
    XHM_PROD_HOSTS="10.0.0.1,10.0.0.2" \\
    XHM_PROD_NACOS_APPS="app1,app2" \\
    NACOS_USER=nacos NACOS_PASS=****** \\
    python3 tests/smoke/prod_smoke_readonly.py --confirm-hosts "10.0.0.1,10.0.0.2"

退出码：0 全部通过；1 有检查失败；2 护栏拒绝执行。
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from common.ssh_utils import run_remote_command
from modules.monitor.check_nacos import check_nacos as nacos

REFUSED = 2
FAILED = 1
OK = 0

#: SSH 单条只读命令超时（要求 5-10 秒）
SSH_TIMEOUT = 8

REFUSAL_HINT = (
    "必须同时满足：XHM_PROD_SMOKE=1、XHM_PROD_HOSTS=<逗号清单>，"
    "并传 --confirm-hosts <与清单完全一致的值>。"
)


@dataclass(frozen=True)
class Targets:
    """通过护栏后的探测目标。"""

    hosts: tuple[str, ...]
    apps: tuple[str, ...]


def parse_hosts(raw: str | None) -> list[str]:
    """把逗号清单解析为去掉空白与空项的列表（保持原始顺序）。"""
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def resolve_targets(
    environ: dict[str, str], confirm_hosts: str | None
) -> tuple[Targets | None, str | None]:
    """校验三道闸门。

    Returns:
        ``(Targets, None)`` 表示允许执行；``(None, reason)`` 表示拒绝，
        reason 是可直接展示的原因。
    """
    if environ.get("XHM_PROD_SMOKE") != "1":
        return None, "XHM_PROD_SMOKE 未设置为 1"

    hosts = parse_hosts(environ.get("XHM_PROD_HOSTS"))
    if not hosts:
        return None, "XHM_PROD_HOSTS 为空或未设置（不内置任何默认主机）"

    confirmed = parse_hosts(confirm_hosts)
    if confirmed != hosts:
        return None, "--confirm-hosts 与 XHM_PROD_HOSTS 清单不一致"

    apps = parse_hosts(environ.get("XHM_PROD_NACOS_APPS"))
    return Targets(hosts=tuple(hosts), apps=tuple(apps)), None


def ssh_readonly_commands() -> tuple[tuple[str, str], ...]:
    """返回允许执行的 SSH 只读命令（标签, 命令）。

    刻意写死为白名单：脚本不接受任意远端命令，避免被当成通用执行器。
    """
    return (("ssh-true", "true"), ("ssh-uname", "uname -a"))


def _check_ssh(host: str, out) -> list[bool]:
    """对单台主机执行只读 SSH 探测。"""
    results: list[bool] = []
    for label, command in ssh_readonly_commands():
        ok, detail = run_remote_command(host, command, timeout=SSH_TIMEOUT)
        if ok:
            out("[+] {} {}: OK".format(host, label))
        else:
            # detail 可能包含 stderr；不包含任何凭据（SSH 命令本身无秘密）。
            out("[-] {} {}: 失败 ({})".format(host, label, detail[:200]))
        results.append(ok)
    return results


def _check_nacos(host: str, apps: tuple[str, ...], out) -> list[bool]:
    """登录 Nacos 并只读查询指定应用实例；不打印 token/口令。"""
    token, addr = nacos._login_nacos([host])
    if not token or not addr:
        out("[-] {} nacos-login: 失败".format(host))
        return [False]
    out("[+] {} nacos-login: OK ({})".format(host, addr))

    if not apps:
        out("[!] {} 未设置 XHM_PROD_NACOS_APPS，跳过实例查询".format(host))
        return [True]

    results: list[bool] = []
    for app in apps:
        app_name, ips, failed = nacos._query_one_app(addr, token, app)
        if failed:
            out("[-] {} nacos-query {}: 查询失败".format(host, app_name))
        else:
            out("[+] {} nacos-query {}: {} 个实例".format(host, app_name, len(ips)))
        results.append(not failed)
    return results


def run_checks(targets: Targets, out=print) -> int:
    """执行只读检查并返回退出码（0 全部通过，1 有失败）。"""
    out("[*] 生产只读 smoke：{} 台主机".format(len(targets.hosts)))
    results: list[bool] = []
    for host in targets.hosts:
        results.extend(_check_ssh(host, out))
        results.extend(_check_nacos(host, targets.apps, out))

    failed = results.count(False)
    if failed:
        out("[!] 完成：{} 项检查，{} 项失败".format(len(results), failed))
        return FAILED
    out("[+] 完成：{} 项检查全部通过".format(len(results)))
    return OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="生产只读 smoke 护栏（默认拒绝；实际执行需主人授权并提供目标）"
    )
    parser.add_argument(
        "--confirm-hosts",
        default="",
        help="必须与 XHM_PROD_HOSTS 的逗号清单完全一致，用于二次确认",
    )
    args = parser.parse_args(argv)

    targets, reason = resolve_targets(os.environ, args.confirm_hosts)
    if targets is None:
        print("[!] 拒绝执行生产只读 smoke: {}".format(reason), file=sys.stderr)
        print("    {}".format(REFUSAL_HINT), file=sys.stderr)
        return REFUSED

    return run_checks(targets)


if __name__ == "__main__":
    sys.exit(main())
