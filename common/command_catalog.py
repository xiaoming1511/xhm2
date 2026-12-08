#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""命令目录：命令名 / 别名 / 分组 / 说明 / 模块路径的唯一来源。

背景（评审：命令表三份维护）
------------------------------
同一个命令原先登记在三处：

1. ``xhm/__main__.py`` 的 ``_SPEC`` 表（分组、说明、模块路径）；
2. 各业务模块底部的 ``register_module_entry(command=..., aliases=[...],
   help_text=...)``（别名、说明）；
3. ``completions/xhm.bash`` 的 ``commands=`` 静态列表（补全候选）。

三处不一致时不会报错，只会静默错位：``xhm help`` 显示一个别名、实际路由
认另一个别名、Tab 补全又不认第三个。本模块把这件事收敛成一处，其余位置
全部改为读取本模块：

- ``xhm help`` / ``xhm <cmd>``：``common.command_catalog.iter_commands()``
- 模块自注册：``register_module_entry("alert")`` 即可，别名/说明自动补齐
- bash 补全：``xhm help --commands`` 现取，不再维护静态列表

新增业务命令（只改两处，且都不在 ``common/`` 的调度逻辑里）
------------------------------------------------------------
::

    # 1) 这里登记一条
    register_command_spec(CommandSpec(
        name="check-redis", aliases=("redis",), group="监控",
        help_text="Redis 存活检测",
        module="modules.monitor.check_redis.check_redis"))

    # 2) 模块底部自注册
    register_module_entry("check-redis")

