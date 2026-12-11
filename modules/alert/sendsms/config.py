#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sendsms 告警配置。

业务常量惰性读取 framework.yaml ``sendsms`` 节（评审 P2-8 配置收敛）：
每次属性访问实时读取，支持配置热重载，不再维护 refresh_runtime_config 样板。
"""

import os
from typing import Any, Callable

from common.settings import SpecTable, make_lazy_attrs


def _as_int(default: int) -> Callable[[Any], int]:
    """构造 int 强转加工函数（OCR 批次二十六）。

    framework.yaml 里若把数值写成带引号的字符串（如 ``"300"``），
    config_validator 只校验类型、不转换，调用方拿到 str 做算术/比较会抛
    TypeError。这里对读取结果强转 int，非法/缺失时回退默认值。
    """

    def _transform(value: Any) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    return _transform


_SPEC: SpecTable = {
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
    # OCR 批次二十八：默认短信代码收敛到配置（原硬编码在 send_sms.py 入口），
    # 环境变量 SMS_DEFAULT_CODE 可按环境覆盖，framework.yaml sendsms.default_code
    # 可集中配置，缺省保持与原硬编码值一致。
    "DEFAULT_SMS_CODE": (
        "sendsms",
        "default_code",
        os.getenv("SMS_DEFAULT_CODE", "10086120"),
    ),
    "CONFIG_JSON": ("alert", "config_json", ""),
    # OCR 批次二十六：数值参数加 int 强转，framework.yaml 配成字符串时
    # alert.py 的算术比较（now_ts - mtime <= interval 等）不再抛 TypeError。
    "ACTIVE_INTERVAL": ("alert", "default_active_interval", 300, _as_int(300)),
    "CONTENT_VALID_SEC": ("alert", "default_content_valid_sec", 600, _as_int(600)),
}

__getattr__ = make_lazy_attrs(_SPEC)
