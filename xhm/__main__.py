#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""xhm 统一命令行入口（包模式：``python -m xhm <command> [args...]``）。

设计要点
--------
1. **按需导入**：help/version 不触碰任何业务模块，因此单个模块损坏不会导致
   整个 CLI 不可用；执行具体命令时才 import 目标模块。
2. **自注册兼容**：业务模块被导入时自行调用 ``register_module_entry``，本入口
   随后从 ``common.cli`` 注册表取 handler，参数经 sys.argv 透传，行为与
   ``python3 modules/xxx.py`` 脚本模式完全一致。
3. **内置命令**：help / version / config / env / services / code_quality / remote / search
   由本文件直接实现，不依赖业务模块。

脚本模式（crontab）不受影响：直接 ``python3 模块路径.py`` 时本文件不参与。
"""
from __future__ import annotations

import contextlib
import importlib
import json
import os
import sys
import unicodedata
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from common.cli import get_command

# 命令规格：(命令, 别名, 分组, 说明, 模块导入路径 | None=内置)
_SPEC: Tuple[Tuple[str, Sequence[str], str, str, Optional[str]], ...] = (
    ("monitor", (), "监控", "进程监控（jar/nginx/redis/nacos）",
     "modules.monitor.process_monitor.monitor"),
    ("check-nacos", ("nacos",), "监控", "Nacos 实例/配置一致性巡检",
     "modules.monitor.check_nacos.check_nacos"),
    ("check-nginx", ("nginx",), "监控", "Nginx 进程与端口存活检测",
     "modules.monitor.check_nginx.check_nginx"),
    ("check-files", ("filecheck",), "监控", "文件存在性监控（配置驱动）",
     "modules.monitor.file_check_monitor.check_files"),
    ("dispatch", (), "监控", "并发监控调度分发",
     "modules.monitor.dispatch_monitor.dispatch_monitor"),
    ("sql-execute", ("sql",), "数据", "SQL / ClickHouse 批量执行导出",
     "modules.sql.execute_sql.execute_sql"),
    ("sql-query", ("query",), "数据", "业务参数开关查询/修改",
     "modules.sql.queryAndUpdate_sql"),
    ("dpzs", (), "数据", "DPZS 数据报表（v1/v2/v3/collect）",
     "modules.report.dpzs_data.dpzs"),
    ("deploy-beifen", ("beifen",), "部署", "JAR 包增量部署（MD5 校验）",
     "modules.deploy.beifen.beifen"),
    ("deploy-sync", ("sync",), "部署", "多主机并行 rsync 分发",
     "modules.deploy.deploy_sync.deploy_sync"),
    ("deploy-ansible", ("ansible",), "部署", "Ansible JAR 服务管理",
     "modules.deploy.run_ansible.run_ansible"),
    ("alert", (), "告警", "监控结果扫描与短信告警",
     "modules.alert.sendsms.alert"),
    ("service", ("svc",), "工具", "统一服务管理（Nacos/Nginx/Redis）",
     "modules.tools.manage_service"),
    ("remote", (), "工具", "远程操作（cmd/cfg/copy/fetch/clean/archive）", None),
    ("search", (), "工具", "跨主机日志关键字检索", None),
    ("config", (), "工具", "查看/校验框架配置（--validate）", None),
    ("env", ("doctor",), "工具", "运行环境自检（ansible/清单/locale）", None),
    ("services", (), "工具", "列出监控服务类型", None),
    ("code_quality", (), "工具", "仓库代码质量静态检查", None),
    ("menu-hshyj", ("hshyj",), "菜单", "应急参数管理菜单",
     "menus.hshyj.hshyj"),
    ("menu-hshsz", ("hshsz",), "菜单", "应用上载菜单",
     "menus.hshsz.hshsz"),
    ("menu-ch", ("chq",), "菜单", "常用 ClickHouse 查询（nycx / nyshowerror）",
     "menus.ch_query.ch_query"),
    ("help", (), "内置", "显示本帮助", None),
    ("version", (), "内置", "显示版本号", None),
)

# 命令名 -> 规格；别名 -> 正式命令名
_BY_NAME: Dict[str, Tuple[str, Sequence[str], str, str, Optional[str]]] = {
    item[0]: item for item in _SPEC
}
_ALIASES: Dict[str, str] = {
    alias: item[0] for item in _SPEC for alias in item[1]
}

_GROUP_ORDER = ("监控", "数据", "部署", "告警", "工具", "菜单", "内置")

def _display_width(text: str) -> int:
    """按终端显示宽度计算字符串长度（中文/全角记 2 列）。"""
    width = 0
    for char in text:
        width += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return width


def _pad(text: str, width: int) -> str:
    """右侧补空格到指定显示宽度。"""
    return text + " " * max(0, width - _display_width(text))


def _version() -> str:
    """返回框架版本号（读 xhm/version.py）。"""
    try:
        from xhm.version import __version__
    except ImportError:  # 极端情况下包壳不可用
        return "unknown"
    return __version__


# ------------------------------------------------------------------ 内置命令
def _align_stdio_encoding() -> None:
    """让 stdout/stderr 跟随生产终端编码（默认 GBK）。

    ``common`` 包初始化时也会做一次同样的对齐，但那只在 ``common`` 被导入时生效；
    入口层再设一遍的好处是：即使 ``common/__init__.py`` 是旧版本（没有该逻辑），
    或者未来有子命令在导入 ``common`` 之前就产生输出，CLI 仍按 GBK 输出。
    重设是幂等的，不会影响已对齐的流。需要 UTF-8 时用
    ``XHM_PYTHONIO_ENCODING=utf-8`` 覆盖。
    """
    encoding = (os.environ.get("XHM_PYTHONIO_ENCODING") or "gbk").strip()
    if not encoding or encoding.lower().replace("_", "-") in ("utf-8", "utf8"):
        return
    for stream in (sys.stdout, sys.stderr):
        # 评审：LookupError（未知编码名，如 XHM_PYTHONIO_ENCODING=gb2312x）
        # 不在抑制列表里，无效 codec 会在启动时直接抛 traceback——违背本
        # 函数 best-effort 的定位。
        with contextlib.suppress(AttributeError, ValueError, LookupError, OSError):
            stream.reconfigure(encoding=encoding, errors="replace")


def _cmd_help(argv: Sequence[str]) -> int:
    """打印分组命令表。"""
    if argv and not str(argv[0]).startswith("-"):
        target = _ALIASES.get(argv[0], argv[0])
        item = _BY_NAME.get(target)
        if item is None:
            sys.stderr.write("[!] 未知命令: {}\n".format(argv[0]))
            return 2
        print("{} — {}".format(item[0], item[3]))
        if item[1]:
            print("别名: {}".format(", ".join(item[1])))
        if item[4]:
            print("模块: {}".format(item[4]))
        print("\n详细参数请执行: xhm {} --help".format(item[0]))
        return 0

    print("xhm 自动化运维框架 {}".format(_version()))
    print("用法: xhm <command> [args...]\n")

    for group in _GROUP_ORDER:
        rows = [item for item in _SPEC if item[2] == group]
        if not rows:
            continue
        print(group)
        for name, aliases, _, help_text, _module in rows:
            label = name if not aliases else "{}, {}".format(name, aliases[0])
            print("  {} {}".format(_pad(label, 30), help_text))
        print()

    print("提示: `xhm <command> --help` 查看单个命令的完整参数。")
    print("      脚本模式等价于 `python3 <模块路径>.py <args>`，参数完全一致。")
    return 0


def _cmd_version(argv: Sequence[str]) -> int:
    """打印版本号。"""
    print(_version())
    return 0


def _cmd_services(argv: Sequence[str]) -> int:
    """列出 framework.yaml 中注册的监控服务类型。"""
    from common.framework_config import get_services

    services = get_services()
    if not services:
        print("[!] framework.yaml 未配置 monitor.services")
        return 1

    as_json = "--json" in argv
    if as_json:
        print(json.dumps(services, ensure_ascii=False, indent=2))
        return 0

    print("{} {} {} {}".format(
        _pad("前缀", 12), _pad("策略", 20), _pad("说明", 14), "键名"))
    print("-" * 64)
    for key, item in services.items():
        prefix = str(item.get("prefix", ""))
        strategy = str(item.get("strategy", ""))
        desc = str(item.get("description", ""))
        print("{} {} {} {}".format(
            _pad(prefix, 12), _pad(strategy, 20), _pad(desc, 14), key))
    return 0


def _cmd_config(argv: Sequence[str]) -> int:
    """展示脱敏后的框架配置，或仅做 schema 校验。"""
    from common.framework_config import load_config, redact_config

    config = load_config()
    as_json = "--json" in argv
    validate_only = "--validate" in argv

    if not validate_only:
        if as_json:
            print(json.dumps(redact_config(config), ensure_ascii=False, indent=2))
        else:
            try:
                import yaml
                print(yaml.safe_dump(
                    redact_config(config), allow_unicode=True,
                    sort_keys=False, default_flow_style=False))
            except ImportError:
                print(json.dumps(redact_config(config), ensure_ascii=False, indent=2))
            # OCR 批次二十七：生效路径明细只在人类可读分支输出——原先无条件
            # 追加在 stdout，`xhm config --json` 的输出不再是合法 JSON，
            # 无法直接进 jq/json.loads。
            from xhm.diagnostics import print_resolved_paths
            print_resolved_paths()

    from common.config_validator import (
        format_validation_errors,
        validate_config_dict,
    )

    ok, errors = validate_config_dict(config)
    if ok:
        print("[OK] 配置校验通过")
        return 0
    print("[!] 配置校验发现 {} 处问题".format(len(errors)))
    print(format_validation_errors(errors))
    return 1


def _cmd_env(argv: Sequence[str]) -> int:
    """运行环境自检：仓库根 / 解释器 / locale / ansible / 清单（只读）。"""
    from xhm.env_check import run

    return run(list(argv))


def _cmd_code_quality(argv: Sequence[str]) -> int:
    """运行仓库代码质量检查。"""
    from common.code_quality import check_code_quality, format_quality_report

    path = ""
    for arg in argv:
        if not arg.startswith("-"):
            path = arg
            break
    results = check_code_quality(path or None)
    report = format_quality_report(results)

    if "--json" in argv:
        print(json.dumps(
            {rule: [issue.__dict__ for issue in issues]
             for rule, issues in results.items()},
            ensure_ascii=False, indent=2))
    else:
        print(report)

    total = sum(len(issues) for issues in results.values())
    return 1 if total else 0


def _cmd_search(argv: Sequence[str]) -> int:
    """跨主机并行日志检索。"""
    from common.log_search import search_logs_parallel

    hosts: List[str] = []
    keyword = ""
    log_path = "/"
    pattern = "*.log"
    recent = 0
    max_lines = 500
    as_json = "--json" in argv

    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--host" and index + 1 < len(argv) \
                and not argv[index + 1].startswith("-"):
            # OCR 批次二十七：解析器原先无条件吞掉下一个 token 当值——
            # `xhm search foo --host --json` 会把 hosts 设成 ['--json'] 并
            # 丢掉 --json 开关，随后对假主机发起检索。下一个 token 是
            # 旗标时按缺值处理，交由后续的未知旗标/缺值检查报错。
            hosts.extend(part.strip() for part in argv[index + 1].split(",") if part.strip())
            index += 2
            continue
        if arg == "--path" and index + 1 < len(argv):
            log_path = argv[index + 1]
            index += 2
            continue
        if arg == "--pattern" and index + 1 < len(argv):
            pattern = argv[index + 1]
            index += 2
            continue
        if arg in ("--recent", "--lines") and index + 1 < len(argv):
            # 评审：int() 裸抛——`xhm search foo --recent abc` 直接 traceback
            # 而不是用法提示。坏值按 usage 错误处理（exit 2）。
            try:
                value = int(argv[index + 1])
            except ValueError:
                sys.stderr.write("[!] {} 需要整数参数: {}\n".format(
                    arg, argv[index + 1]))
                return 2
            if arg == "--recent":
                recent = value
            else:
                max_lines = value
            index += 2
            continue
        if arg.startswith("-"):
            index += 1
            continue
        if not keyword:
            keyword = arg
        index += 1

    if not keyword or not hosts:
        sys.stderr.write(
            "用法: xhm search <关键字> --host H1[,H2] [--path /logs] "
            "[--pattern '*.log'] [--recent 分钟] [--lines N] [--json]\n")
        return 2

    results = search_logs_parallel(
        hosts, keyword, log_path, pattern,
        recent_minutes=recent, max_lines=max_lines,
    )

    if as_json:
        print(json.dumps(
            {host: {"ok": ok, "output": out}
             for host, (ok, out) in results.items()},
            ensure_ascii=False, indent=2))
    else:
        for host, (ok, out) in results.items():
            print("\n===== {} ({}) =====".format(host, "OK" if ok else "失败"))
            print(out.rstrip() or "(无输出)")
    return 0 if all(ok for ok, _ in results.values()) else 1


def _cmd_remote(argv: Sequence[str]) -> int:
    """远程操作（实现见 xhm/remote_cmd.py）。"""
    from xhm.remote_cmd import run

    return run(argv)


_BUILTINS: Dict[str, Callable[[Sequence[str]], int]] = {
    "help": _cmd_help,
    "version": _cmd_version,
    "services": _cmd_services,
    "config": _cmd_config,
    "env": _cmd_env,
    "code_quality": _cmd_code_quality,
    "search": _cmd_search,
    "remote": _cmd_remote,
}


# ------------------------------------------------------------------ 业务分发
def _run_module(command: str, module_path: str, argv: Sequence[str]) -> int:
    """导入业务模块（触发自注册）并调用其已注册的 handler。"""
    try:
        importlib.import_module(module_path)
    except ImportError as exc:
        sys.stderr.write(
            "[!] 无法加载模块 {}: {}\n".format(module_path, exc))
        return 1

    handler = get_command(command)
    if handler is None:
        sys.stderr.write(
            "[!] 模块 {} 未注册命令 '{}'（检查该文件的 register_module_entry）\n"
            .format(module_path, command))
        return 1

    result = handler(list(argv))
    return result if isinstance(result, int) else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI 主入口。"""
    _align_stdio_encoding()
    args = list(sys.argv[1:] if argv is None else argv)

    if not args:
        return _cmd_help([])

    raw = args[0]
    command = _ALIASES.get(raw, raw)
    spec = _BY_NAME.get(command)

    if spec is None:
        sys.stderr.write("[!] 未知命令: {}\n".format(raw))
        sys.stderr.write("    可用命令见 `xhm help`\n")
        return 2

    rest = args[1:]
    builtin = _BUILTINS.get(command)
    if builtin is not None:
        return builtin(rest)

    module_path = spec[4]
    if module_path is None:
        sys.stderr.write("[!] 命令 {} 缺少实现\n".format(command))
        return 1
    return _run_module(command, module_path, rest)


if __name__ == "__main__":
    sys.exit(main())
