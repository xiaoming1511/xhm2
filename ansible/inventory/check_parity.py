#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校验 hosts.yml 与 hosts.ini 的结构等价性。

切换清单格式前必须跑一次：确认两个文件的组归属与主机变量完全一致，
否则切换当天会出现"某些主机没被部署"这类难以定位的问题。

比较两项内容：
  1. 每个组的最终主机集合（children 递归展开 + jara[1:8] 范围展开）
  2. 每台主机最终生效的 ansible_host / cluster / enabled

用法：
    python check_parity.py                      # 同目录 hosts.ini vs hosts.yml
    python check_parity.py a.ini b.yml
    python check_parity.py --stats              # 只打印统计

退出码：0 = 完全一致，1 = 存在差异，2 = 文件缺失
"""

import os
import re
import sys
from typing import Any, Dict, List, Set, Tuple

try:
    import yaml
except ImportError:
    sys.exit("需要 PyYAML：pip install pyyaml")

HERE = os.path.dirname(os.path.abspath(__file__))
COMPARE_VARS = ("ansible_host", "cluster", "enabled")

# 类型别名：组 -> 主机列表、组 -> 子组列表、主机 -> 变量表。
# YAML 侧变量值可能是布尔/整数/字符串，统一按 Any 承载（比较前经 norm 归一化）。
Groups = Dict[str, List[str]]
Children = Dict[str, List[str]]
HostVars = Dict[str, Dict[str, Any]]


def expand(name: str) -> List[str]:
    """展开 jara[1:8] 形式的主机范围。"""
    m = re.match(r"^(.+?)\[(\d+):(\d+)\](.*)$", name)
    if not m:
        return [name]
    prefix, lo, hi, suffix = m.groups()
    # OCR 批次二十四：零填充范围必须保留宽度（web[01:05] -> web01..web05），
    # 否则与 YAML 侧展开结果比较时会出现假差异。
    width = max(len(lo), len(hi))
    lo, hi = int(lo), int(hi)
    step = 1 if hi >= lo else -1
    return ["%s%0*d%s" % (prefix, width, i, suffix) for i in range(lo, hi + step, step)]


# OCR 批次二十四：Ansible 原生把 true/True/TRUE/yes/on/1 视为同一布尔，
# INI 侧只能拿到字符串，必须归一化后再与 YAML 布尔比较，否则
# enabled=yes（INI）与 enabled: true（YAML）会产生假不匹配。
TRUTHY = {"true", "yes", "on", "1"}
FALSEY = {"false", "no", "off", "0"}


def norm(value: Any) -> str:
    """把 INI 的字符串与 YAML 的布尔/数字统一成可比较的字符串。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value).strip().lower()
    if text in TRUTHY:
        return "true"
    if text in FALSEY:
        return "false"
    return text


# ----------------------------------------------------------------------------
# INI
# ----------------------------------------------------------------------------
def parse_ini(path: str) -> Tuple[Groups, Children, HostVars]:
    """返回 (组->主机列表, 组->子组列表, 主机->行内变量)。"""
    groups: Groups = {}
    children: Children = {}
    host_vars: HostVars = {}
    current, kind = None, "hosts"
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith(("#", ";")):
                continue
            m = re.match(r"^\[(.+?)\]$", line)
            if m:
                header = m.group(1).strip()
                if ":" in header:
                    name, suffix = header.split(":", 1)
                    current = name.strip()
                    kind = suffix.strip().lower()
                    # 只认 :children / :vars；未知后缀按主机段处理
                    if kind not in ("children", "vars"):
                        kind = "hosts"
                else:
                    current, kind = header, "hosts"
                groups.setdefault(current, [])
                children.setdefault(current, [])
                continue
            if current is None:
                continue
            if kind == "children":
                children[current].append(line.split()[0])
                continue
            if kind == "vars":
                # 组变量段：本工具只比对主机行的行内变量（COMPARE_VARS），
                # 不解析组变量继承。直接跳过——否则 key=value 会被当成子组名
                # 塞进 children，resolve 后变成「幽灵主机」造成假告警。
                continue
            parts = line.split()
            for name in expand(parts[0]):
                groups[current].append(name)
                inline: Dict[str, str] = {}
                for item in parts[1:]:
                    if "=" in item:
                        k, v = item.split("=", 1)
                        inline[k] = v
                if inline:
                    # 同一主机可能出现在多个组，行内变量必须合并而非覆盖，
                    # 否则后出现的组会把先前组的变量整体抹掉。
                    host_vars.setdefault(name, {}).update(inline)
    return groups, children, host_vars


