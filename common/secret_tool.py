#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""secret_tool.py - 外部解密工具调用内核（多模块共用）

框架里凡是「配置只放密文、运行时调用本地工具还原明文」的场景，都遵循同一套
协议，此前每个模块各写一遍：

- ``common/clickhouse_client.decrypt_secret``（ClickHouse 口令）
- ``modules/tools/del_redis.get_password``（Redis 口令）

两处都做了「校验工具路径 → 拼 argv 或 stdin → 解析 stdout → 拒绝空口令」，
但细节各自演化（只有 ClickHouse 支持 stdin、只有 Redis 做了节点级环境变量
优先级）。本模块把**协议部分**收敛成一处，模块只保留各自的取值优先级与错误
文案，新增一种数据源（如新数据库口令）时不用再抄一遍工具调用。

[EXTENSION] 新增密文场景时：

1. 取密文与工具路径（框架配置 / 环境变量皆可）；
2. ``reason = check_decrypt_tool(tool)``，为 None 才继续；
3. ``outcome = invoke_decrypt_tool(cipher, tool, run=run_command, ...)``；
4. 按 ``outcome.stage`` 抛各自的 ``XhmError``（``run`` 失败 / ``empty`` 空输出）。

调用方把 ``run`` 显式传进来（依赖注入），好处是各模块的单元测试仍可用
``patch("common.clickhouse_client.run_command")`` 之类的方式拦截——内核不在
自己模块里 import ``run_command``，拦截点不会被绕过。
"""

import os
from typing import Any, Callable, NamedTuple

#: 解密工具默认超时（秒）
DEFAULT_SECRET_TOOL_TIMEOUT = 30

#: 解密过程各阶段：``ok`` / ``run``（工具执行失败）/ ``empty``（输出为空）
STAGE_OK = "ok"
STAGE_RUN_FAILED = "run"
STAGE_EMPTY = "empty"


class DecryptOutcome(NamedTuple):
    """一次解密调用的结果（不抛异常，由调用方决定错误文案与类型）。"""

    stage: str
    plain: str
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        """是否成功拿到非空明文。"""
        return self.stage == STAGE_OK

    @property
    def detail(self) -> str:
        """可直接放进 ``XhmError(detail=...)`` 的诊断文本（截断 300 字符）。"""
        return (self.stderr or self.stdout or "").strip()[:300]


def check_decrypt_tool(tool: str) -> Any:
    """校验解密工具可执行性。

    Args:
        tool: 工具绝对路径（允许为空，空值按未配置处理）

    Returns:
        ``None`` 表示可用；否则返回原因字符串，调用方按值区分错误文案：

        - ``missing``：未配置（空串/纯空白）
        - ``not_found``：路径不存在或不是普通文件
        - ``not_executable``：文件存在但没有可执行权限
    """
    path = str(tool or "").strip()
    if not path:
        return "missing"
    if not os.path.isfile(path):
        return "not_found"
    if not os.access(path, os.X_OK):
        return "not_executable"
    return None


def invoke_decrypt_tool(cipher: str, tool: str,
                        run: Callable[..., Any],
                        *, use_stdin: bool = False,
                        timeout: Any = DEFAULT_SECRET_TOOL_TIMEOUT,
                        stdin_kwarg: str = "stdin_data") -> DecryptOutcome:
    """调用外部解密工具，返回结构化结果（fail-closed，不返回空明文）。

    Args:
        cipher: 密文串（非空；调用方负责判空）
        tool: 工具绝对路径（调用方应先用 :func:`check_decrypt_tool` 校验）
        run: 执行函数，签名与 ``common.utils.run_command`` 一致：返回
            ``(ok, stdout, stderr)``。由调用方注入，便于测试打桩
        use_stdin: True 时密文经 stdin 传入（不进 argv / ps），否则作为第一个参数
        timeout: 超时秒数
        stdin_kwarg: 执行函数接收 stdin 的关键字名（兼容不同实现）

    Returns:
        :class:`DecryptOutcome`；``stage`` 为 ``STAGE_RUN_FAILED`` 或
        ``STAGE_EMPTY`` 时 ``plain`` 一定为空串
    """
    text = str(cipher or "")
    path = str(tool or "").strip()
    if use_stdin:
        ok, stdout, stderr = run([path], timeout=timeout, **{stdin_kwarg: text})
    else:
        ok, stdout, stderr = run([path, text], timeout=timeout)

    if not ok:
        return DecryptOutcome(STAGE_RUN_FAILED, "", stdout or "", stderr or "")
    plain = str(stdout or "").strip()
    if not plain:
        return DecryptOutcome(STAGE_EMPTY, "", stdout or "", stderr or "")
    return DecryptOutcome(STAGE_OK, plain, stdout or "", stderr or "")
