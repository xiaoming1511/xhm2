#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""进程监控配置（process_monitor 模块）。

业务常量惰性读取 framework.yaml ``monitor`` 节（评审 P2-8 配置收敛）：
每次属性访问实时读取，支持配置热重载。

新增监控服务类型时只改 framework.yaml 的 ``monitor.services``，无需动代码。
"""

from common.settings import SpecTable, make_lazy_attrs

_SPEC: SpecTable = {
    "SERVICES": ("monitor", "services", {}),
}

__getattr__ = make_lazy_attrs(_SPEC)
