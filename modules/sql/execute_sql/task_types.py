#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQL 导出「任务类型」注册表（扩展点）。

背景
----
任务 JSON 里的 ``"type"`` 原先在三处写死分支：

* ``task_preparer._validate_task``：``type != "dump"`` 才要求 sql/sqls；
* ``task_preparer._prepare_task``：``dump`` / ``clickhouse`` 两条 if 分支；
* ``execute_sql._execute_task_by_type``：同样两条 if 分支，其余归 sqls。

加一种任务类型（oracle、postgres、只读巡检……）要同时改这三处，且容易漏。
现在改成一处登记：

.. code-block:: python

    from modules.sql.execute_sql.task_types import register_task_type

    def _prepare_oracle(index, task, time_params, label, auto_hint=False):
        ...  # 返回 prepared 字典，None 表示校验失败

    def _execute_oracle(task, prepared, label):
        ...  # 返回 (ok, rows, stderr)

    register_task_type("oracle", _prepare_oracle, _execute_oracle,
                       requires_sql=True, description="Oracle 导出")

登记后 ``task_preparer`` / ``execute_sql`` 的分派代码都不用动，新的 ``type``
立刻可用；``xhm sql --help`` 里的类型列表也是从本表派生的。

回调契约
--------
``prepare(index, task, time_params, label, auto_hint=False) -> Optional[Dict[str, Any]]``
    入参与 ``_prepare_dump`` 一致；返回 ``None`` 表示「校验失败，跳过该任务」
    （调用方会打印「校验失败」），返回 ``{"skipped": True, ...}`` 表示禁用。

``execute(task, prepared, label) -> Tuple[bool, int, str]``
    ``prepared`` 是上面 prepare 的返回值；返回 ``(ok, rows, stderr)``。
    信号量（``sql.max_db_connections``）由调用方套在 execute 外层，处理器
    内部不需要关心并发上限。

未知类型
--------
``get_task_type`` 对未登记的名字**回退到默认类型并告警**，不抛异常：历史
配置里出现过 ``type: sql`` / ``type: SQLS`` 这类写法，直接失败会让原本能跑
的任务突然中断。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Tuple, cast

__all__ = [
    "DEFAULT_TASK_TYPE",
    "TaskExecute",
    "TaskPrepare",
    "TaskType",
    "available_task_types",
    "get_task_type",
    "register_task_type",
    "task_type_names",
]

#: 未登记类型（以及缺省 type）使用的任务类型
DEFAULT_TASK_TYPE = "select"

TaskPrepare = Callable[[int, Dict[str, Any], Dict[str, str], str, bool], Optional[Dict[str, Any]]]
TaskExecute = Callable[[Dict[str, Any], Dict[str, Any], str], Tuple[bool, int, str]]


class TaskType(object):
    """一种任务类型的描述（prepare/execute 两个回调 + 校验元信息）。"""

    __slots__ = ("description", "execute", "name", "prepare", "requires_sql")

    def __init__(
        self,
        name: str,
        prepare: TaskPrepare,
        execute: TaskExecute,
        requires_sql: bool = True,
        description: str = "",
    ) -> None:
        self.name = name
        self.prepare = prepare
        self.execute = execute
        self.requires_sql = requires_sql
        self.description = description

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        return "TaskType(name={!r}, requires_sql={!r})".format(self.name, self.requires_sql)


_TASK_TYPES: dict[str, TaskType] = {}


