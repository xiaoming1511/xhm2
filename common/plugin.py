#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
plugin.py - 插件机制

支持加载自定义模块扩展框架功能。
"""

import os
import importlib.util
from typing import Any, Callable, Dict, List, Optional


_plugins: Dict[str, Dict[str, Any]] = {}
_plugin_dir: Optional[str] = None


def set_plugin_dir(path: str) -> None:
    """设置插件目录"""
    global _plugin_dir
    _plugin_dir = path


def register_plugin(name: str, handler: Callable, description: str = "") -> None:
    """
    注册插件

    Args:
        name: 插件名称
        handler: 插件处理函数
        description: 插件描述
    """
    _plugins[name] = {
        "handler": handler,
        "description": description,
    }


def get_plugin(name: str) -> Optional[Callable]:
    """获取插件处理函数"""
    plugin = _plugins.get(name)
    return plugin["handler"] if plugin else None


def list_plugins() -> Dict[str, str]:
    """列出所有已注册的插件"""
    return {name: info["description"] for name, info in _plugins.items()}


def load_plugins_from_dir(directory: str) -> int:
    """
    从指定目录加载所有插件

    Args:
        directory: 插件目录路径

    Returns:
        加载的插件数量
    """
    if not os.path.exists(directory):
        return 0

    count = 0
    for filename in os.listdir(directory):
        if not filename.endswith(".py") or filename.startswith("_"):
            continue

        filepath = os.path.join(directory, filename)
        try:
            spec = importlib.util.spec_from_file_location(filename[:-3], filepath)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            # 查找并注册插件
            if hasattr(module, "register"):
                module.register()
                count += 1
        except Exception as e:
            from common.utils import safe_print
            safe_print("[!] 加载插件失败 {}: {}".format(filename, e))

    return count


def run_plugin(name: str, *args, **kwargs) -> Any:
    """
    执行插件

    Args:
        name: 插件名称
        *args: 位置参数
        **kwargs: 关键字参数

    Returns:
        插件执行结果
    """
    handler = get_plugin(name)
    if not handler:
        from common.utils import safe_print
        safe_print("[!] 插件不存在: {}".format(name))
        return None
    return handler(*args, **kwargs)
