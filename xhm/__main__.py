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
3. **内置命令**：help / version / config / env / services / code_quality / impact / remote / search
   由本文件直接实现，不依赖业务模块。

脚本模式（crontab）不受影响：直接 ``python3 模块路径.py`` 时本文件不参与。
"""

from __future__ import annotations

import importlib
import json
import sys
from dataclasses import dataclass, field
from typing import Callable, NamedTuple, Sequence

from common.cli import get_command
from common.command_catalog import (
    all_command_names,
    commands_in_group,
    get_command_spec,
    group_order,
    iter_commands,
)

# 命令规格：(命令, 别名, 分组, 说明, 模块导入路径 | None=内置)
# 唯一来源是 common.command_catalog：加命令只改那里 + 模块底部一行自注册，
# 本文件不再维护第二份表（原先别名/说明在 __main__ 与各模块里各写一遍，
# 两处不一致时 help 显示一个名字、路由认另一个名字）。
_SPEC: tuple[tuple[str, Sequence[str], str, str, str | None], ...] = tuple(
    (item.name, item.aliases, item.group, item.help_text, item.module) for item in iter_commands()
)

# 命令名 -> 规格；别名 -> 正式命令名
_BY_NAME: dict[str, tuple[str, Sequence[str], str, str, str | None]] = {
    item[0]: item for item in _SPEC
}
_ALIASES: dict[str, str] = {alias: item[0] for item in _SPEC for alias in item[1]}

_GROUP_ORDER = group_order()


def _pad(text: str, width: int) -> str:
    """右侧补空格到指定显示宽度（实现见 ``common.terminal_ui.pad_text``）。"""
    from common.terminal_ui import pad_text

    return pad_text(text, width)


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
    重设是幂等的。实现唯一来源是 :func:`common.text.align_stdio_encoding`。
    """
    from common.text import align_stdio_encoding

    align_stdio_encoding()


def _print_command_detail(name: str) -> int:
    """打印单条命令详情；未知命令写 stderr 并返回退出码 2。"""
    spec = get_command_spec(name)
    if spec is None:
        sys.stderr.write("[!] 未知命令: {}\n".format(name))
        return 2
    print("{} — {}".format(spec.name, spec.help_text))
    if spec.aliases:
        print("别名: {}".format(", ".join(spec.aliases)))
    if spec.module:
        print("模块: {}".format(spec.module))
    print("\n详细参数请执行: xhm {} --help".format(spec.name))
    return 0


def _print_grouped_commands() -> None:
    """按分组顺序打印全部命令表（空分组跳过）。"""
    for group in _GROUP_ORDER:
        rows = commands_in_group(group)
        if not rows:
            continue
        print(group)
        for spec in rows:
            label = spec.name if not spec.aliases else "{}, {}".format(spec.name, spec.aliases[0])
            print("  {} {}".format(_pad(label, 30), spec.help_text))
        print()


def _cmd_help(argv: Sequence[str]) -> int:
    """打印分组命令表。

    支持三个查询开关（供补全脚本与自检使用，都不需要导入业务模块以外的
    额外状态）：

    - ``--commands``：输出全部补全候选（命令名+别名，空格分隔），
      ``completions/xhm.bash`` 现取，避免第三份静态命令表过期；
    - ``--check``：校验「命令目录 vs 模块自注册」是否一致；
    - ``<命令名>``：打印单条命令详情。
    """
    if argv and str(argv[0]) in ("--commands", "--names"):
        print(" ".join(all_command_names()))
        return 0
    if argv and str(argv[0]) == "--check":
        return _check_catalog()

    if argv and not str(argv[0]).startswith("-"):
        return _print_command_detail(argv[0])

    print("xhm 自动化运维框架 {}".format(_version()))
    print("用法: xhm <command> [args...]\n")

    _print_grouped_commands()

    print("提示: `xhm <command> --help` 查看单个命令的完整参数。")
    print("      脚本模式等价于 `python3 <模块路径>.py <args>`，参数完全一致。")
    return 0