def register_task_type(
    name: str,
    prepare: TaskPrepare,
    execute: TaskExecute,
    *,
    requires_sql: bool = True,
    description: str = "",
    replace: bool = False,
) -> TaskType:
    """登记一种任务类型。

    Args:
        name: 任务 JSON 里 ``"type"`` 的取值（非空、不含空白）
        prepare: 准备阶段回调，签名见模块文档
        execute: 执行阶段回调，签名见模块文档
        requires_sql: 该类型是否必须提供 ``sql`` / ``sqls``（校验用）
        description: 人类可读说明（用于 ``--help`` 与错误提示）
        replace: 允许覆盖同名登记（仅测试/插件热替换时使用）

    Raises:
        TypeError: prepare/execute 不可调用
        ValueError: 名字为空/含空白，或重名且未给 replace
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("任务类型名不能为空")
    key = name.strip()
    if any(ch.isspace() for ch in key):
        raise ValueError("任务类型名不能包含空白字符: {!r}".format(name))
    if not callable(prepare):
        raise TypeError("任务类型 {} 的 prepare 必须可调用".format(key))
    if not callable(execute):
        raise TypeError("任务类型 {} 的 execute 必须可调用".format(key))
    if key in _TASK_TYPES and not replace:
        raise ValueError("任务类型 {} 已登记（如需覆盖请传 replace=True）".format(key))
    spec = TaskType(
        key, prepare, execute, requires_sql=bool(requires_sql), description=str(description or "")
    )
    _TASK_TYPES[key] = spec
    return spec


def get_task_type(name: Any) -> TaskType:
    """按名字取任务类型；未登记/非字符串一律回退默认类型。"""
    key = name.strip() if isinstance(name, str) else ""
    spec = _TASK_TYPES.get(key)
    if spec is not None:
        return spec
    if key and key != DEFAULT_TASK_TYPE:
        _warn_once(key)
    return _TASK_TYPES[DEFAULT_TASK_TYPE]


def task_type_names() -> list[str]:
    """已登记的任务类型名（排序）。"""
    return sorted(_TASK_TYPES)


def available_task_types() -> list[str]:
    """已登记任务类型的展示串（``名字: 说明``），用于帮助信息。"""
    names = task_type_names()
    return [
        "{}: {}".format(n, _TASK_TYPES[n].description) if _TASK_TYPES[n].description else n
        for n in names
    ]


_WARNED: set[str] = set()


def _warn_once(name: str) -> None:
    """未知类型只告警一次，避免批量任务刷屏。"""
    if name in _WARNED:
        return
    _WARNED.add(name)
    from common.utils import safe_print

    safe_print(
        "[!] 未知任务类型 {!r}，按 {} 处理（可用: {}）".format(
            name, DEFAULT_TASK_TYPE, ", ".join(task_type_names())
        )
    )


# ---------------------------------------------------------------------------
# 内置类型：用延迟 import 拿实现，避免与 task_preparer / execute_sql 循环导入
# （两个模块都会 import 本文件登记/查表）。
# ---------------------------------------------------------------------------


def _preparer() -> Any:
    from modules.sql.execute_sql import task_preparer

    return task_preparer


def _executor() -> Any:
    from modules.sql.execute_sql import execute_sql

    return execute_sql


def _prepare_select(
    index: int,
    task: Dict[str, Any],
    time_params: Dict[str, str],
    label: str,
    auto_hint: bool = False,
) -> Optional[Dict[str, Any]]:
    return cast(
        Optional[Dict[str, Any]],
        _preparer()._prepare_select(index, task, time_params, label, auto_hint),
    )


def _prepare_dump(
    index: int,
    task: Dict[str, Any],
    time_params: Dict[str, str],
    label: str,
    auto_hint: bool = False,
) -> Optional[Dict[str, Any]]:
    return cast(
        Optional[Dict[str, Any]],
        _preparer()._prepare_dump(index, task, time_params, label, auto_hint),
    )


def _prepare_clickhouse(
    index: int,
    task: Dict[str, Any],
    time_params: Dict[str, str],
    label: str,
    auto_hint: bool = False,
) -> Optional[Dict[str, Any]]:
    return cast(
        Optional[Dict[str, Any]],
        _preparer()._prepare_clickhouse(index, task, time_params, label, auto_hint),
    )


def _execute_sqls(
    task: Dict[str, Any], prepared: Dict[str, Any], label: str
) -> Tuple[bool, int, str]:
    return cast(Tuple[bool, int, str], _executor()._execute_sqls(task, prepared, label))


def _execute_dump(
    task: Dict[str, Any], prepared: Dict[str, Any], label: str
) -> Tuple[bool, int, str]:
    return cast(Tuple[bool, int, str], _executor()._execute_dump(task, prepared, label))


def _execute_clickhouse(
    task: Dict[str, Any], prepared: Dict[str, Any], label: str
) -> Tuple[bool, int, str]:
    return cast(Tuple[bool, int, str], _executor()._execute_clickhouse(task, prepared, label))


register_task_type(
    DEFAULT_TASK_TYPE,
    _prepare_select,
    _execute_sqls,
    requires_sql=True,
    description="MySQL 查询导出（sql/sqls，默认类型）",
)
register_task_type(
    "dump", _prepare_dump, _execute_dump, requires_sql=False, description="mysqldump 整库/整表导出"
)
register_task_type(
    "clickhouse",
    _prepare_clickhouse,
    _execute_clickhouse,
    requires_sql=True,
    description="ClickHouse 查询导出",
)
