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


def _trust_by_mode(dir_mode: int, file_mode: int,
                   file_uid: int, my_uid: int,
                   dir_uid: Optional[int] = None) -> bool:
    """按权限位判断候选配置是否可信（纯函数，便于跨平台测试）。

    Args:
        dir_mode: 候选所在目录的 st_mode
        file_mode: 候选文件的 st_mode
        file_uid: 候选文件属主 uid
        my_uid: 当前进程 uid
        dir_uid: 候选所在目录的属主 uid（None 表示未知，跳过目录属主检查）

    Returns:
        True 表示可以使用该候选

    OCR：原判定只看「他人可写」位（0o002），漏掉两种同样能让他人放置/
    篡改配置的情况：
    1. 目录属主是其他用户（如他人私有的 0755 目录）——目录虽不可被
       others 写，属主可随意放入同名文件劫持候选；
    2. 仅同组可写（0o020）——同组账号同样能预置/改写。
    因此写权限位扩展到 0o022，并要求目录属主为当前用户或 root。
    """
    if dir_mode & 0o022:
        # 共享目录：无 sticky 位时他人/组员可删除并**替换**同名文件
        # （比改写更彻底，文件权限救不回来）→ 一律不可信；有 sticky
        # （如 /tmp 的 1777）时他人不能删我的文件，再按文件权限判断
        if not (dir_mode & 0o1000):
            return False
        if file_uid != my_uid:
            return False
        return not (file_mode & 0o022)
    # 目录本身安全：仍要求目录属主是本人或 root（防他人私有目录预置）
    if dir_uid is not None and dir_uid not in (my_uid, 0):
        return False
    # 文件属主非本人时，属主仍可改写自己的文件 → 不可信
    if file_uid != my_uid:
        return False
    return not (file_mode & 0o022)


def _candidate_is_trusted(base_dir: str, candidate: str) -> bool:
    """判断「在可被他人写入的目录里找到的配置」是否可以信任（评审 P3-14）。

    裸文件名优先「执行时所在目录」是既定行为（在配置目录里执行就命中眼前这份），
    但该目录若**对其他用户可写**（典型是 /tmp 的 1777），他人可以预置同名
    ``gongdan.json``，把任务劫持到自己的 SQL 与输出路径。

    这里不改候选顺序，只加一道「这份文件是不是我放的」判定：

    - 目录不可被他人写 → 直接信任（绝大多数正常场景，一次 stat）
    - 目录可被他人写 → 要求文件属主是当前用户，且文件本身不可被他人改写

    Windows 无 uid 语义，一律信任（与锁目录校验同口径）。

    Returns:
        True 表示可以使用该候选
    """
    if os.name == "nt":
        return True
    try:
        dir_stat = os.stat(base_dir)
        st = os.stat(candidate)
    except OSError:
        return False
    return _trust_by_mode(dir_stat.st_mode, st.st_mode, st.st_uid,
                          os.getuid(), dir_stat.st_uid)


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
        # OCR 批次二十五：统一用 isfile——exists 会把目录（误写 ./configs）
        # 当成合法配置路径放行，调用方 json.load 时才抛 IsADirectoryError，
        # 报错位置和原因都很绕；isfile 顺带排除断链符号链接
        if not os.path.isfile(path):
            raise FileOperationError("找不到指定的文件", path=path)
        return path

    dirs = config_search_dirs(module_file)
    rejected: List[str] = []
    for base in dirs:
        candidate = os.path.join(base, name)
        if not os.path.isfile(candidate):
            continue
        if not _candidate_is_trusted(base, candidate):
            rejected.append(candidate)
            continue
        # 命中即静默使用：回退是本模块的既定行为，不必每次提示
        # （要知道实际用了哪份，看错误信息或 running.txt 里的绝对路径）
        return os.path.abspath(candidate)

    if rejected:
        # 只在「候选确实存在于某个可被他人写入的目录、但不是你的文件」时提示，
        # 属于安全拒绝而非路径提示，与「命中不打印」的约定不冲突。
        from common.utils import safe_print
        safe_print("[!] 已跳过可能被他人放置的配置: {}（目录对他人可写且文件"
                   "不属于当前用户）".format(", ".join(rejected)))

    message, path_hint = _not_found_message(name, dirs, label)
    raise FileOperationError(message, path=path_hint)
