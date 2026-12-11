#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一路径解析工具。"""

from __future__ import annotations

import os
from functools import lru_cache

from common.exceptions import XhmError

_PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_ROOT = os.path.dirname(_PACKAGE_ROOT)
# 仓库根的判据文件：部署规范要求每个项目根下都有 framework.yaml
_ROOT_MARKER = "framework.yaml"


@lru_cache(maxsize=8)
def get_package_root() -> str:
    """返回 xhm 包根目录。"""
    return _PACKAGE_ROOT


@lru_cache(maxsize=8)
def get_repo_root() -> str:
    """返回仓库根目录（framework.yaml 与 ansible/ 所在）。

    按目录标记探测，兼容两种历史布局：

    - 嵌套：``/projects/xhm2/xhm/common/paths.py`` → 仓库根是往上第二层
    - 扁平：``/projects/xhm2/common/paths.py``     → 包根即仓库根

    探测规则：从本文件所在目录向上最多找 3 层，首个含 ``framework.yaml``
    的目录即为仓库根；都找不到时回退到按层级推算的 ``_REPO_ROOT``，
    保持与旧实现一致，不改变任何调用方的兜底行为。
    """
    current = _PACKAGE_ROOT
    for _ in range(3):
        if os.path.isfile(os.path.join(current, _ROOT_MARKER)):
            return current
        parent = os.path.dirname(current)
        if parent == current:  # 已到文件系统根
            break
        current = parent
    return _REPO_ROOT


def _config_get(section: str, key: str, default: str) -> str:
    """读取框架配置项（带默认值）。

    framework.yaml 里路径类配置留空表示「按仓库根派生」，空串与缺键等价，
    统一回落到 ``default``，避免把空路径当成有效配置。
    """
    try:
        from common.framework_config import get

        value = str(get(section, key, default) or "").strip()
    except ImportError:
        # OCR 批次二十六：配置层尚未就绪属正常场景，静默回退默认值。
        return default
    except (XhmError, OSError, ValueError, TypeError) as exc:
        # OCR 批次二十六：原来 except Exception 全量吞掉（包括
        # ConfigParseError 与配置加载器的内部 bug），framework.yaml 损坏时
        # 所有路径消费方毫无痕迹地落到默认值。收窄预期异常，其余必须留痕。
        import logging

        logging.getLogger(__name__).warning(
            "读取配置 %s.%s 失败，回退默认值 %s: %s", section, key, default, exc
        )
        return default
    return value or default


def _prefer_existing(local_path: str, configured_path: str) -> str:
    """从候选路径中返回首个存在的路径。"""
    if local_path and os.path.exists(local_path):
        return local_path
    return configured_path


def get_inventory_base() -> str:
    """返回 Ansible inventory 基目录。

    优先级：环境变量 > 本地存在（随仓库根） > framework.yaml 配置 > 仓库根推导。
    """
    env_path = os.environ.get("ANSIBLE_INVENTORY_BASE")
    if env_path:
        return env_path
    configured = _config_get(
        "inventory",
        "base_path",
        os.path.join(get_repo_root(), "ansible", "inventory"),
    )
    local_path = os.path.join(get_repo_root(), "ansible", "inventory")
    return _prefer_existing(local_path, configured)


def get_playbook_dir() -> str:
    """返回 Ansible playbook 目录。"""
    env_path = os.environ.get("XHM_PLAYBOOK_DIR") or os.environ.get("ANSIBLE_PLAYBOOK_DIR")
    if env_path:
        return env_path
    configured = _config_get(
        "ansible",
        "playbook_dir",
        os.path.join(get_repo_root(), "ansible", "playbook"),
    )
    local_path = os.path.join(get_repo_root(), "ansible", "playbook")
    return _prefer_existing(local_path, configured)


def get_playbook_path(name: str) -> str:
    """返回指定 playbook 的完整路径。"""
    return os.path.join(get_playbook_dir(), name)


def get_module_script_path(*parts: str) -> str:
    """返回业务模块脚本文件的完整路径。"""
    return os.path.join(get_package_root(), *parts)


def with_pythonpath(env: dict[str, str] | None = None) -> dict[str, str]:
    """构造含项目根 PYTHONPATH 的子进程环境变量。"""
    # OCR 批次二十六：原实现把 env 当作整个子进程环境使用，调用方传入部分
    # 字典（如 with_pythonpath({"XHM_DEBUG": "1"})）会丢失 PATH/HOME 等系统
    # 变量，导致 Ansible/ssh 子进程莫名失败。改为以 os.environ 为底、叠加
    # 调用方字典。
    merged = dict(os.environ)
    if env is not None:
        merged.update(env)
    current = merged.get("PYTHONPATH", "")
    paths = [get_package_root()]
    if current:
        paths.append(current)
    merged["PYTHONPATH"] = os.pathsep.join(paths)
    return merged
