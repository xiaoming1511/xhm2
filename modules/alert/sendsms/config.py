#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sendsms 告警配置。

业务常量惰性读取 framework.yaml ``sendsms`` 节（评审 P2-8 配置收敛）：
每次属性访问实时读取，支持配置热重载，不再维护 refresh_runtime_config 样板。
"""

from common.settings import make_lazy_attrs

_SPEC = {
    "REMOTE_CMD_PREFIX": (
        "sendsms",
        "remote_cmd_prefix",
        ". ~/.profile; perl /projects/tools/execute/sendsms",
    ),
    "REMOTE_HOST": ("sendsms", "remote_host", ""),
    "REMOTE_USER": ("sendsms", "remote_user", "wasadmin"),
    # --- alert：告警编排参数（同目录 alert.py 使用）---
    "STATE_FILE": ("alert", "state_file", "~/.xhm/alert_state.json"),
    "SENDSMS_COMMAND": ("alert", "sendsms_command", "sendsms"),
    "CONFIG_JSON": ("alert", "config_json", ""),
    "ACTIVE_INTERVAL": ("alert", "default_active_interval", 300),
    "CONTENT_VALID_SEC": ("alert", "default_content_valid_sec", 600),
}

__getattr__ = make_lazy_attrs(_SPEC)
