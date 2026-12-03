#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cli.py - 命令注册框架

提供命令注册装饰器和命令查找功能，替代硬编码的命令映射。
"""

import sys
from typing import Any, Callable, Dict, List, Optional

# 全局命令注册表
_COMMANDS: Dict[str, Callable] = {}
_COMMAND_ALIASES: Dict[str, str] = {}
_COMMAND_HELP: Dict[str, str] = {}


def register_command(
    name: str,
    aliases: Optional[List[str]] = None,
    help_text: str = "",
) -> Callable:
    """
    命令注册装饰器

    用法::

        @register_command("monitor", aliases=["mon"], help_text="运行监控")
        def cmd_monitor(args):
            ...

    Args:
        name: 命令名称
        aliases: 命令别名列表
        help_text: 命令帮助文本

    Returns:
        装饰器函数
    """

    def decorator(func: Callable) -> Callable:
        """装饰器：注册命令到全局注册表"""
        _COMMANDS[name] = func
        _COMMAND_HELP[name] = help_text

        if aliases:
            for alias in aliases:
                # OCR 批次二十五：注册冲突必须在导入期暴露——别名先于
                # 真名被 get_command/resolve_command 命中，静默覆盖会让
                # 原本合法的命令被重定向到别的 handler。
                if alias in _COMMANDS:
                    raise ValueError(
                        "命令别名 {!r} 与已有命令名冲突（注册 {} 时）".format(alias, name)
                    )
                existing = _COMMAND_ALIASES.get(alias)
                if existing is not None and existing != name:
                    raise ValueError(
                        "命令别名 {!r} 已被命令 {} 占用（注册 {} 时）".format(alias, existing, name)
                    )
                _COMMAND_ALIASES[alias] = name

        return func

    return decorator


def get_command(name: str) -> Optional[Callable]:
    """
    获取命令处理函数

    Args:
        name: 命令名称或别名

    Returns:
        命令处理函数，如果不存在则返回 None
    """
    # 首先检查是否是别名
    real_name = _COMMAND_ALIASES.get(name, name)
    return _COMMANDS.get(real_name)


def resolve_command(name: str) -> str:
    """
    解析命令别名到真实命令名

    Args:
        name: 命令名称或别名

    Returns:
        真实命令名称
    """
    return _COMMAND_ALIASES.get(name, name)


def list_commands() -> Dict[str, str]:
    """
    列出所有已注册的命令

    Returns:
        {命令名: 帮助文本} 字典
    """
    return _COMMAND_HELP.copy()


def get_all_commands() -> Dict[str, Callable]:
    """
    获取所有已注册的命令

    Returns:
        {命令名: 处理函数} 字典
    """
    return _COMMANDS.copy()


class ParsedArgs:
    """解析后的参数"""

    def __init__(self, command: str, args: Dict[str, Any]) -> None:
        """初始化解析结果

        Args:
            command: 命令名称
            args: 解析后的参数字典
        """
        self.command = command
        self._args = args

    def __getattr__(self, name: str) -> Any:
        """获取参数值

        Args:
            name: 参数名

        Returns:
            参数值，不存在则返回 None
        """
        if name.startswith("_"):
            return super().__getattribute__(name)
        return self._args.get(name)


class XhmParser:
    """命令行参数解析器"""

    def __init__(self, description: str = "xhm 自动化运维框架") -> None:
        """
        初始化解析器

        Args:
            description: 框架描述
        """
        self.description = description
        self._commands: Dict[str, Dict[str, Any]] = {}

    def add_command(
        self,
        name: str,
        help_text: str,
        handler: Callable,
        arguments: Optional[List[Dict[str, Any]]] = None,
        aliases: Optional[List[str]] = None,
    ) -> None:
        """
        添加命令

        Args:
            name: 命令名称
            help_text: 命令帮助文本
            handler: 命令处理函数
            arguments: 命令参数定义列表
            aliases: 命令别名列表
        """
        self._commands[name] = {
            "handler": handler,
            "help": help_text,
            "arguments": arguments or [],
            "aliases": aliases or [],
        }

        # 注册到全局命令表
        register_command(name, aliases=aliases, help_text=help_text)(handler)

    def _build_short_to_long(self, arguments: List[Dict[str, Any]]) -> Dict[str, str]:
        """构建短选项到长选项的映射

        Args:
            arguments: 参数定义列表

        Returns:
            短选项到长选项的映射字典
        """
        short_to_long = {}
        for arg_def in arguments:
            arg_names = arg_def.get("args", [])
            # OCR 批次二十五：一个选项定义声明多个长名时（如 --file/--input）
            # 取第一个作为权威长名——旧实现 long_name 被后一个覆盖，短选项
            # 会映射到 handler 不读取的键，值被静默存到错误的名字下。
            long_names = [n[2:] for n in arg_names if n.startswith("--") and len(n) > 2]
            long_name = long_names[0] if long_names else None
            for name in arg_names:
                if name.startswith("--"):
                    continue
                short = name[1:]
                if not short:
                    continue
                if long_name:
                    short_to_long[short] = long_name
                elif short not in short_to_long:
                    # 纯短选项定义：映射到自己（仅当尚未由别的长名占据）
                    short_to_long[short] = short
        return short_to_long

    def _build_known_option_names(self, arguments: List[Dict[str, Any]]) -> set:
        """收集所有已声明选项名（去横线），用于未知选项与取值判定。"""
        known = set()
        for arg_def in arguments:
            for name in arg_def.get("args", []):
                known.add(name.lstrip("-"))
        return known

    def _parse_option(
        self,
        remaining: List[str],
        i: int,
        short_to_long: Dict[str, str],
        known_names: set,
        flag_names: Optional[set] = None,
    ) -> tuple:
        """解析单个选项

        Args:
            remaining: 剩余参数列表
            i: 当前索引
            short_to_long: 短选项到长选项的映射
            known_names: 已声明选项名集合
            flag_names: 不带值的布尔选项名集合（arg_def 约定
                ``"value": False``；未提供时按"所有选项都带值"处理）

        Returns:
            (key, value, next_index) 元组；声明带值的选项缺值时抛
            ``ValueError``（由调用方转成 usage 错误）

        评审：原实现不知道选项是否带值，贪婪吞掉下一个非选项 token——
        ``--verbose server01`` 会把位置参数吸进 verbose；``--name --port``
        这类"带值选项后跟另一选项"被静默置 True 而不是报缺值。
        """
        arg = remaining[i]
        if arg.startswith("--"):
            key = arg[2:]
        else:
            short_key = arg[1:]
            key = short_to_long.get(short_key, short_key)

        # 布尔选项：不吞任何后续 token
        if flag_names and key in flag_names:
            return key, True, i + 1

        if i + 1 < len(remaining):
            nxt = remaining[i + 1]
            is_known_option = nxt.startswith("-") and nxt.lstrip("-") in known_names
            if not nxt.startswith("-") or (nxt.startswith("-") and not is_known_option):
                return key, nxt, i + 2
            # 带值选项后紧跟另一个已知选项 → 缺值，不能静默置 True
            raise ValueError("选项 --{} 需要一个值".format(key))
        # 已到末尾：与旧行为兼容（无法进一步判定），按开关处理
        return key, True, i + 1

    def parse_args(self, args: Optional[List[str]] = None) -> ParsedArgs:
        """
        解析命令行参数

        Args:
            args: 参数列表，默认使用 sys.argv[1:]

        Returns:
            ParsedArgs 对象
        """
        if args is None:
            args = sys.argv[1:]

        if not args:
            return ParsedArgs(command="help", args={})

        cmd = resolve_command(args[0])
        remaining = args[1:]

        # 获取命令的参数定义
        # OCR 批次七：先解析别名——add_command 只把别名登记进
        # _COMMAND_ALIASES，按原始 token 查 _commands 得到空 dict，
        # 短选项映射为空、所有选项报「未声明」，且 ParsedArgs.command
        # 记录的是别名而非真实命令名。
        cmd_def = self._commands.get(cmd, {})
        arguments = cmd_def.get("arguments", [])
        short_to_long = self._build_short_to_long(arguments)
        known_names = self._build_known_option_names(arguments)
        # 值感知（OCR 批次十二）：arg_def 约定 "value": False 为布尔选项
        flag_names = set()
        for arg_def in arguments:
            if arg_def.get("value", True) is False:
                for name in arg_def.get("args", []):
                    flag_names.add(name.lstrip("-"))

        # 解析参数
        parsed_args = {}
        unknown_options = []
        i = 0
        while i < len(remaining):
            arg = remaining[i]
            if arg.startswith("-"):
                try:
                    key, value, i = self._parse_option(
                        remaining, i, short_to_long, known_names, flag_names
                    )
                except ValueError as exc:
                    print("[!] {}".format(exc), file=sys.stderr)
                    return ParsedArgs(command=cmd, args={})
                if key not in known_names:
                    unknown_options.append(key)
                parsed_args[key] = value
            else:
                if "positionals" not in parsed_args:
                    parsed_args["positionals"] = []
                parsed_args["positionals"].append(arg)
                i += 1

        # 评审 P2-*：未声明选项必须可见，避免"参数误用静默失效"
        if unknown_options:
            print(
                "[!] 未声明的选项: {}".format(", ".join("--{}".format(k) for k in unknown_options)),
                file=sys.stderr,
            )

        return ParsedArgs(command=cmd, args=parsed_args)


_parser_singleton: Optional[XhmParser] = None


def get_main_parser() -> XhmParser:
    """
    获取主解析器（单例）

    Returns:
        XhmParser 实例
    """
    global _parser_singleton
    if _parser_singleton is None:
        _parser_singleton = XhmParser()
    return _parser_singleton


def get_version() -> str:
    """获取版本号"""
    try:
        from xhm.version import __version__
    except ImportError:
        from version import __version__
    return __version__
