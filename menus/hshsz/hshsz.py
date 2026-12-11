#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
hshsz.py - 宏盛上载菜单入口
复用 menus/menu_tools.py 通用菜单引擎。
"""

from __future__ import annotations

import os
from datetime import date
from typing import Any

from common.paths import get_repo_root
from common.utils import safe_main
from menus import menu_tools

# 按仓库根派生，不绑定项目名：软链切换或项目改名后仍指向本套代码。
_REPO_ROOT = get_repo_root()

SCRIPTS: dict[str, str] = {
    "beifen": os.path.join(_REPO_ROOT, "modules", "deploy", "beifen", "beifen.py"),
    "jar": os.path.join(_REPO_ROOT, "modules", "deploy", "run_ansible", "run_ansible.py"),
}


def _build_menu_def() -> list[dict[str, Any]]:
    """构建菜单定义。

    OCR 批次二十六：备份路径默认值里的日期原先在 import 期固化（模块级
    _today 烘进 MENU_DEF）。menu_tools.main_loop 是交互式会话，常驻进程
    跨天后仍会提议昨天的 /app/update/V<yyyymmdd>，把备份悄悄指向过期目录。
    改为在 main() 实际展示菜单时才解析日期。
    """
    today = date.today().strftime("%Y%m%d")
    return [
        {
            "key": "A",
            "title": "应用上载",
            "submenu": [
                {
                    "key": "1",
                    "title": "执行应用备份",
                    "task": {
                        "type": "python",
                        "script": SCRIPTS["beifen"],
                        "prompts": [
                            {
                                "type": "str",
                                "label": "请输入 上载文件路径",
                                "default": f"/app/update/V{today}",
                                "required": True,
                            },
                            {
                                "type": "str",
                                "label": "请输入 上载主机",
                                "example": "jar_a, jar_b",
                                "required": True,
                            },
                        ],
                        "confirm": "确认执行备份？输入 YES 才执行",
                    },
                },
                {
                    "key": "2",
                    "title": "（查看|启动|停止）应用",
                    "task": {"type": "python", "script": SCRIPTS["jar"]},
                },
            ],
        },
    ]


@safe_main
def main() -> None:
    """main"""
    import argparse

    from common.output import create_formatter

    parser = argparse.ArgumentParser(description="应用上载系统")
    parser.add_argument("--list", action="store_true", help="列出菜单结构")
    parser.add_argument("--json", action="store_true", dest="json_mode", help="以 JSON 格式输出")
    args = parser.parse_args()

    # OCR 批次二十八：--json 只在 --list 分支消费，单独传 --json 会被静默
    # 忽略并进入交互菜单，破坏自动化调用方对机器可读输出的预期——显式报错。
    if args.json_mode and not args.list:
        parser.error("--json 仅支持与 --list 一起使用（列出菜单结构）")

    if args.list:
        fmt = create_formatter(json_mode=args.json_mode, command="hshsz")
        menus = menu_tools.build_menu(_build_menu_def())
        menu_data = menu_tools.list_menu_json(menus)
        fmt.success("应用上载菜单结构", data={"items": menu_data})
        fmt.output_result()
    else:
        menu_tools.main_loop(menu_tools.build_menu(_build_menu_def()), title="应用上载系统")


if __name__ == "__main__":
    main()


# ============================================================
# cli.py 唯一路由自注册（评审 #2）：import 时注册；
# 脚本模式（python3 xxx.py）运行时由 __main__ guard 跳过
# ============================================================
if __name__ != "__main__":
    from common.entrypoint import register_module_entry

    register_module_entry("menu-hshsz")
