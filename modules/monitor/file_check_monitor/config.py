#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文件存在性巡检配置（check_files 模块）。

业务常量惰性读取 framework.yaml ``check_files`` 节（评审 P2-8 配置收敛）：
每次属性访问实时读取，支持配置热重载。

默认输出目录/规则文件按**本模块所在目录**派生，不写死项目名：
配置留空时仍落在 modules/monitor/file_check_monitor/ 下，迁目录无需改配置。
"""

import os

from common.settings import make_lazy_attrs

_HERE = os.path.dirname(os.path.abspath(__file__))

_SPEC = {
    "OUTPUT_DIR": (
        "check_files",
        "output_dir",
        lambda: os.path.join(_HERE, "output"),
    ),
    "CONFIG_JSON": (
        "check_files",
        "config_json",
        lambda: os.path.join(_HERE, "config.json"),
    ),
    # 历史结果文件保留天数：alert 会 glob output/file_check_*.txt 全部历史文件，
    # 不清理会日积月累越扫越慢。<=0 表示不清理。
    "OUTPUT_RETENTION_DAYS": (
        "check_files",
        "output_retention_days",
        7,
    ),
}

__getattr__ = make_lazy_attrs(_SPEC)
