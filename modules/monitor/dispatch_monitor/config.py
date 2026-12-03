#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""并发监控调度（dispatch_monitor）配置。

业务常量惰性读取 framework.yaml ``dispatch_monitor`` 节（评审 P2-8 配置收敛）：
每次属性访问实时读取，支持配置热重载，不再维护 refresh_runtime_config 样板。

监控脚本默认值不写死项目名：配置留空时按仓库根派生，避免在软链切换、
项目改名后调度到另一套目录里的脚本。
"""

import os

from common.paths import get_repo_root
from common.settings import make_lazy_attrs

_SPEC = {
    "MONITOR_SCRIPT": (
        "dispatch_monitor",
        "monitor_script",
        lambda: os.path.join(
            get_repo_root(), "modules", "monitor", "process_monitor", "monitor.py"
        ),
    ),
    "PYTHON_BIN": ("dispatch_monitor", "python_bin", "python3"),
    # 服务组件清单：配置为空时由 dispatch_monitor.get_components() 兜底默认项
    "COMPONENTS": ("dispatch_monitor", "components", []),
}

__getattr__ = make_lazy_attrs(_SPEC)
