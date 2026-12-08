#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运行期快照刷新钩子登记表（配置热更新的扩展点）。

背景（评审：底层反向依赖业务模块清单）
--------------------------------------
有些模块在 import 时会把配置「快照」成模块级常量（默认 SSH 用户、ansible
playbook 映射、清单文件路径、日志检索默认用户等）。配置热更新
（``framework_config.reload_config()``）之后这些快照必须重算，否则改了
``framework.yaml`` 却不生效。

原先 ``common/framework_config.py`` 里写死了要刷新的模块名单::

    for module_name in ("common.ssh_utils", "common.log_search", "common.ansible_ops"):
        ...

这有两个问题：底层模块反向 ``import`` 业务/工具模块（依赖方向倒置），且
新增一个带快照的模块就要改 ``framework_config``——正是「底层代码被反复改动」
的来源。

现在改成登记表：谁有快照谁在 import 时登记一行，``reload_config()`` 只负责
遍历调用，**新增模块不需要改任何底层文件**::

    from common.runtime_refresh import register_refresh_hook

    def refresh_runtime_config() -> None:
        ...

    register_refresh_hook("your_module", refresh_runtime_config)

钩子要求：幂等、只做本地缓存/常量重算、不做 IO 重试或弹窗；抛出的异常会被
本模块捕获并汇总，不会打断整轮热更新（单个模块失败不影响其它模块）。
"""

from __future__ import annotations

import sys
from typing import Callable

#: 钩子签名：无参、无返回值
RefreshHook = Callable[[], None]

_HOOKS: dict[str, RefreshHook] = {}


def register_refresh_hook(name: str, hook: RefreshHook, *, replace: bool = False) -> None:
    """登记一个刷新钩子。

    Args:
        name: 钩子名（建议用模块名，报错时能定位到人）
        hook: 无参回调，刷新该模块的运行期快照
        replace: 同名钩子已存在时是否覆盖

    Raises:
        TypeError: ``hook`` 不可调用
        ValueError: 钩子名为空或重名且未 ``replace``
    """
    if not callable(hook):
        raise TypeError("刷新钩子必须可调用: {!r}".format(hook))
    key = str(name or "").strip()
    if not key:
        raise ValueError("刷新钩子名不能为空")
    if key in _HOOKS and not replace:
        raise ValueError("刷新钩子已登记: {}（如需覆盖请传 replace=True）".format(key))
    _HOOKS[key] = hook


def unregister_refresh_hook(name: str) -> bool:
    """注销一个刷新钩子（返回是否真的删掉了；测试/热插拔用）。"""
    return _HOOKS.pop(str(name or "").strip(), None) is not None


def available_refresh_hooks() -> list[str]:
    """返回已登记的钩子名（排序，便于日志展示）。"""
    return sorted(_HOOKS)


def refresh_runtime_snapshots(*, raise_errors: bool = False) -> list[str]:
    """依次调用全部钩子。

    Args:
        raise_errors: ``True`` 时把失败汇总成 :class:`RuntimeError` 抛出；
            默认 ``False``——热更新是尽力而为，一个模块的钩子写坏不应该让
            其余模块的配置一起停留在旧值。

    Returns:
        失败项列表，元素形如 ``"ssh_utils: <异常>"``；全部成功时为空列表。
    """
    failures: list[str] = []
    for name in sorted(_HOOKS):
        try:
            _HOOKS[name]()
        # 注册钩子来自各业务模块，单个钩子写坏不能让其余模块停留在旧配置。
        except Exception as exc:
            failures.append("{}: {}".format(name, exc))
    if failures and not raise_errors:
        for item in failures:
            sys.stderr.write("[!] 刷新配置快照失败 {}\n".format(item))
    if failures and raise_errors:
        raise RuntimeError("; ".join(failures))
    return failures
