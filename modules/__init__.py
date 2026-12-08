#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""包标记：让 modules.* 以唯一的点分模块名被静态检查与导入。

本仓库同时支持脚本模式（python3 modules/.../x.py）与包模式
（python -m xhm ...）。缺少 __init__.py 时，mypy 会把各目录下的
config.py 等文件当成顶层模块，报 Duplicate module named "config"；
补上包标记后模块名为 modules.sql.config / modules.tools.config 等，
与代码里既有的 from modules.X.config import ... 绝对导入一致。

各包依赖关系松散、无需在初始化时执行逻辑，故本文件只作标记。
"""
