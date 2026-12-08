#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQL 执行 / hint 分析配置。

业务常量惰性读取 framework.yaml ``hint_analyzer`` / ``sql`` 节（评审 P2-8 配置
收敛）：每次属性访问实时读取，支持配置热重载，不再维护 refresh_runtime_config 样板。

本目录（execute_sql / task_preparer / hint_analyzer / sql_safety）的配置键统一
从这里取，业务代码不再出现裸字符串键名。
"""

from __future__ import annotations

import os
from typing import Any

from common.framework_config import get as _fc_get
from common.settings import SpecTable, make_lazy_attrs


def _abs_dirs(dirs: Any) -> list[str]:
    """把白名单条目里的相对路径按仓库根展开。

    framework.yaml 的 ``sql.allowed_output_dirs`` 允许写 ``dpzs_data``、``temp``
    这类仓库内目录，展开后随部署根目录走，不再出现 /projects/xhm2 这种项目名；
    非本项目目录（/projects/cnf/resp 等）仍写绝对路径，原样保留。
    """
    from common.paths import get_repo_root

    root = get_repo_root()
    # OCR 批次二十七：配置误写成 YAML 标量（如 allowed_output_dirs: dpzs_data）
    # 时直接迭代会逐字符展开，白名单变成 <root>/d、<root>/p…，所有合法输出
    # 路径被静默拒绝。先归一化成单元素列表，误配退化为「只放行一个目录」
    # 的清晰白名单而不是垃圾白名单。
    if isinstance(dirs, str):
        dirs = [dirs]
    resolved: list[str] = []
    for item in dirs or []:
        text = str(item).strip()
        if not text:
            continue
        if os.path.isabs(text) or text.startswith(("/", "\\")):
            resolved.append(text)
        else:
            resolved.append(os.path.join(root, text))
    return resolved


_SPEC: SpecTable = {
    # --- hint_analyzer：SQL 优化建议阈值 ---
    "LARGE_TABLE_THRESHOLD": ("hint_analyzer", "large_table_threshold", 100000),
    "SMALL_DRIVER_THRESHOLD": ("hint_analyzer", "small_driver_threshold", 50000),
    "HASH_JOIN_THRESHOLD": ("hint_analyzer", "hash_join_threshold", 200000),
    "LARGE_RESULTSET_THRESHOLD": ("hint_analyzer", "large_resultset_threshold", 500000),
    "JOIN_ESTIMATION_MULTIPLIER": ("hint_analyzer", "join_multiplier", 5),
    # --- sql：任务执行与安全 ---
    "ALLOWED_OUTPUT_DIRS": ("sql", "allowed_output_dirs", [], _abs_dirs),
    "DEFAULT_TIMEOUT": ("sql", "default_timeout", 1800),
    "DEFAULT_DATABASE": ("sql", "default_database", "default"),
    # OCR 批次二十七：如实修正注释——本条与 DEFAULT_DATABASE 读同一个配置键
    # sql.default_database，二者只在键缺失时回退值不同（"" vs "default"）。
    # framework.yaml 已显式配置该键，因此运行时两常量取值相同，hint 侧元数据
    # 查询同样会用配置库限定未带库名的表（并非下方旧注释声称的「无库名」
    # 历史行为）。若需恢复 hint 侧无库名语义，须引入独立配置键。
    "DEFAULT_DATABASE_HINT": ("sql", "default_database", ""),
    "MAX_TASKS": ("sql", "max_tasks", 100),
    "DEFAULT_CHARACTER_SET": ("sql", "default_character_set", "utf8mb4"),
    # --- clickhouse：本目录也执行 CK 任务 ---
    "CLICKHOUSE_DEFAULT_TIMEOUT": ("clickhouse", "default_timeout", 7200),
}

__getattr__ = make_lazy_attrs(_SPEC)


def disallow_functions(config_section: str) -> list[str]:
    """读取指定数据源的禁用函数黑名单。

    ``config_section`` 由调用方动态传入（``sql`` / ``clickhouse``），无法写成
    常量表条目，故以函数形式收敛在本模块，业务侧仍不出现裸键读取。

    OCR 批次二十七：返回副本——load_config() 是进程级缓存且直接外借同一
    dict，返回原列表的话任何调用方 append/remove 都会永久污染全局配置。
    """
    return list(_fc_get(config_section, "disallow_functions", []) or [])
