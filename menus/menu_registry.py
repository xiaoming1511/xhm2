#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""菜单引擎扩展点注册表：Task 执行方式 + 交互参数类型。

背景
----
``menus/menu_tools.py`` 里原先有两处写死分支：

* ``build_cmd``：``task.type == "python"`` / ``"cmd"``；
* ``collect_task_args``：``prompt.type`` 为 ``str`` / ``int`` / ``choice`` / ``line``。

菜单 JSON（``menus/*/menu_config.json``）里想加一种新执行方式（例如 ``bash``、
``docker``）或新参数类型（例如 ``path``、``confirm``）都得改引擎代码，且
``parse_prompt`` / ``build_cmd`` 两处语义容易漂移。

现在改成一处登记：

.. code-block:: python

    from menus.menu_registry import register_task_runner, register_param_type

    def _build_bash(task, dyn_args):
        return ["bash", *task.cmd, *dyn_args]

    def _collect_path(prompt, out):
        v = input(prompt.label)
        out.append(v)
        return True

    register_task_runner("bash", _build_bash)
    register_param_type("path", _collect_path)

登记后 ``menu_tools`` 的分派代码不用改，菜单 JSON 里直接写
``"type": "bash"`` / ``"type": "path"`` 即可。

未知名字
--------
与 alert/dpzs 的「未知回退」不同，这里未知名字**直接抛 ValueError** 并列出
可用名字：菜单配置写错一个字（``"typo": "pyhton"``）就该在启动时炸出来，
静默回退会变成「点了菜单什么也没发生」。
"""

from __future__ import annotations

from typing import Any, Callable, List, cast

__all__ = [
    "ParamCollector",
    "TaskRunner",
    "available_param_types",
    "available_task_runners",
    "get_param_collector",
    "get_task_runner",
    "register_param_type",
    "register_task_runner",
]

#: 构建命令行：``(task, dyn_args) -> List[str]``
TaskRunner = Callable[[Any, List[str]], List[str]]
#: 收集一组参数：``(prompt, out) -> bool``，返回 False 表示用户取消
ParamCollector = Callable[[Any, List[str]], bool]

_TASK_RUNNERS: dict[str, TaskRunner] = {}
_PARAM_COLLECTORS: dict[str, ParamCollector] = {}


def _check_name(kind: str, name: Any) -> str:
    """校验登记/查询用的名字（非空、不含空白）。"""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("{}名字不能为空".format(kind))
    key = name.strip()
    if any(ch.isspace() for ch in key):
        raise ValueError("{}名字不能包含空白字符: {!r}".format(kind, name))
    return key


def register_task_runner(name: str, builder: TaskRunner, *, replace: bool = False) -> TaskRunner:
    """登记一种 Task 执行方式（``task.type``）。

    Args:
        name: 菜单 JSON 里 ``task.type`` 的取值
        builder: ``(task, dyn_args) -> List[str]``，返回要执行的命令行
        replace: 允许覆盖同名登记

    Raises:
        TypeError: builder 不可调用
        ValueError: 名字为空/含空白，或重名且未给 replace
    """
    key = _check_name("Task 执行方式", name)
    if not callable(builder):
        raise TypeError("Task 执行方式 {} 的 builder 必须可调用".format(key))
    if key in _TASK_RUNNERS and not replace:
        raise ValueError("Task 执行方式 {} 已登记（如需覆盖请传 replace=True）".format(key))
    _TASK_RUNNERS[key] = builder
    return builder


def register_param_type(
    name: str, collector: ParamCollector, *, replace: bool = False
) -> ParamCollector:
    """登记一种交互参数类型（``prompt.type``）。

    Args:
        name: 菜单 JSON 里 ``prompt.type`` 的取值
        collector: ``(prompt, out) -> bool``，把值追加进 ``out``；
            返回 False 表示用户取消整个任务
        replace: 允许覆盖同名登记

    Raises:
        TypeError: collector 不可调用
        ValueError: 名字为空/含空白，或重名且未给 replace
    """
    key = _check_name("参数类型", name)
    if not callable(collector):
        raise TypeError("参数类型 {} 的 collector 必须可调用".format(key))
    if key in _PARAM_COLLECTORS and not replace:
        raise ValueError("参数类型 {} 已登记（如需覆盖请传 replace=True）".format(key))
    _PARAM_COLLECTORS[key] = collector
    return collector


def get_task_runner(name: Any) -> TaskRunner:
    """取 Task 执行方式；未登记时抛 ValueError（列出可用方式）。"""
    key = name.strip() if isinstance(name, str) else str(name)
    builder = _TASK_RUNNERS.get(key)
    if builder is None:
        raise ValueError(
            "未知 task.type：{}（可用: {}）".format(
                key, ", ".join(available_task_runners()) or "无"
            )
        )
    return builder


def get_param_collector(name: Any) -> ParamCollector:
    """取参数类型收集器；未登记时抛 ValueError（列出可用类型）。"""
    key = name.strip() if isinstance(name, str) else str(name)
    collector = _PARAM_COLLECTORS.get(key)
    if collector is None:
        raise ValueError(
            "未知 prompt.type：{}（可用: {}）".format(
                key, ", ".join(available_param_types()) or "无"
            )
        )
    return collector


def available_task_runners() -> list[str]:
    """已登记的 Task 执行方式（排序）。"""
    return sorted(_TASK_RUNNERS)


def available_param_types() -> list[str]:
    """已登记的参数类型（排序）。"""
    return sorted(_PARAM_COLLECTORS)


# ---------------------------------------------------------------------------
# 内置登记：延迟 import 取 menu_tools 的实现，避免与 menu_tools 循环导入
# （menu_tools 会 import 本模块查表）。
# ---------------------------------------------------------------------------


def _toolkit() -> Any:
    from menus import menu_tools

    return menu_tools


def _runner_python(task: Any, dyn_args: List[str]) -> List[str]:
    return cast(List[str], _toolkit()._build_cmd_python(task, dyn_args))


def _runner_cmd(task: Any, dyn_args: List[str]) -> List[str]:
    return cast(List[str], _toolkit()._build_cmd_command(task, dyn_args))


def _collect_str(prompt: Any, out: List[str]) -> bool:
    return cast(bool, _toolkit()._collect_str(prompt, out))


def _collect_int(prompt: Any, out: List[str]) -> bool:
    return cast(bool, _toolkit()._collect_int(prompt, out))


def _collect_choice(prompt: Any, out: List[str]) -> bool:
    return cast(bool, _toolkit()._collect_choice(prompt, out))


def _collect_line(prompt: Any, out: List[str]) -> bool:
    return cast(bool, _toolkit()._collect_line(prompt, out))


register_task_runner("python", _runner_python)
register_task_runner("cmd", _runner_cmd)
register_param_type("str", _collect_str)
register_param_type("int", _collect_int)
register_param_type("choice", _collect_choice)
register_param_type("line", _collect_line)
