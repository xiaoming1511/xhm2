#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""xhm 统一异常体系。"""

from __future__ import annotations

from typing import Any


class XhmError(Exception):
    """项目统一业务异常基类。

    用法示例::

        raise XhmError("配置文件不存在", path=path)
        raise SSHConnectionError("SSH 连接失败", host="10.0.0.1")

    所有业务脚本应抛出此异常（或其子类），由 safe_main 统一捕获并格式化输出。
    """

    def __init__(self, message: str, **context: Any) -> None:
        """init"""
        self.context = context
        self.message = message
        super().__init__(self._format())

    def _format(self) -> str:
        """OCR 批次二十八：统一格式化，__init__ 与 __str__ 共用同一份实现，
        避免 context/message 后续被改动时 str(exc) 与 args[0] 口径分叉。"""
        if self.context:
            return "{} [{}]".format(
                self.message,
                ", ".join("{}={}".format(k, v) for k, v in self.context.items()),
            )
        return self.message

    def __reduce__(self) -> Any:
        """pickle 重建时保留 message 与 context（OCR 批次二十五）。

        默认 reduce 只存 args 里的 full_msg，跨进程传递（日志队列/
        多进程 worker）后 self.context 会变成空 dict，丢失定位信息。
        """
        return (self.__class__, (self.message,), {"context": self.context})

    def __setstate__(self, state: dict[str, Any] | None) -> None:
        self.context = (state or {}).get("context") or {}
        self.message = self.args[0] if self.args else str(self)

    def __str__(self) -> str:
        """str"""
        return self._format()


# --- SSH / 远程执行相关 ---


class SSHConnectionError(XhmError):
    """SSH 连接失败异常。"""

    pass


class SSHCommandError(XhmError):
    """SSH 远程命令执行失败异常。"""

    pass


class SCPTransferError(XhmError):
    """SCP 文件传输失败异常。"""

    pass


# --- 保留的兼容别名（向后兼容已使用这些名称的脚本） ---

RemoteError = SSHConnectionError  # 兼容别名


# --- 数据库相关 ---


class MySQLQueryError(XhmError):
    """MySQL 查询执行失败异常。"""

    pass


SqlError = MySQLQueryError  # 兼容别名


# --- 配置相关 ---


class ConfigParseError(XhmError):
    """配置文件解析失败异常。"""

    pass


ConfigError = ConfigParseError  # 兼容别名


# --- Ansible 相关 ---


class AnsibleInventoryError(XhmError):
    """Ansible Inventory 解析失败异常。"""

    pass


# --- 文件 / 网络 / 校验 ---


class FileOperationError(XhmError):
    """文件操作失败异常。"""

    pass


class NetworkError(XhmError):
    """网络连接异常。"""

    pass


class ValidationError(XhmError):
    """参数验证失败异常。"""

    pass
