#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""xhm 自动化运维框架 - 入口包。

本包只是启动壳，业务代码位于仓库根的 ``common/`` / ``modules/`` / ``menus/``：

    /projects/xhm2/
      bin/xhm            # shell 启动器，exec python -m xhm
      framework.yaml     # 单一配置源
      ansible/           # inventory 与 playbook
      common/            # 公共设施
      modules/           # 业务模块
      menus/             # 交互菜单
      xhm/               # ← 本包（入口壳）

导入约定（与 AGENTS.md 一致）：全部沿用顶层绝对导入 ``from common.X import ...``，
其前提是「仓库根在 sys.path」，由本模块与 ``common/__init__.py`` 双向补位。
"""

import os
import sys

# 仓库根（xhm/ 的父目录），业务目录所在位置
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

__all__ = ["_ROOT"]
