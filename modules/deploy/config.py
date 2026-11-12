#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""部署（beifen）域配置。

业务常量惰性读取 framework.yaml ``ansible_playbook`` / ``beifen`` 节
（评审 P2-8 配置收敛）：每次属性访问实时读取，支持配置热重载，
不再维护 refresh_runtime_config 样板。

playbook 默认值不写死项目名：配置留空时按仓库根派生，
保证 /projects/xhm 与 /projects/xhm2 两套并行部署各读各的剧本。
"""

import os

from common.paths import get_repo_root
from common.settings import make_lazy_attrs

_SPEC = {
    "JAR_PLAYBOOK": (
        "ansible_playbook",
        "jar",
        lambda: os.path.join(get_repo_root(), "ansible", "playbook", "manage_jar.yml"),
    ),
    "SERVICE_PLAYBOOK": (
        "ansible_playbook",
        "service",
        lambda: os.path.join(get_repo_root(), "ansible", "playbook", "manage_service.yml"),
    ),
    "UPDATE_BASE": ("deploy", "update_base", "/app/update"),
    "DEFAULT_DEPLOY_BASE": ("beifen", "default_deploy_base", "/projects/mpass/"),
    "PARALLEL_MAX_WORKERS": ("beifen", "parallel_max_workers", 8),
}

__getattr__ = make_lazy_attrs(_SPEC)
