#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
hshyj.py - 宏盛业务参数管理菜单
复用 menus/menu_tools.py 通用菜单引擎。
支持：查询业务参数、修改业务开关、刷新 Redis 缓存。
"""

import json
import os
import sys
from typing import Callable, Dict, List, Optional, Tuple

import common.utils as utils
from common.paths import get_repo_root
from menus import menu_tools
from menus.menu_tools import MenuItem

safe_print = utils.safe_print
safe_main = utils.safe_main
FileOperationError = utils.FileOperationError
import common.terminal_ui as tui  # noqa: E402  (sys.path 就绪后再导入)

# ================== 脚本及配置路径 ==================
# 按仓库根派生，不绑定项目名：软链切换或项目改名后仍指向本套代码。
_REPO_ROOT = get_repo_root()
HSHYJ_SCRIPT = os.path.join(_REPO_ROOT, "modules", "sql", "queryAndUpdate_sql.py")
REDIS_SCRIPT = os.path.join(_REPO_ROOT, "modules", "tools", "del_redis.py")
CONFIG_FILE = os.path.join(_REPO_ROOT, "menus", "hshyj", "menu_config.json")


def _redis_node_labels() -> Dict[str, str]:
    """Redis 节点标签（评审 P2-9：配置化，缺省回退原值，IP 不再写死在代码）。"""
    from common.framework_config import get as get_config
    configured = get_config("menus", "hshyj_redis_labels", None)
    if isinstance(configured, dict) and configured:
        return {str(k): str(v) for k, v in configured.items()}
    return {
        "1": "Redis节点1(10.108.232.189)",
        "2": "Redis节点2(10.108.232.197)",
        "3": "所有节点",
    }


# Redis 节点选项：序号 -> 显示标签，序号直接作为 ip_num 传给 del_redis.py（3=all）
REDIS_NODE_LABELS = _redis_node_labels()


# ================== 辅助函数 ==================

def _load_config() -> List[dict]:
    """从 JSON 文件加载菜单配置。"""
    if not os.path.exists(CONFIG_FILE):
        safe_print(f"\033[33m警告：配置文件 {CONFIG_FILE} 不存在，将使用空配置。\033[0m")
        return []
    try:
        data = json.loads(utils.read_text_auto(CONFIG_FILE))
    except Exception as e:
        safe_print(f"\033[33m读取配置文件失败：{e}\033[0m")
        return []
    # OCR 批次二十六：配置内容原先不做类型/结构校验就返回给 build_menus()，
    # 那里直接 for it in switch_items 并访问 it['code'] 等，配置文件是对象
    # （dict）或元素缺字段时抛 TypeError/KeyError 直接打到菜单主循环。
    # 此处校验为 list 且每项含 key/code/title，非法项告警并丢弃。
    if not isinstance(data, list):
        safe_print(
            f"\033[33m配置格式错误：期望数组，实际为 {type(data).__name__}，已忽略。\033[0m")
        return []
    required = ("key", "code", "title")
    valid: List[dict] = []
    for it in data:
        if isinstance(it, dict) and all(k in it for k in required):
            valid.append(it)
        else:
            safe_print(f"\033[33m配置项格式错误（缺少 key/code/title），已跳过：{it}\033[0m")
    return valid


def _run_python_file(py_path: str, *args) -> None:
    """执行指定的 Python 脚本。"""
    py_path = os.path.expanduser(py_path)
    if not os.path.isfile(py_path):
        raise FileOperationError("目标脚本不存在", path=py_path)
    cmd = [sys.executable, py_path] + [str(x) for x in args]
    safe_print(f"\033[36m$ {' '.join(cmd)}\033[0m")
    # OCR 批次二十六：子进程退出码原先被丢弃（check=False 且忽略返回值），
    # 脚本失败时菜单静默回到循环，用户误以为修改/刷新成功。至少提示失败。
    rc = utils.run_foreground_command(cmd, check=False)
    if rc != 0:
        safe_print(f"\033[31m命令执行失败，returncode={rc}\033[0m")


def _make_py_runner(py_path: str, *prefix_args) -> Callable:
    """闭包：固定前缀参数，生成 handler callable。"""
    def _runner(*args, **kwargs) -> None:
        """runner"""
        _run_python_file(py_path, *prefix_args + tuple(str(x) for x in args))
    return _runner


def _ask_str(label: str, default: Optional[str] = None,
             example: Optional[str] = None,
             required: bool = False) -> str:
    """兼容的字符串输入（复用 terminal_ui）。"""
    return tui.ask_str(label, default, example=example, required=required)


def _confirm(msg: str = "确认继续操作？输入 YES 确认") -> bool:
    """二次确认。"""
    return tui.confirm_yes(msg)


def _ask_redis_node() -> Optional[Tuple[str]]:
    """
    交互选择 Redis 目标节点。

    序号 1/2/3 直接作为 ip_num 传给 del_redis.py（3=all），无需映射。

    Returns:
        选中节点的 ip_num 参数元组，取消返回 None。
    """
    safe_print("\n请选择目标 Redis 节点：")
    if not REDIS_NODE_LABELS:
        safe_print("\033[33m未配置任何 Redis 节点，操作取消。\033[0m")
        return None
    for seq in sorted(REDIS_NODE_LABELS.keys()):
        safe_print("  {0}. {1}".format(seq, REDIS_NODE_LABELS[seq]))
    # OCR 批次二十六：默认值原先硬编码 "1"，节点标签已配置化，若配置键
    # 不是 "1"/"2"/"3"，直接回车会命中不存在的键并静默取消。默认值改取
    # 当前可用键中的第一个。
    first_key = sorted(REDIS_NODE_LABELS.keys())[0]
    try:
        choice = tui.ask_str("请输入编号", default=first_key, required=True).strip()
    except (EOFError, KeyboardInterrupt):
        return None

    if choice not in REDIS_NODE_LABELS:
        valid = "/".join(sorted(REDIS_NODE_LABELS.keys()))
        safe_print("\033[33m无效选择：{0}，请输入 {1}，操作取消。\033[0m".format(choice, valid))
        return None

    label = REDIS_NODE_LABELS[choice]
    if not _confirm("确认刷新 [{0}] 的缓存？输入 YES 确认".format(label)):
        return None
    return (choice,)


# ================== 菜单构建 ==================

def _make_menu_item(it: dict, script: str, action: str = "") -> MenuItem:
    """根据配置项创建菜单项。"""
    label = f"[{it['code']}] {it['title']}"
    prefix_args = (action,) if action else ()
    return MenuItem(
        key=str(it["key"]),
        title=label,
        hint=f"选择 {it['key']}",
        handler=_make_py_runner(script, *prefix_args, it["code"]),
    )


def build_menus() -> List[MenuItem]:
    """根据配置动态构建菜单对象。"""
    switch_items = _load_config()
    query_menu: List[MenuItem] = []
    update_menu: List[MenuItem] = []
    redis_menu: List[MenuItem] = []

    for it in switch_items:
        query_menu.append(_make_menu_item(it, HSHYJ_SCRIPT, "q"))

        def _make_update_provider(
                example_val: Optional[str] = it.get("example")) -> Callable:
            """make update provider"""
            def _provider() -> Optional[Tuple[str]]:
                """provider"""
                val = _ask_str("请输入新值", example=example_val, required=True)
                if not val:
                    return None
                safe_print(f"\n\033[36m目标值：\033[0m{val}")
                return (val,) if _confirm() else None
            return _provider

        item = _make_menu_item(it, HSHYJ_SCRIPT, "u")
        item.args_provider = _make_update_provider()
        update_menu.append(item)

        # OCR 批次二十八：原为裸字符串表达式（求值后被丢弃的死代码），改为注释
        redis_item = MenuItem(
            key=str(it["key"]),
            title=f"[{it['code']}] {it['title']}",
            hint=f"选择 {it['key']}",
            handler=_make_py_runner(REDIS_SCRIPT, it["code"]),
        )
        redis_item.args_provider = _ask_redis_node
        redis_menu.append(redis_item)

    return [
        MenuItem("1", "查询业务参数 (Query)", "输入 1", submenu=query_menu),
        MenuItem("2", "修改业务开关 (Update)", "输入 2", submenu=update_menu),
        MenuItem("3", "刷新 Redis 缓存", "输入 3", submenu=redis_menu),
    ]


# ================== 入口 ==================

@safe_main
def main() -> None:
    """main"""
    import argparse

    from common.output import create_formatter

    parser = argparse.ArgumentParser(description="和商汇应急脚本")
    parser.add_argument("--list", action="store_true", help="列出菜单结构")
    parser.add_argument("--json", action="store_true", dest="json_mode", help="以 JSON 格式输出")
    args = parser.parse_args()

    if args.list:
        fmt = create_formatter(json_mode=args.json_mode, command="hshyj")
        menus = build_menus()
        menu_data = menu_tools.list_menu_json(menus)
        fmt.success("应急菜单结构", data={"items": menu_data, "config": _load_config()})
        fmt.output_result()
    else:
        menu_tools.main_loop(build_menus(), title="和商汇应急脚本")


if __name__ == "__main__":
    main()


# ============================================================
# cli.py 唯一路由自注册（评审 #2）：import 时注册；
# 脚本模式（python3 xxx.py）运行时由 __main__ guard 跳过
# ============================================================
if __name__ != "__main__":
    from common.entrypoint import register_module_entry
    register_module_entry(
        command="menu-hshyj",
        module_import="menus.hshyj.hshyj",
    aliases=["hshyj"],
        help_text="应急参数管理菜单",
    )
