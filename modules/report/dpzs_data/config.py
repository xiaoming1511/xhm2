#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DPZS 数据报表配置。

业务常量惰性读取 framework.yaml ``dpzs`` 节（评审 P2-8 配置收敛）：
每次属性访问实时读取，支持配置热重载，不再维护 refresh_runtime_config 样板。

默认值不再写死项目名：``default_src_dir`` 缺省时按仓库根派生
（``<repo_root>/dpzs_data``），保证 /projects/xhm 与 /projects/xhm2
两套并行部署时各读各的目录。
"""

import os

from common.paths import get_repo_root
from common.settings import make_lazy_attrs

_SPEC = {
    "DEFAULT_SRC_DIR": (
        "dpzs",
        "default_src_dir",
        lambda: os.path.join(get_repo_root(), "dpzs_data"),
    ),
    "LOCAL_IP": ("dpzs", "local_ip", ""),
    "CONFIG_INI": ("dpzs", "config_ini", "config.ini"),
    # collect 采集配置块（任务定义，内容见 collect.ini）
    "COLLECT": ("dpzs", "collect", {}),
}

__getattr__ = make_lazy_attrs(_SPEC)
