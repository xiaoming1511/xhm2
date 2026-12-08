#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""列出某个底层符号的全部调用点（改签名之前先跑一遍）。

背景：改 ``common`` 里一个函数的入参，靠 grep 找调用点容易漏——同一个符号可能
以三种形态出现，``grep`` 只能命中其中一部分：

1. ``from common.ssh_utils import run_remote_command`` 后直接 ``run_remote_command(...)``；
2. ``from common import ssh_utils`` 后 ``ssh_utils.run_remote_command(...)``；
3. 经门面 ``from common.utils import run_remote_command``（再导出），调用形态同 1。

本命令用 AST 解析全仓（而非正则），把三种形态一并列出，并给出定义位置与导入行，
让「加一个默认参数」这类改动变成一次可核对的清单，而不是一次全仓搜索。

用法::

    xhm impact common.ssh_utils.run_remote_command
    xhm impact run_remote_command --json
    xhm impact run_remote_command --all      # 连 archive/ 一起扫

退出码：0 = 找到调用点，1 = 没找到（多半是符号名写错或已改名）。
"""

from __future__ import annotations

import ast
import json
import os
import sys
from typing import Any

# 扫描范围：仓库内的包目录。archive/ 默认排除（历史归档，不参与演进），
# 用 --all 时才纳入。
_PACKAGES = ("common", "modules", "menus", "xhm", "tests")
_ARCHIVE = "archive"


def _repo_root() -> str:
    """仓库根目录（本文件位于 <root>/xhm/impact.py）。"""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _iter_py_files(root: str, include_archive: bool) -> list[str]:
    """遍历待扫描的 Python 文件。"""
    packages = _PACKAGES + ((_ARCHIVE,) if include_archive else ())
    out: list[str] = []
    for pkg in packages:
        base = os.path.join(root, pkg)
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for name in filenames:
                if name.endswith(".py"):
                    out.append(os.path.join(dirpath, name))
    return sorted(out)


def _split_symbol(symbol: str) -> tuple[str, str]:
    """把 ``a.b.c`` 拆成 (限定前缀, 末段)；无点时前缀为空。"""
    symbol = symbol.strip()
    if "." not in symbol:
        return "", symbol
    prefix, _, name = symbol.rpartition(".")
    return prefix, name


def _match_definition(path: str, tree: ast.AST, name: str) -> list[tuple[int, str]]:
    """找出文件内对 ``name`` 的顶层定义（函数/类/赋值常量）。"""
    hits: list[tuple[int, str]] = []
    for node in getattr(tree, "body", []):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name == name
        ):
            hits.append((node.lineno, node.name))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    hits.append((node.lineno, name))
    return hits


# 解析缓存：同一进程内多次查询（测试、批量核对）不必重复读盘与 parse。
# 键为 (mtime_ns, size)，文件一改自动失效。
_PARSE_CACHE: dict[str, tuple[tuple[int, int], str, ast.AST]] = {}


def _load_source(path: str) -> tuple[str, ast.AST] | None:
    """读取并解析文件；失败返回 None，命中缓存时直接复用。"""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    ident = (stat.st_mtime_ns, stat.st_size)
    cached = _PARSE_CACHE.get(path)
    if cached is not None and cached[0] == ident:
        return cached[1], cached[2]
    try:
        with open(path, encoding="utf-8") as handle:
            source = handle.read()
        tree = ast.parse(source)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None
    _PARSE_CACHE[path] = (ident, source, tree)
    return source, tree


def _import_hit_lines(node: ast.AST, prefix: str, name: str) -> list[int]:
    """import 形态命中的行号。

    - 形态 1 / 3：``from X import name``（限定前缀存在时要求模块名以它开头）；
    - 带模块前缀的 import：``import common.ssh_utils as x``。
    """
    hits: list[int] = []
    if isinstance(node, ast.ImportFrom) and node.level == 0:
        for alias in node.names:
            if alias.name == name and (not prefix or (node.module or "").startswith(prefix)):
                hits.append(node.lineno)
    elif isinstance(node, ast.Import):
        for alias in node.names:
            if prefix and alias.name == prefix:
                hits.append(node.lineno)
    return hits


def _call_hit_snippet(node: ast.AST, name: str, lines: list[str]) -> tuple[int, str] | None:
    """直接调用 ``name(...)`` 的 (行号, 源码片段)；非调用节点返回 None。

    片段超过 100 字符时截断为前 97 字符加省略号，保持既有输出文案。
    """
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
        return None
    if node.func.id != name:
        return None
    snippet = lines[node.lineno - 1].strip() if node.lineno - 1 < len(lines) else ""
    if len(snippet) > 100:
        snippet = snippet[:97] + "..."
    return node.lineno, snippet


def _scan_file(path: str, rel: str, prefix: str, name: str) -> dict[str, list[str]]:
    """扫描单个文件，返回 import/call/attr 三类命中（file:line 形式）。"""
    result: dict[str, list[str]] = {"imports": [], "calls": [], "attrs": []}
    loaded = _load_source(path)
    if loaded is None:
        return result
    source, tree = loaded
    lines = source.splitlines()

    for node in ast.walk(tree):
        for lineno in _import_hit_lines(node, prefix, name):
            result["imports"].append("{}:{}".format(rel, lineno))
        # 形态 2：obj.name(...)；单独归类，供人工确认是否为调用。
        if isinstance(node, ast.Attribute) and node.attr == name:
            result["attrs"].append("{}:{}".format(rel, node.lineno))
        call = _call_hit_snippet(node, name, lines)
        if call is not None:
            lineno, snippet = call
            result["calls"].append("{}:{}  {}".format(rel, lineno, snippet))
    return result


def find_references(symbol: str, include_archive: bool = False) -> dict[str, Any]:
    """定位 ``symbol`` 的定义与全部引用点。

    Args:
        symbol: 形如 ``common.ssh_utils.run_remote_command`` 或裸名 ``run_remote_command``
        include_archive: 是否连 archive/ 一起扫描

    Returns:
        字典：``symbol`` / ``definitions`` / ``imports`` / ``calls`` / ``attrs``
    """
    root = _repo_root()
    prefix, name = _split_symbol(symbol)
    report: dict[str, Any] = {
        "symbol": symbol,
        "root": root,
        "definitions": [],
        "imports": [],
        "calls": [],
        "attrs": [],
    }
    for path in _iter_py_files(root, include_archive):
        rel = os.path.relpath(path, root).replace("\\", "/")
        loaded = _load_source(path)
        if loaded is None:
            continue
        tree = loaded[1]
        defs = _match_definition(path, tree, name)
        if defs:
            report["definitions"].extend("{}:{}".format(rel, line) for line, _ in defs)
        found = _scan_file(path, rel, prefix, name)
        for key in ("imports", "calls", "attrs"):
            report[key].extend(found[key])
    return report


def format_report(report: dict[str, Any]) -> str:
    """把 find_references 的结果渲染成可读文本。"""
    out: list[str] = []
    out.append("符号: {}".format(report["symbol"]))
    definitions = report["definitions"]
    if definitions:
        out.append("定义: " + ", ".join(definitions))
    else:
        out.append("定义: 未找到（裸名可能来自第三方库，或符号名写错）")

    imports = report["imports"]
    calls = report["calls"]
    attrs = report["attrs"]
    out.append("")
    out.append("导入点 {} 处:".format(len(imports)))
    out.extend("  " + item for item in imports)
    out.append("")
    out.append("直接调用 {} 处:".format(len(calls)))
    out.extend("  " + item for item in calls)
    if attrs:
        out.append("")
        out.append("属性访问 {} 处（module.symbol，需人工确认是否调用）:".format(len(attrs)))
        out.extend("  " + item for item in attrs)
    out.append("")
    total = len(imports) + len(calls) + len(attrs)
    if total:
        out.append("共 {} 处引用。改动前逐条核对；新参数务必带默认值，".format(total))
        out.append("这样上面这些调用点可以一行不改（见 docs/EXTENSION_POINTS.md 第 21 节）。")
    else:
        out.append("未发现引用：确认符号名，或用 --all 连 archive/ 一起扫。")
    return "\n".join(out)


def run(argv: list[str]) -> int:
    """命令入口：解析参数并输出引用清单。"""
    symbols = [arg for arg in argv if not arg.startswith("-")]
    if not symbols:
        sys.stderr.write(
            "用法: xhm impact <符号> [--json] [--all]\n"
            "示例: xhm impact common.ssh_utils.run_remote_command\n"
        )
        return 2

    report = find_references(symbols[0], include_archive="--all" in argv)
    if "--json" in argv:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))

    total = len(report["imports"]) + len(report["calls"]) + len(report["attrs"])
    return 0 if total else 1


def revision_hint(symbol: str) -> str | None:
    """给 ``symbol`` 附带一条「怎么改才不用动调用方」的提示（供其它命令复用）。"""
    if "." not in symbol:
        return None
    return "改 {} 时只加关键字参数（带默认值），调用点无需修改".format(symbol)


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
