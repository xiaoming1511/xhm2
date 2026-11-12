#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CLI 诊断输出。

framework.yaml 里路径类配置留空表示「按仓库根自动派生」，配置面看不到
真实目录，排障时无法判断当前跑的是哪套部署（``/projects/xhm`` 还是
``/projects/xhm2``）。本模块统一列出派生后的生效路径，是从输出反查
「加载的是谁」最直接的一条依据。
"""

from typing import List, Tuple


def _describe_ansible_bin(kind: str) -> str:
    """描述实际使用的 ansible 可执行文件及其软链真实目标。

    版本切换靠 `/projects/venvs/ansible-current` 软链完成，只改软链目标，
    配置不动；这里把 realpath 打出来，才能一眼看出当前指向哪个版本。
    """
    import os

    from common.ansible_ops import get_ansible_bin

    name = get_ansible_bin(kind)
    if not os.path.isfile(name):
        return "{} (未找到)".format(name)
    real = os.path.realpath(name)
    return "{} -> {}".format(name, real) if real != name else name


def collect_resolved_paths() -> List[Tuple[str, str]]:
    """收集关键路径的派生结果，返回 (名称, 路径) 列表。"""
    from common.paths import get_inventory_base, get_playbook_dir, get_repo_root
    from modules.deploy import config as deploy_cfg
    from modules.monitor.dispatch_monitor import config as dispatch_cfg
    from modules.monitor.gonghao import config as gonghao_cfg
    from modules.report.dpzs_data import config as dpzs_cfg

    return [
        ("repo_root", get_repo_root()),
        ("inventory", get_inventory_base()),
        ("playbook_dir", get_playbook_dir()),
        ("ansible_playbook_bin", _describe_ansible_bin("playbook")),
        ("ansible_inventory_bin", _describe_ansible_bin("inventory")),
        ("jar_playbook", deploy_cfg.JAR_PLAYBOOK),
        ("service_playbook", deploy_cfg.SERVICE_PLAYBOOK),
        ("dpzs_default_src_dir", dpzs_cfg.DEFAULT_SRC_DIR),
        ("dispatch_monitor_script", dispatch_cfg.MONITOR_SCRIPT),
        ("gonghao_base_dir", gonghao_cfg.BASE_DIR),
    ]


def print_resolved_paths() -> None:
    """打印生效路径（配置留空时按仓库根派生）。"""
    print("\n# 生效路径（配置留空时按仓库根派生）")
    for name, value in collect_resolved_paths():
        print("{:<24}: {}".format(name, value))