# ----------------------------------------------------------------------------
# YAML
# ----------------------------------------------------------------------------
def walk_yaml(
    node: Any,
    group: str,
    inherited: Dict[str, Any],
    groups: Groups,
    children: Children,
    host_vars: HostVars,
) -> None:
    """递归展开 YAML 清单，把组变量沿继承链下发给主机。"""
    if not isinstance(node, dict):
        return
    own_vars = dict(inherited)
    own_vars.update(node.get("vars") or {})
    for host, hv in (node.get("hosts") or {}).items():
        for name in expand(str(host)):
            groups.setdefault(group, []).append(name)
            merged = dict(own_vars)
            merged.update(hv or {})
            host_vars.setdefault(name, {}).update(merged)
    for child, sub in (node.get("children") or {}).items():
        children.setdefault(group, []).append(child)
        children.setdefault(child, [])
        walk_yaml(sub or {}, child, own_vars, groups, children, host_vars)


def parse_yaml(path: str) -> Tuple[Groups, Children, HostVars]:
    """返回 (组->主机列表, 组->子组列表, 主机->生效变量)。"""
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    groups: Groups = {}
    children: Children = {}
    host_vars: HostVars = {}
    walk_yaml(data.get("all") or {}, "all", {}, groups, children, host_vars)
    # all / ungrouped 是 Ansible 的隐式组，INI 里不存在，不参与比较
    for implicit in ("all", "ungrouped"):
        groups.pop(implicit, None)
        children.pop(implicit, None)
    return groups, children, host_vars


# ----------------------------------------------------------------------------
# 比较
# ----------------------------------------------------------------------------
def resolve(groups: Groups, children: Children) -> Dict[str, Set[str]]:
    """把 children 递归展开，得到每个组的最终主机集合。"""
    memo: Dict[str, Set[str]] = {}

    def walk(g: str, stack: Tuple[str, ...] = ()) -> Set[str]:
        if g in memo:
            return memo[g]
        if g in stack:
            return set()
        acc = set(groups.get(g) or [])
        for child in children.get(g) or []:
            acc |= walk(child, (*stack, g))
        memo[g] = acc
        return acc

    for g in set(list(groups) + list(children)):
        walk(g)
    return memo


def compare(ini: str, yml: str) -> Tuple[List[str], Dict[str, Set[str]], Dict[str, Set[str]]]:
    ini_groups, ini_children, ini_hv = parse_ini(ini)
    yml_groups, yml_children, yml_hv = parse_yaml(yml)
    ini_res = resolve(ini_groups, ini_children)
    yml_res = resolve(yml_groups, yml_children)

    problems: List[str] = []

    only_ini = sorted(set(ini_res) - set(yml_res))
    only_yml = sorted(set(yml_res) - set(ini_res))
    for g in only_ini:
        problems.append("组只在 INI 中存在: %s" % g)
    for g in only_yml:
        problems.append("组只在 YAML 中存在: %s" % g)

    for g in sorted(set(ini_res) & set(yml_res)):
        a, b = ini_res[g], yml_res[g]
        if a != b:
            miss = sorted(a - b)
            extra = sorted(b - a)
            if miss:
                problems.append("组 %s 缺少主机: %s" % (g, ", ".join(miss)))
            if extra:
                problems.append("组 %s 多出主机: %s" % (g, ", ".join(extra)))

    for host in sorted(set(ini_hv) | set(yml_hv)):
        for key in COMPARE_VARS:
            va = norm((ini_hv.get(host) or {}).get(key, ""))
            vb = norm((yml_hv.get(host) or {}).get(key, ""))
            if va != vb:
                problems.append("主机 %s 的 %s: INI=%r YAML=%r" % (host, key, va, vb))

    return problems, ini_res, yml_res


def main(argv: List[str]) -> int:
    if len(argv) > 1 and argv[1] in ("-h", "--help"):
        print(__doc__)
        return 0
    args = [a for a in argv[1:] if not a.startswith("-")]
    ini = args[0] if len(args) > 0 else os.path.join(HERE, "hosts.ini")
    yml = args[1] if len(args) > 1 else os.path.join(HERE, "hosts.yml")

    for path in (ini, yml):
        if not os.path.exists(path):
            print("文件不存在: %s" % path)
            return 2

    problems, ini_res, _yml_res = compare(ini, yml)
    hosts: Set[str] = set()
    for members in ini_res.values():
        hosts |= members

    print("INI : %s" % ini)
    print("YAML: %s" % yml)
    print("组数 %d，唯一主机 %d" % (len(ini_res), len(hosts)))

    if "--stats" in argv:
        print("\n%-16s %s" % ("组", "主机数"))
        for g in sorted(ini_res, key=lambda x: (-len(ini_res[x]), x)):
            print("%-16s %d" % (g, len(ini_res[g])))
        return 0

    if not problems:
        print("\n结论：两种格式完全等价，可以安全切换。")
        return 0

    print("\n发现 %d 处差异：" % len(problems))
    for p in problems:
        print("  - %s" % p)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