def _check_catalog(argv: Sequence[str] = ()) -> int:
    """校验命令目录与业务模块自注册是否一致。

    命令名/别名/说明现在只在 :mod:`common.command_catalog` 维护，但模块仍要
    自己 ``register_module_entry(...)``——漏调用时 ``xhm help`` 里能看到命令、
    执行却报「模块未注册」。这个自检把这类静默漂移变成一条可见的失败。
    """
    from common.cli import list_commands, resolve_command

    problems: list[str] = []
    for spec in iter_commands():
        if not spec.module:
            continue
        try:
            importlib.import_module(spec.module)
        except ImportError as exc:
            problems.append("模块导入失败: {} ({})".format(spec.module, exc))
            continue
        if get_command(spec.name) is None:
            problems.append(
                "命令未自注册: {}（模块 {} 缺少 register_module_entry）".format(
                    spec.name, spec.module
                )
            )
        for alias in spec.aliases:
            if resolve_command(alias) != spec.name:
                problems.append(
                    "别名路由不一致: {} -> {}（应为 {}）".format(
                        alias, resolve_command(alias), spec.name
                    )
                )

    known = {spec.name for spec in iter_commands()}
    for name in list_commands():
        if name not in known:
            problems.append("命令未登记到 command_catalog: {}".format(name))

    if problems:
        for line in problems:
            sys.stderr.write("[!] {}\n".format(line))
        return 1
    print("[OK] 命令目录与模块自注册一致（{} 个命令）".format(len(known)))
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

    print("{} {} {} {}".format(_pad("前缀", 12), _pad("策略", 20), _pad("说明", 14), "键名"))
    print("-" * 64)
    for key, item in services.items():
        prefix = str(item.get("prefix", ""))
        strategy = str(item.get("strategy", ""))
        desc = str(item.get("description", ""))
        print("{} {} {} {}".format(_pad(prefix, 12), _pad(strategy, 20), _pad(desc, 14), key))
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

                print(
                    yaml.safe_dump(
                        redact_config(config),
                        allow_unicode=True,
                        sort_keys=False,
                        default_flow_style=False,
                    )
                )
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
    # `xhm config --json` 的 stdout 必须是可直接 json.loads / jq 的纯 JSON：
    # 校验结论改走 stderr，否则 JSON 后面追加一行 "[OK] ..." 会破坏可解析性。
    stream = sys.stderr if as_json and not validate_only else sys.stdout
    if ok:
        stream.write("[OK] 配置校验通过\n")
        return 0
    stream.write("[!] 配置校验发现 {} 处问题\n".format(len(errors)))
    stream.write(format_validation_errors(errors) + "\n")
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
        print(
            json.dumps(
                {rule: [issue.__dict__ for issue in issues] for rule, issues in results.items()},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(report)

    total = sum(len(issues) for issues in results.values())
    return 1 if total else 0


class _SearchArgs(NamedTuple):
    """``xhm search`` 的解析结果。"""

    hosts: list[str]
    keyword: str
    log_path: str
    pattern: str
    recent: int
    max_lines: int


def _parse_search_int_option(argv: Sequence[str], index: int, arg: str) -> tuple[int | None, int]:
    """解析 ``--recent`` / ``--lines`` 的整数参数。

    Returns:
        ``(值, 0)`` 表示成功；``(None, 2)`` 表示参数非法（已写 stderr）。
    """
    # 评审：int() 裸抛——`xhm search foo --recent abc` 直接 traceback
    # 而不是用法提示。坏值按 usage 错误处理（exit 2）。
    try:
        return int(argv[index + 1]), 0
    except ValueError:
        sys.stderr.write("[!] {} 需要整数参数: {}\n".format(arg, argv[index + 1]))
        return None, 2


@dataclass
class _SearchArgsBuilder:
    """``_parse_search_args`` 的可变中间状态，最终转成 ``_SearchArgs``。"""

    hosts: list[str] = field(default_factory=list)
    keyword: str = ""
    log_path: str = "/"
    pattern: str = "*.log"
    recent: int = 0
    max_lines: int = 500

    def build(self) -> _SearchArgs:
        return _SearchArgs(
            self.hosts, self.keyword, self.log_path, self.pattern, self.recent, self.max_lines
        )


_SearchOptionHandler = Callable[[Sequence[str], int, _SearchArgsBuilder], tuple[int, int] | None]


def _consume_host_option(
    argv: Sequence[str], index: int, state: _SearchArgsBuilder
) -> tuple[int, int] | None:
    """消费 ``--host H1[,H2]``；下一个 token 是旗标时按缺值处理、不消费。"""
    if index + 1 >= len(argv) or argv[index + 1].startswith("-"):
        # OCR 批次二十七：解析器原先无条件吞掉下一个 token 当值——
        # `xhm search foo --host --json` 会把 hosts 设成 ['--json'] 并
        # 丢掉 --json 开关，随后对假主机发起检索。下一个 token 是
        # 旗标时按缺值处理，交由后续的未知旗标/缺值检查报错。
        return None
    state.hosts.extend(part.strip() for part in argv[index + 1].split(",") if part.strip())
    return index + 2, 0


def _consume_value_option(
    argv: Sequence[str], index: int, state: _SearchArgsBuilder
) -> tuple[int, int] | None:
    """消费 ``--path VALUE`` / ``--pattern VALUE``，按参数名写入对应字段。"""
    if index + 1 >= len(argv):
        return None
    if argv[index] == "--path":
        state.log_path = argv[index + 1]
    else:
        state.pattern = argv[index + 1]
    return index + 2, 0


def _consume_int_option(
    argv: Sequence[str], index: int, state: _SearchArgsBuilder
) -> tuple[int, int] | None:
    """消费 ``--recent N`` / ``--lines N``；非法整数把退出码原样带回。"""
    if index + 1 >= len(argv):
        return None
    value, rc = _parse_search_int_option(argv, index, argv[index])
    if value is None:
        return index, rc
    if argv[index] == "--recent":
        state.recent = value
    else:
        state.max_lines = value
    return index + 2, 0


_SEARCH_OPTION_HANDLERS: dict[str, _SearchOptionHandler] = {
    "--host": _consume_host_option,
    "--path": _consume_value_option,
    "--pattern": _consume_value_option,
    "--recent": _consume_int_option,
    "--lines": _consume_int_option,
}


def _consume_search_option(
    argv: Sequence[str], index: int, state: _SearchArgsBuilder
) -> tuple[int, int] | None:
    """按参数名分派到对应的消费函数；不是已知选项时返回 ``None``。"""
    handler = _SEARCH_OPTION_HANDLERS.get(argv[index])
    if handler is None:
        return None
    return handler(argv, index, state)


def _parse_search_args(argv: Sequence[str]) -> tuple[_SearchArgs | None, int]:
    """解析 ``xhm search`` 的参数；失败时已写 stderr 并返回退出码 2。"""
    state = _SearchArgsBuilder()
    index = 0
    while index < len(argv):
        consumed = _consume_search_option(argv, index, state)
        if consumed is not None:
            index, rc = consumed
            if rc:
                return None, rc
            continue
        arg = argv[index]
        if not arg.startswith("-") and not state.keyword:
            state.keyword = arg
        index += 1

    if not state.keyword or not state.hosts:
        sys.stderr.write(
            "用法: xhm search <关键字> --host H1[,H2] [--path /logs] "
            "[--pattern '*.log'] [--recent 分钟] [--lines N] [--json]\n"
        )
        return None, 2
    return state.build(), 0


def _cmd_search(argv: Sequence[str]) -> int:
    """跨主机并行日志检索。"""
    from common.log_search import search_logs_parallel

    args, rc = _parse_search_args(argv)
    if args is None:
        return rc

    results = search_logs_parallel(
        args.hosts,
        args.keyword,
        args.log_path,
        args.pattern,
        recent_minutes=args.recent,
        max_lines=args.max_lines,
    )

    if "--json" in argv:
        print(
            json.dumps(
                {host: {"ok": ok, "output": out} for host, (ok, out) in results.items()},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        for host, (ok, out) in results.items():
            print("\n===== {} ({}) =====".format(host, "OK" if ok else "失败"))
            print(out.rstrip() or "(无输出)")
    return 0 if all(ok for ok, _ in results.values()) else 1


def _cmd_impact(argv: Sequence[str]) -> int:
    """列出某个底层符号的全部调用点（实现见 xhm/impact.py）。"""
    from xhm.impact import run

    return run(list(argv))


def _cmd_remote(argv: Sequence[str]) -> int:
    """远程操作（实现见 xhm/remote_cmd.py）。"""
    from xhm.remote_cmd import run

    return run(argv)


_BUILTINS: dict[str, Callable[[Sequence[str]], int]] = {
    "help": _cmd_help,
    "version": _cmd_version,
    "services": _cmd_services,
    "config": _cmd_config,
    "env": _cmd_env,
    "code_quality": _cmd_code_quality,
    "impact": _cmd_impact,
    "search": _cmd_search,
    "remote": _cmd_remote,
}


# ------------------------------------------------------------------ 业务分发
def _run_module(command: str, module_path: str, argv: Sequence[str]) -> int:
    """导入业务模块（触发自注册）并调用其已注册的 handler。"""
    try:
        importlib.import_module(module_path)
    except ImportError as exc:
        sys.stderr.write("[!] 无法加载模块 {}: {}\n".format(module_path, exc))
        return 1

    handler = get_command(command)
    if handler is None:
        sys.stderr.write(
            "[!] 模块 {} 未注册命令 '{}'（检查该文件的 register_module_entry）\n".format(
                module_path, command
            )
        )
        return 1

    result = handler(list(argv))
    return result if isinstance(result, int) else 0


def main(argv: Sequence[str] | None = None) -> int:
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
