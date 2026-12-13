#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主机标识解析（Ansible 目标名）。

Ansible playbook 的 ``hosts: "{{ target }}"`` 只匹配**清单里的主机名或组名**，
IP 只是 ``ansible_host`` 属性。直接传 IP 得到 ``no hosts matched``，而 Ansible
对此不报错——表现为「命令成功、输出为空」，监控会误判成业务异常。

两个入口按严格程度区分：

- :func:`resolve_host_target`：要求**单台主机**，解析失败抛 ``ValueError``
  （file_check 每条规则对应一台机器，多台结果会串味）。
- :func:`normalize_host_token`：宽松，组名/IP 都尽量纠偏，失败原样返回
  （``xhm remote`` 允许整组操作）。
"""

from __future__ import annotations

from common.inventory_utils import get_raw_inventory, parse_ips


def _alias_of_ip(ip: str, addr_map: dict[str, str]) -> str | None:
    """按 IP 反查清单主机名；找不到返回 None。"""
    for name, value in addr_map.items():
        if value == ip:
            return name
    return None


def _single_ip(token: str) -> str:
    """把 IP / 短 IP / 范围写法解析成唯一一个 IP。

    Raises:
        ValueError: 解析不到，或解析出多台
    """
    ips = parse_ips(token)
    if not ips:
        raise ValueError("无法解析 target: {}".format(token))
    if len(ips) > 1:
        raise ValueError("target 解析出 {} 台主机，这里要求单台主机".format(len(ips)))
    return ips[0]


def _single_group_host(
    token: str, hosts_by_group: dict[str, list[dict[str, str]]], addr_map: dict[str, str]
) -> tuple[str, str]:
    """组名转单台主机；组内多于一台时抛 ValueError。

    Raises:
        ValueError: 组内不是恰好一台主机
    """
    names = [name for item in hosts_by_group[token] if (name := item.get("name"))]
    if len(names) != 1:
        raise ValueError("组 {} 含 {} 台主机，这里要求 target 为单台主机".format(token, len(names)))
    return names[0], addr_map.get(names[0], names[0])


def resolve_host_target(token: str) -> tuple[str, str]:
    """把主机标识解析为 (Ansible 目标名, 展示用标识)。

    Args:
        token: 别名、组名、IP 或短 IP

    Returns:
        (清单里可匹配的名字, 展示给用户的标识)

    Raises:
        ValueError: 无法解析，或解析出多台主机
    """
    text = (token or "").strip()
    if not text:
        raise ValueError("target 不能为空")

    inventory = get_raw_inventory()
    addr_map = inventory.get("hosts_addr_map") or {}
    hosts_by_group = inventory.get("hosts_by_group") or {}
    all_hosts = inventory.get("hosts") or []

    # 1) 主机别名：清单里就是这么写的。
    #    OCR 批次七：addr_map 只收录显式写了 ansible_host= 的主机，
    #    未写 ansible_host 的主机（主机名本身即地址，YAML 里常见 `web1:` 空值
    #    写法）不在其中；这类主机名原先会落到 IP 解析分支并抛出误报的
    #    ValueError——用 all_hosts 兜底，命中即原样返回。
    if text in addr_map:
        return text, addr_map[text]
    if text in all_hosts:
        return text, text

    # 2) 组名：只允许组内单台
    if text in hosts_by_group:
        return _single_group_host(text, hosts_by_group, addr_map)

    # 3) IP / 短 IP / 范围：反查别名，保证 Ansible 能匹配。
    #    反查不到别名时，仅当该 IP 本身就是清单主机名（清单用 IP 命名主机
    #    的场景）才允许直接返回；否则 Ansible 的 hosts pattern 匹配不到
    #    任何主机，任务静默空跑（no hosts matched 且退出码为 0）。
    ip = _single_ip(text)
    alias = _alias_of_ip(ip, addr_map)
    if alias:
        return alias, ip
    if ip in all_hosts:
        return ip, ip
    raise ValueError(
        "无法解析 target {!r}：不是清单中的主机/组，解析出的 IP {!r} "
        "也反查不到别名（继续执行将匹配不到任何主机）".format(text, ip)
    )


def normalize_host_token(token: str) -> str:
    """把主机标识尽量转成清单能匹配的名字（组名/别名原样，IP 反查别名）。

    与 :func:`resolve_host_target` 的区别：不做「必须单台主机」的限制，识别
    不了时**原样返回**。用于 ``xhm remote`` 这类允许整组操作的场景 —— 那里 IP
    同样匹配不到主机，但组名是合法输入，不能一刀切报错。

    Args:
        token: 用户输入的主机标识

    Returns:
        清单里能匹配到的名字；无法判断时返回原值
    """
    text = (token or "").strip()
    if not text:
        return text

    inventory = get_raw_inventory()
    addr_map = inventory.get("hosts_addr_map") or {}

    if text in addr_map or text in (inventory.get("hosts_by_group") or {}):
        return text

    # 广播/本地/通配符目标不是主机名，必须原样透传给 Ansible，绝不能被下面的
    # IP 解析改写成主机名或空串（安全语义：广播范围一旦被收窄/改写，命令就会
    # 静默作用于错误的主机集合）。按逗号逐段判断：``all,web1`` 整串不是模式，
    # 但其中一段是 —— 交给 Ansible 自己按逗号列表处理，不能只留 web1。
    # 注意不含 "["：``jara[1:3]`` 是本项目支持的范围语法，由 parse_ips 展开。
    if any(_is_ansible_pattern(part) for part in text.split(",")):
        return text

    return _resolve_token_via_ips(text, addr_map)


def _is_ansible_pattern(text: str) -> bool:
    """Ansible 广播/本地/通配符模式（不含 ``[`` 范围语法）：必须原样透传。"""
    return text.lower() in ("all", "local") or any(ch in text for ch in "*?")


def _resolve_token_via_ips(text: str, addr_map: dict[str, str]) -> str:
    """把 token 当 IP/范围解析后反查别名；解析不出任何主机时原样返回。"""
    try:
        ips = parse_ips(text)
    except ValueError:
        return text
    if not ips:
        # 解析不到任何主机时原样返回（例如 ``a,b`` 两个 token 都不可解析）：
        # 旧实现会走多 IP 分支拼成空串，把广播/逗号列表静默改写掉。
        return text
    if len(ips) == 1:
        return _alias_of_ip(ips[0], addr_map) or text
    # OCR 批次二十五：逗号分隔的多 IP（如 `1,2`）与多台主机一样
    # 匹配不到任何主机名，会静默空跑——逐个反查别名后再拼回。
    return ",".join([_alias_of_ip(ip, addr_map) or ip for ip in ips])
