#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置文件路径解析（各模块统一口径）。

统一规则（避免每个模块各写一套、行为不一致）：

1. **带目录部分**（``/abs/x.json``、``./a/x.json``、``../x.json``）：
   按给定路径解析；不存在直接报错，不做任何"聪明"的猜测。
2. **裸文件名**（``gongdan.json``）：先看**执行时所在目录**，再退到
   调用方模块所在目录，最后退到仓库根；命中第一个即静默返回（不打印提示）。
3. **不给**：由调用方声明 ``required``——必填的直接报错并给出用法，
   有框架默认值的传 ``required=False`` 交回 ``None``。

设计取舍：为什么裸文件名要回退到模块目录
--------------------------------------------
配置长期放在 ``modules/xxx/`` 下，而命令一般在仓库根执行（``python -m xhm``
只认当前目录的包），写全路径太长、只写文件名又找不到。回退让
``xhm sql gongdan.json`` 在任何目录都能用，同时**当前目录优先**——你在
配置文件所在目录执行时，命中的就是你眼前这一份。

安全取舍：为什么不给默认文件名
--------------------------------
上一版曾按 ``execute_sql.json``/``tasks.json``/``gongdan.json`` 猜默认文件，
结果 ``xhm sql`` 不带参数时会静默跑到模块目录里的生产任务配置。现在不带
参数一律报错（``required=True``），必须显式说明要跑哪一份。
"""
from __future__ import annotations

import os
from typing import List, Optional, Tuple

from common.exceptions import FileOperationError, ValidationError

# 默认提示中的用法占位（调用方可覆盖）
_DEFAULT_USAGE = "<配置文件路径>"


def has_dir_part(name: str) -> bool:
    """判断给定值是否显式带目录部分（绝对路径或含分隔符）。"""
    return os.path.isabs(name) or os.path.dirname(name) != ""


def find_repo_root(module_file: Optional[str]) -> Optional[str]:
    """从模块文件向上找「同时含 common/ 与 modules/」的仓库根。

    Args:
        module_file: 调用方模块的 ``__file__``，可为 None

    Returns:
        仓库根绝对路径；找不到返回 None
    """
    if not module_file:
        return None
    current = os.path.dirname(os.path.abspath(module_file))
    for _ in range(6):
        if (os.path.isdir(os.path.join(current, "common"))
                and os.path.isdir(os.path.join(current, "modules"))):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return None


def config_search_dirs(module_file: Optional[str] = None) -> List[str]:
    """返回配置文件搜索目录：当前目录 → 模块目录 → 仓库根（去重保序）。"""
    ordered: List[str] = [os.getcwd()]
    if module_file:
        ordered.append(os.path.dirname(os.path.abspath(module_file)))
    root = find_repo_root(module_file)
    if root:
        ordered.append(root)
    seen = set()
    result: List[str] = []
    for item in ordered:
        key = os.path.normcase(os.path.abspath(item))
        if key in seen:
            continue
        seen.add(key)
        result.append(os.path.abspath(item))
    return result


def _not_found_message(name: str, dirs: List[str], label: str) -> Tuple[str, str]:
    """拼装「找不到配置文件」的错误描述。"""
    tried = "、".join(os.path.join(base, name) for base in dirs)
    return ("找不到{} {}，已尝试: {}".format(label, name, tried), name)


def resolve_config_path(
    raw: Optional[str],
    module_file: Optional[str] = None,
    label: str = "配置文件",
    usage: Optional[str] = None,
    required: bool = True,
) -> Optional[str]:
    """解析配置文件路径（详见模块 docstring 的三条规则）。

    Args:
        raw: 命令行给出的路径；``None`` 或空串表示未指定
        module_file: 调用方模块的 ``__file__``，用于确定模块目录/仓库根
        label: 错误信息里的名称，如「告警配置文件」
        usage: ``required=True`` 且未指定时的用法提示
        required: 未指定时是否报错；False 时返回 None 交给调用方默认值

    Returns:
        配置文件绝对路径；``required=False`` 且未指定时返回 None

    Raises:
        FileOperationError: 指定路径不存在，或裸文件名在所有目录都找不到
        ValidationError: 未指定且 ``required=True``
    """
    name = (raw or "").strip()
    if not name:
        if not required:
            return None
        raise ValidationError(
            "未指定{}；用法: {}".format(label, usage or _DEFAULT_USAGE))

    if has_dir_part(name):
        path = os.path.abspath(name)
        if not os.path.exists(path):
            raise FileOperationError("找不到指定的文件", path=path)
        return path

    dirs = config_search_dirs(module_file)
    for base in dirs:
        candidate = os.path.join(base, name)
        if os.path.isfile(candidate):
            # 命中即静默使用：回退是本模块的既定行为，不必每次提示
            # （要知道实际用了哪份，看错误信息或 running.txt 里的绝对路径）
            return os.path.abspath(candidate)

    message, path_hint = _not_found_message(name, dirs, label)
    raise FileOperationError(message, path=path_hint)
