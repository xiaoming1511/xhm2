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
    # 评审 M3：默认 https。http 下账号/口令/accessToken 全部明文过网，
    # 仍可用但需在 framework.yaml 显式配置 scheme: http（模块会打印告警）。
    "SCHEME": ("check_nacos", "scheme", "https"),
    "PORT": ("check_nacos", "port", 8848),
}

__getattr__ = make_lazy_attrs(_SPEC)
