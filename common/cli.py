#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cli.py - 命令注册框架

提供命令注册装饰器和命令查找功能，替代硬编码的命令映射。
"""

from __future__ import annotations

from typing import Callable

# 全局命令注册表
_COMMANDS: dict[str, Callable] = {}
_COMMAND_ALIASES: dict[str, str] = {}
_COMMAND_HELP: dict[str, str] = {}


def register_command(
    name: str,
    aliases: list[str] | None = None,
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


def get_command(name: str) -> Callable | None:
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


def list_commands() -> dict[str, str]:
    """
    列出所有已注册的命令

    Returns:
        {命令名: 帮助文本} 字典
    """
    return _COMMAND_HELP.copy()
