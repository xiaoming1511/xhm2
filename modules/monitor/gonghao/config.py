#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工号高频监控（gonghao）配置。

业务常量惰性读取 framework.yaml ``gonghao`` 节（评审 P2-8 配置收敛）：
每次属性访问实时读取，支持配置热重载，不再维护 refresh_runtime_config 样板。

BASE_DIR 默认值不写死项目名：配置留空时按仓库根派生。
"""

import os

from common.paths import get_repo_root
from common.settings import make_lazy_attrs

_SPEC = {
    "BASE_DIR": (
        "gonghao",
        "base_dir",
        lambda: os.path.join(get_repo_root(), "modules", "monitor", "gonghao"),
    ),
    "REMOTE_LOG_PATH": (
        "gonghao",
        "remote_log_path",
        "/logs/hsh/common/hsh-mini-common-service-mpaasEnd.log",
    ),
    "THRESHOLD": ("gonghao", "threshold", 300),
    "LOG_BACKUP_BASE_DIR": ("gonghao", "log_base_path", "/hsh/mpass/common"),
    "LOG_BACKUP_FILE_PREFIX": (
        "gonghao",
        "log_file_prefix",
        "hsh-mini-common-service-mpaasEnd",
    ),
    "LOG_BACKUP_GROUP": ("gonghao", "log_backup_group", "log"),
    "LOG_BACKUP_MPAASEND_PATTERN": (
        "gonghao",
        "log_backup_mpaasend_pattern",
        "/hsh/mpass/common/10.108.232.*/hsh-mini-common-service-mpaasEnd*{date}_{hour:02d}*",
    ),
    "LOG_BACKUP_USER": ("gonghao", "log_backup_user", "wasadmin"),
    "SPECIAL_RULES": (
        "gonghao",
        "special_rules",
        [{"pattern": "/carry/reApply", "min_count": 600}],
    ),
    "BATCH_SIZE": ("gonghao", "batch_size", 100),
    "FIND_TIMEOUT": ("gonghao", "find_timeout", 180),
    "READ_BATCH_TIMEOUT": ("gonghao", "read_batch_timeout", 300),
}

__getattr__ = make_lazy_attrs(_SPEC)
