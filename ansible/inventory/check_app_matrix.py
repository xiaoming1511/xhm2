#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""应用矩阵自检：主机清单 × 角色应用配置 的一致性闸门。

不引入第二份"应用→IP"真值表。全部结论由以下三处**推导**得出：

  1. hosts.yml / hosts.ini       —— 主机名 ↔ IP ↔ 组归属
  2. group_vars/role_*.yml       —— 角色组 → apps_base（应用名 + 端口）
  3. host_vars/<host>.yml        —— 单机 apps_extra（例外应用）

检查项：
  E1 角色组里登记了主机，但主机清单里不存在（拼写/删除遗漏）
  E2 apps_base 里的应用没有任何主机承载（空角色）
  E3 应用主机（jar*/public* 组）上一个应用都没解析出来
  E4 非应用主机组却出现在 role_* 白名单里（会静默不生效）
  E5 apps_extra 与角色 apps_base 出现同名应用（端口会被覆盖）
  E7 group_vars 里声明的 host_subset_of 不成立（主机区间漂移）

提示项（不算缺陷）：
  N1 同一 apps_base 内应用重名但端口不同 —— 会合并成端口列表，
     由 monitor 逐个检查（例如 gateway 双实例 7010/7011）

用法：
  python check_app_matrix.py                # 打印矩阵 + 告警
  python check_app_matrix.py --strict       # 有 E1-E7 任一项则以 1 退出
  python check_app_matrix.py --app hsh-mini-openapi-service   # 只看某应用落在哪些机器