只在脚本模式（crontab）使用、不需要 ``xhm`` 子命令的模块不必登记。
"""

from __future__ import annotations

from typing import Sequence

#: 分组展示顺序（help 输出按此顺序打印）
_GROUP_ORDER: tuple[str, ...] = ("监控", "数据", "部署", "告警", "工具", "菜单", "内置")


class CommandSpec:
    """一条命令登记项（不可变，登记后不再修改）。

    Attributes:
        name: 命令名（``xhm <name>``）
        group: help 里的分组（见 :data:`_GROUP_ORDER`）
        help_text: 一行说明
        module: 业务模块导入路径；``None`` 表示内置命令（由 ``xhm/__main__.py`` 实现）
        aliases: 别名元组（``xhm <alias>`` 等价于 ``xhm <name>``）
    """

    __slots__ = ("aliases", "group", "help_text", "module", "name")

    def __init__(
        self,
        name: str,
        group: str,
        help_text: str,
        module: str | None = None,
        aliases: Sequence[str] = (),
    ) -> None:
        self.name = str(name)
        self.group = str(group)
        self.help_text = str(help_text)
        self.module = module
        self.aliases = tuple(str(a) for a in (aliases or ()))

    # 便于日志与测试断言
    def __repr__(self) -> str:
        return "CommandSpec(name={!r}, group={!r}, module={!r}, aliases={!r})".format(
            self.name, self.group, self.module, self.aliases
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, CommandSpec):
            return NotImplemented
        return (self.name, self.group, self.help_text, self.module, self.aliases) == (
            other.name,
            other.group,
            other.help_text,
            other.module,
            other.aliases,
        )

    def __hash__(self) -> int:
        return hash((self.name, self.group, self.help_text, self.module, self.aliases))


#: 登记表（列表保持声明顺序，help 分组内按此顺序展示）
_SPECS: list[CommandSpec] = []
_NAME_INDEX: dict[str, CommandSpec] = {}
_ALIAS_INDEX: dict[str, str] = {}


def _validate_alias(spec: CommandSpec, alias: str, replace: bool) -> None:
    """校验单个别名：非空、未被其他命令占用、不与已有命令名冲突。"""
    if not alias.strip():
        raise ValueError("命令 {} 的别名为空".format(spec.name))
    if alias == spec.name:
        return
    owner = _ALIAS_INDEX.get(alias) or (alias if alias in _NAME_INDEX else None)
    if owner is not None and owner != spec.name and not replace:
        raise ValueError("别名 {!r} 已被命令 {} 占用（登记 {} 时）".format(alias, owner, spec.name))
    if alias in _NAME_INDEX and alias != spec.name and not replace:
        raise ValueError("别名 {!r} 与已有命令名冲突（登记 {} 时）".format(alias, spec.name))


def _validate_spec(spec: CommandSpec, replace: bool) -> None:
    """登记前的静态校验（类型/命令名/分组/重名/别名冲突）。"""
    if not isinstance(spec, CommandSpec):
        raise TypeError("register_command_spec 需要 CommandSpec: {!r}".format(spec))
    if not spec.name.strip():
        raise ValueError("命令名不能为空")
    if spec.group not in _GROUP_ORDER:
        raise ValueError(
            "分组 {!r} 未登记（可用: {}）——如需新分组请加进 "
            "common.command_catalog._GROUP_ORDER".format(spec.group, ", ".join(_GROUP_ORDER))
        )
    if spec.name in _NAME_INDEX and not replace:
        raise ValueError("命令已登记: {}".format(spec.name))
    for alias in spec.aliases:
        _validate_alias(spec, alias, replace)


def _unregister_existing(name: str) -> None:
    """replace 场景：先摘掉旧登记项及其全部旧别名。"""
    if name not in _NAME_INDEX:
        return
    _SPECS.remove(_NAME_INDEX[name])
    for alias, owner in list(_ALIAS_INDEX.items()):
        if owner == name:
            del _ALIAS_INDEX[alias]


def _commit_spec(spec: CommandSpec) -> None:
    """把校验通过的登记项写入别名/命令/顺序三个索引。"""
    for alias in spec.aliases:
        if alias != spec.name:
            _ALIAS_INDEX[alias] = spec.name
    _NAME_INDEX[spec.name] = spec
    _SPECS.append(spec)


def register_command_spec(spec: CommandSpec, *, replace: bool = False) -> None:
    """登记一条命令。

    Args:
        spec: 命令登记项
        replace: 同名命令/别名已存在时是否覆盖

    Raises:
        TypeError: ``spec`` 不是 :class:`CommandSpec`
        ValueError: 命令名为空、分组未登记、重名/别名冲突且未 ``replace``
    """
    _validate_spec(spec, replace)
    _unregister_existing(spec.name)
    _commit_spec(spec)


def iter_commands() -> tuple[CommandSpec, ...]:
    """返回全部命令登记项（按声明顺序）。"""
    return tuple(_SPECS)


def group_order() -> tuple[str, ...]:
    """返回 help 的分组展示顺序。"""
    return _GROUP_ORDER


def get_command_spec(name: str) -> CommandSpec | None:
    """按命令名或别名查找登记项（找不到返回 ``None``）。"""
    key = str(name or "").strip()
    if not key:
        return None
    if key in _NAME_INDEX:
        return _NAME_INDEX[key]
    real = _ALIAS_INDEX.get(key)
    return _NAME_INDEX.get(real) if real else None


def commands_in_group(group: str) -> list[CommandSpec]:
    """返回某分组下的命令（按声明顺序）。"""
    return [spec for spec in _SPECS if spec.group == group]


def all_command_names() -> list[str]:
    """返回全部补全候选：命令名 + 别名（按声明顺序，去重）。"""
    names: list[str] = []
    for spec in _SPECS:
        names.append(spec.name)
        names.extend(spec.aliases)
    return list(dict.fromkeys(names))


def alias_map() -> dict[str, str]:
    """返回 别名 -> 命令名 映射（副本）。"""
    return dict(_ALIAS_INDEX)


def module_map() -> dict[str, str]:
    """返回 命令名 -> 模块导入路径（仅业务命令）。"""
    return {spec.name: spec.module for spec in _SPECS if spec.module}


# --------------------------------------------------------------- 命令登记
# 分组/说明/模块路径与业务模块自注册同源：模块底部只需
# register_module_entry("<命令名>")，别名与说明从这里补齐，不再各写一份。
for _spec in (
    CommandSpec(
        "monitor",
        "监控",
        "进程监控（jar/nginx/redis/nacos）",
        "modules.monitor.process_monitor.monitor",
    ),
    CommandSpec(
        "check-nacos",
        "监控",
        "Nacos 实例/配置一致性巡检",
        "modules.monitor.check_nacos.check_nacos",
        ("nacos",),
    ),
    CommandSpec(
        "check-nginx",
        "监控",
        "Nginx 进程与端口存活检测",
        "modules.monitor.check_nginx.check_nginx",
        ("nginx",),
    ),
    CommandSpec(
        "check-files",
        "监控",
        "文件存在性监控（配置驱动）",
        "modules.monitor.file_check_monitor.check_files",
        ("filecheck",),
    ),
    CommandSpec(
        "dispatch", "监控", "并发监控调度分发", "modules.monitor.dispatch_monitor.dispatch_monitor"
    ),
    CommandSpec(
        "sql-execute",
        "数据",
        "SQL / ClickHouse 批量执行导出",
        "modules.sql.execute_sql.execute_sql",
        ("sql",),
    ),
    CommandSpec(
        "sql-query", "数据", "业务参数开关查询/修改", "modules.sql.queryAndUpdate_sql", ("query",)
    ),
    CommandSpec(
        "dpzs", "数据", "DPZS 数据报表（v1/v2/v3/collect）", "modules.report.dpzs_data.dpzs"
    ),
    CommandSpec(
        "deploy-beifen",
        "部署",
        "JAR 包增量部署（MD5 校验）",
        "modules.deploy.beifen.beifen",
        ("beifen",),
    ),
    CommandSpec(
        "deploy-sync",
        "部署",
        "多主机并行 rsync 分发",
        "modules.deploy.deploy_sync.deploy_sync",
        ("sync",),
    ),
    CommandSpec(
        "deploy-ansible",
        "部署",
        "Ansible JAR 服务管理",
        "modules.deploy.run_ansible.run_ansible",
        ("ansible",),
    ),
    CommandSpec("alert", "告警", "监控结果扫描与短信告警", "modules.alert.sendsms.alert"),
    CommandSpec(
        "service",
        "工具",
        "统一服务管理（Nacos/Nginx/Redis）",
        "modules.tools.manage_service",
        ("svc",),
    ),
    CommandSpec("remote", "工具", "远程操作（cmd/cfg/copy/fetch/clean/archive）"),
    CommandSpec("search", "工具", "跨主机日志关键字检索"),
    CommandSpec("config", "工具", "查看/校验框架配置（--validate）"),
    CommandSpec("env", "工具", "运行环境自检（ansible/清单/locale）", None, ("doctor",)),
    CommandSpec("services", "工具", "列出监控服务类型"),
    CommandSpec("code_quality", "工具", "仓库代码质量静态检查"),
    CommandSpec("impact", "工具", "列出底层符号的全部调用点（改签名前先跑）"),
    CommandSpec("menu-hshyj", "菜单", "应急参数管理菜单", "menus.hshyj.hshyj", ("hshyj",)),
    CommandSpec("menu-hshsz", "菜单", "应用上载菜单", "menus.hshsz.hshsz", ("hshsz",)),
    CommandSpec(
        "menu-ch",
        "菜单",
        "常用 ClickHouse 查询（nycx / nyshowerror）",
        "menus.ch_query.ch_query",
        ("chq",),
    ),
    CommandSpec("help", "内置", "显示本帮助"),
    CommandSpec("version", "内置", "显示版本号"),
):
    register_command_spec(_spec)
