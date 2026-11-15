#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务参数查询/修改（queryAndUpdate）配置。

业务常量惰性读取 framework.yaml ``query_and_update`` 节（评审 P2-8 配置收敛）：
每次属性访问实时读取，支持配置热重载，不再维护 refresh_runtime_config 样板。
"""

from common.settings import make_lazy_attrs

_SPEC = {
    "SEP": ("query_and_update", "sep", "|~|"),
    "TABLE": ("query_and_update", "table", "HSH.MCI_SA_SYSTEMPARAM"),
    "LOGIN_PATH": ("query_and_update", "login_path", "hsh"),
}

__getattr__ = make_lazy_attrs(_SPEC)
