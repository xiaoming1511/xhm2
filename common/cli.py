#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""命令注册框架（唯一事实来源：:mod:`common.command_catalog`）。

本模块只回答一件事：**命令名 -> handler**。命令名、别名、分组、帮助文本、
模块路径全部由 :mod:`common.command_catalog` 维护，这里不再保存第二份状态，
也不再做别名/重名校验——那套校验已经在 ``register_command_spec`` 里做一次，
重复维护只会让两套表再次漂移（评审：命令表三份维护）。

公开 API 与旧实现保持签名兼容：

- :func:`register_command`：注册 handler（装饰器）；
- :func:`get_command`：命令名或别名 -> handler；
- :func:`resolve_command`：命令名或别名 -> 正式命令名；
- :func:`list_commands`：已注册命令 -> 帮助文本（帮助文本取自命令目录）。
"""

from __future__ import annotations

from common.command_catalog import get_command_spec, iter_commands

# 以下类型别名/TypeVar 只服务静态检查与外部显式访问 CommandHandler；
# 冷启动路径（python -m xhm version）不需要 typing，故不在导入期求值。
# ``if False`` 仍是 mypy 可见的作用域（等同 TYPE_CHECKING），但不会在
# 运行期执行 ``from typing import ...``（typing 冷启动自耗时约 3ms）。
if False:  # pragma: no cover - TYPE_CHECKING
    from typing import Any, Callable, List, TypeVar

    #: 命令 handler 统一签名：接收剩余参数列表，返回退出码或任意结果。
    # 这是运行期求值的类型别名，不能用 PEP 585 的 ``list[str]``（Python 3.8
    # 会抛 ``'type' object is not subscriptable``），故保留 ``typing.List``。
    CommandHandler = Callable[[List[str]], Any]
    _F = TypeVar("_F", bound=CommandHandler)


def __getattr__(name: str) -> object:
    """按需提供 ``CommandHandler``（PEP 562）：访问时才加载 typing。"""
    if name == "CommandHandler":
        from typing import Any, Callable, List

        handler_type = Callable[[List[str]], Any]
        globals()[name] = handler_type
        return handler_type
    raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))


# 全局命令注册表：只存 canonical name -> handler。
# 别名与帮助文本不在这里——统一查 command_catalog，避免出现「注册时写一套、
# help 显示另一套」的分叉。
_COMMANDS: dict[str, CommandHandler] = {}


def register_command(
    name: str,
    aliases: list[str] | None = None,
    help_text: str = "",
) -> Callable[[_F], _F]:
    """
    命令注册装饰器

    用法::

        @register_command("monitor")
        def cmd_monitor(args):
            ...

    参数 ``aliases`` / ``help_text`` 仅为兼容旧调用签名而保留：别名与帮助
    文本以 :mod:`common.command_catalog` 为准，本函数不再保存它们。别名冲突
    由 ``command_catalog.register_command_spec`` 在登记期报错。

    Args:
        name: 命令名称（正式名，用于路由 handler）
        aliases: 兼容参数，已不再使用
        help_text: 兼容参数，已不再使用

    Returns:
        装饰器函数
    """

    def decorator(func: _F) -> _F:
        """装饰器：把 handler 登记到 canonical name 下。"""
        _COMMANDS[name] = func
        return func

    return decorator


def get_command(name: str) -> CommandHandler | None:
    """
    获取命令处理函数

    Args:
        name: 命令名称或别名

    Returns:
        命令处理函数，如果不存在则返回 None
    """
    spec = get_command_spec(name)
    canonical = spec.name if spec is not None else name
    return _COMMANDS.get(canonical)


def resolve_command(name: str) -> str:
    """
    解析命令别名到真实命令名

    Args:
        name: 命令名称或别名

    Returns:
        真实命令名称；未知名字原样返回
    """
    spec = get_command_spec(name)
    return spec.name if spec is not None else name


def list_commands() -> dict[str, str]:
    """
    列出所有已注册的命令

    帮助文本来自 :mod:`common.command_catalog`；未登记到目录的 handler
    （插件/测试直接注册）以空字符串出现，``xhm help --check`` 依赖这一点
    发现「注册了但没进目录」的命令。

    Returns:
        {命令名: 帮助文本} 字典
    """
    specs = {spec.name: spec for spec in iter_commands()}
    return {name: (specs[name].help_text if name in specs else "") for name in _COMMANDS}