退出码：0 无阻断项 / 1 有阻断项 / 2 读取失败
"""

from __future__ import annotations

import argparse
import os
import sys

try:
    import yaml
except ImportError:
    sys.stderr.write("需要 PyYAML：pip install pyyaml\n")
    sys.exit(2)

BASE = os.path.dirname(os.path.abspath(__file__))
GROUP_VARS = os.path.join(BASE, "group_vars")
HOST_VARS = os.path.join(BASE, "host_vars")

# 应用主机组的名字前缀，与 xhm/framework.yaml 里 strategy: service_port_map 的 prefix 对应。
APP_PREFIXES = ("jar", "public")


# ---------------------------------------------------------------- 清单读取

def load_hosts():
    """返回 (组名 -> [主机名], 主机名 -> IP)。优先 hosts.yml，回退 hosts.ini。"""
    yml = os.path.join(BASE, "hosts.yml")
    if os.path.exists(yml):
        with open(yml, "r", encoding="utf-8") as fh:
            doc = yaml.safe_load(fh) or {}
        groups, addr = {}, {}
        _walk(doc.get("all", doc), "all", groups, addr)
        groups.pop("all", None)
        groups.pop("ungrouped", None)
        return groups, addr
    return _load_ini(os.path.join(BASE, "hosts.ini"))


def _expand(token):
    """展开 jara[1:8] 形式的区间写法。"""
    token = token.strip()
    if "[" not in token:
        return [token]
    head, _, rest = token.partition("[")
    body, _, tail = rest.partition("]")
    out = []
    for part in body.split(","):
        lo, _, hi = part.partition(":")
        for n in range(int(lo), int(hi or lo) + 1):
            out.append("{}{}{}".format(head, n, tail))
    return out


def _walk(node, name, groups, addr):
    """两遍：先收集 direct/kids，再按 children 递归展开（带记忆，避免重复展开）。"""
    direct, kids = {}, {}

    def collect(n, gname):
        n = n or {}
        direct.setdefault(gname, [])
        kids.setdefault(gname, [])
        for host, hv in (n.get("hosts") or {}).items():
            for h in _expand(str(host)):
                direct[gname].append(h)
                if isinstance(hv, dict) and hv.get("ansible_host"):
                    addr[h] = str(hv["ansible_host"])
                else:
                    addr.setdefault(h, h)
        for var, val in (n.get("vars") or {}).items():
            if var == "ansible_host" and gname != "all":
                for h in direct[gname]:
                    addr[h] = str(val)
        for child, cnode in (n.get("children") or {}).items():
            kids[gname].append(child)
            collect(cnode, child)

    collect(node, name)

    memo = {}

    def resolve(gname, stack=()):
        if gname in memo:
            return memo[gname]
        if gname in stack:
            return []
        out = list(direct.get(gname, []))
        for child in kids.get(gname, []):
            out.extend(resolve(child, stack + (gname,)))
        memo[gname] = out
        return out

    for gname in direct:
        groups[gname] = resolve(gname)


def _load_ini(path):
    groups, children, addr = {}, {}, {}
    cur = None
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            if line.startswith("[") and line.endswith("]"):
                cur = line[1:-1].strip()
                if cur.endswith(":children"):
                    cur = cur[: -len(":children")]
                    children.setdefault(cur, [])
                else:
                    groups.setdefault(cur, [])
                continue
            if cur is None:
                continue
            parts = line.split()
            if cur in children:
                children[cur].append(parts[0])
                continue
            for h in _expand(parts[0]):
                groups.setdefault(cur, []).append(h)
                ip = h
                for item in parts[1:]:
                    if item.startswith("ansible_host="):
                        ip = item.split("=", 1)[1]
                addr[h] = ip
    for parent, kids in children.items():
        bucket = groups.setdefault(parent, [])
        for kid in kids:
            bucket.extend(groups.get(kid, []))
    for k, v in groups.items():
        seen, uniq = set(), []
        for h in v:
            if h not in seen:
                seen.add(h)
                uniq.append(h)
        groups[k] = uniq
    return groups, addr


def _role_files():
    try:
        names = os.listdir(GROUP_VARS)
    except OSError:
        return []
    return sorted(n for n in names if n.startswith("role_") and n.endswith(".yml"))


def _read_role_doc(file_name):
    with open(os.path.join(GROUP_VARS, file_name), "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def load_role_apps():
    """返回 ({角色组: {应用名: 端口或端口列表}}, [(角色, 应用, 合并后的端口)])。

    同名应用声明多个端口时合并成列表，与 xhm/common/inventory_utils.py
    的 _load_role_apps 行为保持一致，不再静默丢弃端口。
    """
    roles, multi = {}, []
    for fn in _role_files():
        doc = _read_role_doc(fn)
        role = fn[:-4]
        apps = {}
        for app in doc.get("apps_base") or []:
            if not isinstance(app, dict) or not app.get("name"):
                continue
            name, port = app["name"], app.get("port")
            if name not in apps:
                apps[name] = port
                continue
            if apps[name] == port:
                continue
            prev = apps[name]
            merged = list(prev) if isinstance(prev, list) else [prev]
            if port not in merged:
                merged.append(port)
            apps[name] = merged
            multi.append((role, name, merged))
        roles[role] = apps
    return roles, multi


def load_subset_assertions():
    """读取 group_vars/role_*.yml 里声明的 host_subset_of 不变式。"""
    out = {}
    for fn in _role_files():
        target = _read_role_doc(fn).get("host_subset_of")
        if target:
            out[fn[:-4]] = str(target)
    return out


def load_host_extras():
    extras = {}
    if not os.path.isdir(HOST_VARS):
        return extras
    for fn in sorted(os.listdir(HOST_VARS)):
        if not fn.endswith(".yml"):
            continue
        with open(os.path.join(HOST_VARS, fn), "r", encoding="utf-8") as fh:
            doc = yaml.safe_load(fh) or {}
        apps = {}
        for a in doc.get("apps_extra") or []:
            if isinstance(a, dict) and a.get("name"):
                apps[a["name"]] = a.get("port")
        if apps:
            extras[fn[:-4]] = apps
    return extras


# ---------------------------------------------------------------- 解析归属

def host_roles(host, groups, role_names):
    """主机归属的角色组（同时匹配 role_x 与 role_x_a/role_x_b）。"""
    out = []
    for gname, hosts in groups.items():
        if host not in hosts:
            continue
        for role in role_names:
            if (gname == role or gname.startswith(role + "_")) and role not in out:
                out.append(role)
    return out


def is_app_host(host, groups):
    for gname, hosts in groups.items():
        if host in hosts and gname.startswith(APP_PREFIXES):
            return True
    return False


def _fmt_port(port):
    if isinstance(port, list):
        return ",".join(str(p) for p in port)
    return str(port)


# ---------------------------------------------------------------- 主流程

def main(argv=None):
    ap = argparse.ArgumentParser(description="应用矩阵自检")
    ap.add_argument("--strict", action="store_true", help="有阻断项则退出码 1")
    ap.add_argument("--app", help="只打印指定应用的主机分布")
    args = ap.parse_args(argv)

    try:
        groups, addr = load_hosts()
        roles, multi = load_role_apps()
        assertions = load_subset_assertions()
        extras = load_host_extras()
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write("读取失败: {}\n".format(exc))
        return 2

    all_hosts = sorted({h for hs in groups.values() for h in hs})
    issues = []

    # E1 角色组里登记了清单中不存在的主机
    for gname, hosts in groups.items():
        for h in hosts:
            if h not in addr:
                issues.append(("E1", gname, h, "组内主机在清单中无地址定义"))

    # E2 空角色
    for role, apps in roles.items():
        covered = [g for g in groups if g == role or g.startswith(role + "_")]
        n = len({h for g in covered for h in groups.get(g, [])})
        if apps and n == 0:
            issues.append(("E2", role, "", "apps_base 有 {} 个应用但无主机承载".format(len(apps))))

    # E3 应用主机无任何应用 + E5 apps_extra 覆盖角色应用
    matrix = {}
    for host in all_hosts:
        app_roles = host_roles(host, groups, list(roles))
        resolved = {}
        for role in app_roles:
            for name, port in roles.get(role, {}).items():
                resolved.setdefault(name, port)
        for name, port in extras.get(host, {}).items():
            if name in resolved:
                issues.append(("E5", host, name,
                               "apps_extra 端口 {} 覆盖角色端口 {}".format(
                                   port, _fmt_port(resolved[name]))))
            resolved[name] = port
        matrix[host] = (app_roles, resolved)
        if is_app_host(host, groups) and not resolved:
            issues.append(("E3", host, "", "属于应用主机组但解析不出任何应用"))

    # E4 角色白名单外的组
    for gname in groups:
        if gname.startswith("role_") and gname not in roles and "_" not in gname[len("role_"):]:
            issues.append(("E4", gname, "", "role_ 组没有对应的 group_vars 文件"))

    # E7 host_subset_of 不变式
    for role, target in assertions.items():
        if target not in groups:
            issues.append(("E7", role, "", "host_subset_of 指向的组 {} 不存在".format(target)))
            continue
        extra_hosts = sorted(set(groups.get(role, [])) - set(groups.get(target, [])))
        for h in extra_hosts:
            issues.append(("E7", role, h,
                           "主机不在 {} 里，{} 的机器集合必须 ⊆ {}".format(target, role, target)))

    # ---- 输出
    if args.app:
        hits = [(h, p) for h, (_, apps) in matrix.items()
                for n, p in apps.items() if n == args.app]
        print("应用 {} 分布在 {} 台主机：".format(args.app, len(hits)))
        for h, p in sorted(hits, key=lambda x: addr.get(x[0], x[0])):
            print("  {:<10} {:<16} port={}".format(h, addr.get(h, h), _fmt_port(p)))
        return 0

    print("清单主机 {} 台，角色 {} 个".format(len(all_hosts), len(roles)))
    print()
    print("{:<28} {:<12} {:<10} {}".format("应用", "端口", "主机数", "所在角色"))
    print("-" * 92)
    app_owner = {}
    for host, (app_roles, apps) in matrix.items():
        for name, port in apps.items():
            app_owner.setdefault(name, {"port": port, "hosts": [], "roles": set()})
            app_owner[name]["hosts"].append(host)
            app_owner[name]["roles"].update(app_roles)
    for name in sorted(app_owner):
        info = app_owner[name]
        print("{:<28} {:<12} {:<10} {}".format(
            name, _fmt_port(info["port"]), len(info["hosts"]),
            ",".join(sorted(info["roles"]))))

    if multi:
        print()
        print("提示 {} 项（不算缺陷）：".format(len(multi)))
        for role, name, ports in multi:
            print("  [N1] {:<14} {:<28} 多端口 {} 会逐个检查".format(
                role, name, _fmt_port(ports)))

    print()
    if issues:
        print("告警 {} 项：".format(len(issues)))
        for code, where, host, msg in issues:
            print("  [{}] {:<18} {:<10} {}".format(code, where, host, msg))
    else:
        print("未发现 E1-E7 类问题。")

    return 1 if (args.strict and issues) else 0


if __name__ == "__main__":
    sys.exit(main())
