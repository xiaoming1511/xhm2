#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务模块入口注册助手（评审 #2：cli.py 唯一路由）。

背景：此前 CLI 路由由 __main__.py 硬编码维护（_SCRIPT_COMMANDS + 直接调用逻辑），
业务模块自身不感知"命令注册"。本助手让每个业务模块在**被导入时自注册**：

- 包模式（python -m xhm <cmd>）：__main__ 按需导入目标模块 → 模块级代码
  调用 register_module_entry 完成 cli.py 注册 → 分发到模块 main()；
- 脚本模式（crontab：python3 xxx.py [args]）：模块以 __main__ 运行，
  注册代码被 guard 跳过，直接执行自身 main()，行为完全不变。

使用方式（模块入口文件追加）::

    if __name__ != "__main__":
        from common.entrypoint import register_module_entry
        register_module_entry("monitor")

命令名/别名/说明/模块路径都来自 :mod:`common.command_catalog`（唯一来源），
模块这里只写命令名，不再重复抄别名和说明。
"""

from __future__ import annotations

import importlib
import os
import sys
from typing import Any, Callable

from common.cli import CommandHandler
from common.cli import register_command as _register_command

# 模块加载缓存：module_import 名 -> 已加载模块
_loaded: dict[str, Any] = {}
# xhm 根目录（common/ 的父目录）
_XHM_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_module(module_import: str) -> Any:
    """加载（并缓存）目标业务模块，兼容包模式与脚本模式。"""
    if module_import in _loaded:
        return _loaded[module_import]
    if _XHM_ROOT not in sys.path:
        # OCR 批次二十八：改用 append——insert(0) 会让仓库根目录的顶层名字
        # 遮蔽 stdlib/第三方同名包；包模式下根目录本就在 sys.path 上，
        # append 足够且对库层路径改动更安全。
        sys.path.append(_XHM_ROOT)
    module = importlib.import_module(module_import)
    _loaded[module_import] = module
    return module


def _make_entry(module_import: str) -> Callable[[list[str]], Any]:
    """构造 CLI handler：加载模块并调用其 main()，透传剩余参数到 sys.argv。"""

    def _handler(remaining_args: list[str]) -> Any:
        """加载业务模块并调用 main()（剩余参数经 sys.argv 透传）。

        OCR 批次二十五：main() 的返回值原样透传——分发器会按
        isinstance(result, int) 取退出码，吞掉返回值会让业务模块的
        非零退出码被静默转成成功。
        """
        module = _load_module(module_import)
        if not hasattr(module, "main"):
            sys.stderr.write("[!] 模块 {} 缺少 main() 函数\n".format(module_import))
            sys.exit(1)
        old_argv = sys.argv
        # OCR 批次二十五：__file__ 对 namespace/frozen 模块可能是 None，
        # 直接进 sys.argv 会让下游 os.path.dirname(argv[0]) 抛 TypeError
        sys.argv = [getattr(module, "__file__", None) or module_import, *list(remaining_args)]
        try:
            return module.main()
        finally:
            sys.argv = old_argv

    return _handler


def register_module_entry(
    command: str,
    module_import: str | None = None,
    aliases: list[str] | None = None,
    help_text: str | None = None,
) -> CommandHandler:
    """注册业务模块到 cli.py 路由（模块 import 时调用）。

    参数缺省时从 :mod:`common.command_catalog` 取——命令名/别名/说明/模块
    路径只维护那一份，模块底部写 ``register_module_entry("alert")`` 即可，
    不必再把别名和说明抄一遍（两处不一致会导致 help 显示与路由各认一套）。

    Args:
        command: 命令名（如 "monitor"）
        module_import: 该模块的完整导入路径；``None`` 时按命令目录解析
        aliases: 别名列表；``None`` 时按命令目录解析（传 ``[]`` 表示显式无别名）
        help_text: 帮助文本；``None`` 时按命令目录解析

    Returns:
        register_command 装饰结果（便于链式使用）

    Raises:
        ValueError: 命令目录未登记该命令且未显式给出 ``module_import``
    """
    from common.command_catalog import get_command_spec

    spec = get_command_spec(command)
    if module_import is None:
        if spec is None or not spec.module:
            raise ValueError(
                "命令 {!r} 未在 common.command_catalog 登记模块路径，"
                "请先登记或显式传入 module_import".format(command)
            )
        module_import = spec.module
    if aliases is None:
        aliases = list(spec.aliases) if spec is not None else []
    else:
        # 别名只在 command_catalog 登记；显式传入的别名若指向别的命令，
        # 必须在导入期报错——cli 只保存 canonical handler，别名路由统一查
        # 目录，静默忽略会让模块以为自己注册了别名而实际路由不到。
        for alias in aliases:
            owner = get_command_spec(alias)
            if owner is not None and owner.name != command:
                raise ValueError(
                    "命令别名 {!r} 已被命令 {} 占用（注册 {} 时）".format(
                        alias, owner.name, command
                    )
                )
    if help_text is None:
        help_text = spec.help_text if spec is not None else ""
    # 别名/帮助不再进入 cli 状态；这里仍按旧签名传参，便于外部调用方复用。
    return _register_command(
        command,
        aliases=aliases or [],
        help_text=help_text,
    )(_make_entry(module_import))
