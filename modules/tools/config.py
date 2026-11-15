#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Redis 缓存操作（del_redis）配置。

业务常量惰性读取 framework.yaml ``redis`` 节（评审 P2-8 配置收敛）：
每次属性访问实时读取（framework_config 自带缓存），支持配置热重载，
不再维护 refresh_runtime_config 样板。
"""

from common.settings import make_lazy_attrs

_SPEC = {
    "DECRYPT_TOOL": ("redis", "decrypt_tool", "/home/wasadmin/tools/DesEncryptOrDesDecrypt"),
    "KEY_PREFIX": ("redis", "key_prefix", "HSH:SYSTEMPARAM:"),
    "IP_MAP": ("redis", "ip_map", {"1": "redisa1", "2": "redisb1"}),
    "IP_LABELS": (
        "redis",
        "ip_labels",
        {"1": "Redis节点1(redisa1)", "2": "Redis节点2(redisb1)"},
    ),
    "DEFAULT_REDIS_PORT": ("redis", "default_port", 7006),
    "DEFAULT_REDIS_CLI_PATH": ("redis", "default_cli_path", "/app/redis-6.2.7/bin/redis-cli"),
    "RELOAD_WAIT_SEC": ("redis", "reload_wait_sec", 3),
    "RELOAD_MAX_RETRIES": ("redis", "reload_max_retries", 10),
    "DEFAULT_IP_NUM": ("redis", "default_ip_num", "1"),
}

__getattr__ = make_lazy_attrs(_SPEC)
