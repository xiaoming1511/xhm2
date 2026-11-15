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
# OCR 批次二十七：realpath 归一化——abspath 不解析软链，经符号链接导入
# （bin/xhm 软链到发布目录 / venv editable install）时 _ROOT 是链接路径，
# `from common.X import ...` 可能失败，且仓库根会以两种拼写重复进 sys.path
# （下面的字符串比较守卫抓不住这种情况）。
_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if _ROOT not in sys.path:
    # OCR 批次二十七：append 而非 insert(0)——插在最前会让仓库根目录里的
    # modules/、common/ 等遮蔽同名标准库/第三方包；common 不是标准库名，
    # append 同样保证绝对导入生效且无遮蔽风险。
    sys.path.append(_ROOT)

__all__ = ["_ROOT"]
