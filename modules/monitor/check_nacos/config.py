#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Nacos 巡检配置。

业务常量惰性读取 framework.yaml ``check_nacos`` 节（评审 P2-8 配置收敛）：
每次属性访问实时读取，支持配置热重载，不再维护 refresh_runtime_config 样板。
"""

from common.settings import make_lazy_attrs

_SPEC = {
    "NACOS_GROUP": ("check_nacos", "nacos_group", "hsh"),
    "USER": ("check_nacos", "user", "nacos"),
    "NAMESPACE": ("check_nacos", "namespace", "prod"),
    "SCHEME": ("check_nacos", "scheme", "http"),
    "PORT": ("check_nacos", "port", 8848),
}

__getattr__ = make_lazy_attrs(_SPEC)