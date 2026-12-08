#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""部署（beifen）域配置。

业务常量惰性读取 framework.yaml ``ansible_playbook`` / ``beifen`` / ``deploy``
节（评审 P2-8 配置收敛；OCR 批次二十六：docstring 原先漏了 ``deploy`` 节，
UPDATE_BASE 实际读的是 deploy.update_base）：每次属性访问实时读取，
支持配置热重载，不再维护 refresh_runtime_config 样板。

playbook 默认值不写死项目名：配置留空时按仓库根派生，
保证 /projects/xhm 与 /projects/xhm2 两套并行部署各读各的剧本。
"""

from common.paths import get_playbook_path
from common.settings import SpecTable, make_lazy_attrs

_SPEC: SpecTable = {
    # OCR 批次二十六：playbook 路径改走 common.paths.get_playbook_path——
    # 原先直接拼接 get_repo_root()/ansible/playbook，绕过了该函数支持的
    # XHM_PLAYBOOK_DIR/ANSIBLE_PLAYBOOK_DIR 环境变量与 ansible.playbook_dir
    # 配置项（common/ansible_ops.py、xhm/remote_cmd.py 都走它）。环境变量
    # 指向别处时本模块原先会指向不存在的文件且只有这两条命令失效。
    # get_playbook_path 未配置时同样回落 <repo_root>/ansible/playbook，
    # 默认行为不变。
    "JAR_PLAYBOOK": (
        "ansible_playbook",
        "jar",
        lambda: get_playbook_path("manage_jar.yml"),
    ),
    "SERVICE_PLAYBOOK": (
        "ansible_playbook",
        "service",
        lambda: get_playbook_path("manage_service.yml"),
    ),
    "UPDATE_BASE": ("deploy", "update_base", "/app/update"),
    "DEFAULT_DEPLOY_BASE": ("beifen", "default_deploy_base", "/projects/mpass/"),
    # OCR 批次二十六：parallel_max_workers 只做 int 类型校验、无下界约束，
    # 配成 0/负数会让 ThreadPoolExecutor 直接抛 ValueError 使部署中途失败。
    # 用规范表第 4 个元素钳制到 >=1。
    "PARALLEL_MAX_WORKERS": (
        "beifen",
        "parallel_max_workers",
        8,
        lambda v: max(1, int(v)),
    ),
}

__getattr__ = make_lazy_attrs(_SPEC)
