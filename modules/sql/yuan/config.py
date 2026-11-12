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
    "MYSQL_HOST": ("query_and_update", "mysql_host", "10.108.228.233"),
    "MYSQL_PORT": ("query_and_update", "mysql_port", 8882),
    "MYSQL_USER": ("query_and_update", "mysql_user", "hsh"),
    # 不设口令默认值：未配置时由 build_mysql_cmd 回退 --login-path（与主
    # queryAndUpdate_sql.py 口径一致），避免明文口令入库、也避免口令出现在 argv
    "MYSQL_PASSWORD": ("query_and_update", "mysql_password", ""),
}

__getattr__ = make_lazy_attrs(_SPEC)
