#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
output.py - 统一输出格式化器

默认支持 JSON 和文本两种输出模式（方便 Shell 脚本调用），并且**按名字注册**：
以后要加 yaml / csv / table 等格式，只需

    from common.output import register_formatter
    register_formatter("yaml", MyYamlFormatter)

再让命令用 ``create_formatter(fmt="yaml")`` 即可，**不需要改动本模块**。

自定义格式的契约：工厂函数接受 ``json_mode`` / ``command`` / ``json_indent``
三个关键字参数，返回 ``OutputFormatter`` 子类实例，只需覆盖
``render(payload) -> str``（把结果字典渲染成最终输出文本）。
"""

from __future__ import annotations

import importlib
import json
import sys
from datetime import datetime
from typing import Any, Callable

#: 结构化输出（JSON/YAML…）里结果字典的字段顺序由构造时决定，扩展格式无需关心
_FORMATTER_FACTORIES: dict[str, Callable[..., "OutputFormatter"]] = {}


class OutputFormatter:
    """统一输出格式化器（文本模式为默认实现）。

    子类化即可扩展输出格式，通常只需要覆盖 :meth:`render`：其余
    ``success`` / ``error`` / ``warning`` / ``info`` / ``output_result``
    都只负责收集数据与选择流，不关心最终序列化成什么样子。
    """

    #: 注册表里的名字（``create_formatter(fmt=...)`` 用它查找）
    name = "text"
    #: 文本模式下的消息前缀，子类/实例可覆盖（如加时间戳、彩色 ANSI）
    prefix_success = "[+]"
    prefix_error = "[-]"
    prefix_warning = "[!]"
    prefix_info = "[*]"

    def __init__(self, json_mode: bool = False, command: str = "", *, json_indent: int = 2) -> None:
        """
        初始化输出格式化器

        Args:
            json_mode: 是否使用结构化（JSON）输出模式
            command: 当前命令名称
            json_indent: JSON 缩进空格数（扩展格式可自行决定是否使用）
        """
        self.json_mode = json_mode
        self.command = command
        self.json_indent = json_indent
        self._exit_code = 0
        self._data: dict[str, Any] = {
            "success": True,
            "command": command,
            "timestamp": datetime.now().isoformat(),
            "data": None,
            "errors": [],
            "warnings": [],
            "code": 0,
        }

    # ------------------------------------------------------------------
    # 序列化扩展点
    # ------------------------------------------------------------------
    def render(self, payload: dict[str, Any]) -> str:
        """把结果字典渲染成最终输出文本（扩展格式覆盖此方法）。

        Args:
            payload: 结果字典（键：success/command/timestamp/data/errors/warnings/code）

        Returns:
            待写入 stdout 的文本（不带结尾换行，由 ``output_result`` 补）
        """
        return json.dumps(payload, ensure_ascii=False, indent=self.json_indent)

    # ------------------------------------------------------------------
    # 数据收集
    # ------------------------------------------------------------------
    def set_data(self, data: Any) -> None:
        """设置返回数据"""
        self._data["data"] = data

    def add_error(self, message: str, code: int = 1) -> None:
        """添加错误消息"""
        self._data["errors"].append(message)
        self._data["success"] = False
        self._exit_code = code

    def add_warning(self, message: str) -> None:
        """添加警告消息"""
        self._data["warnings"].append(message)

    def success(self, message: str, data: Any = None) -> None:
        """输出成功消息。

        已经有错误记录时**不再**把 ``success`` 翻回 True、也不清零 ``code`` ——
        否则会出现 ``success: true`` 但 ``errors`` 非空、``code: 1`` 的自相矛盾
        JSON（各命令普遍是「出错时 fmt.error(...) → 结尾统一 fmt.success(汇总)」）。
        退出码仍由 ``output_result()`` 按 ``_exit_code`` 返回。
        """
        if self.json_mode:
            if data is not None:
                self.set_data(data)
            if not self._data["errors"]:
                self._data["success"] = True
                self._data["code"] = 0
        else:
            # OCR 批次二十五：与 JSON 分支同一守卫——已有错误记录时
            # 不再打印 [+] 成功横幅，否则文本模式「出错时 error →
            # 结尾 success 汇总」的调用惯例仍会给用户打出成功提示。
            if not self._data["errors"]:
                sys.stdout.write("{} {}\n".format(self.prefix_success, message))

    def error(self, message: str, code: int = 1) -> None:
        """输出错误消息（评审 P2-*：code 进入 JSON 并映射退出码）"""
        if self.json_mode:
            self.add_error(message, code=code)
        else:
            sys.stderr.write("{} {}\n".format(self.prefix_error, message))
            self._exit_code = code

    def warning(self, message: str) -> None:
        """输出警告消息"""
        if self.json_mode:
            self.add_warning(message)
        else:
            sys.stdout.write("{} {}\n".format(self.prefix_warning, message))

    def info(self, message: str) -> None:
        """输出信息消息"""
        if self.json_mode:
            pass  # JSON 模式下不输出 info 消息
        else:
            sys.stdout.write("{} {}\n".format(self.prefix_info, message))

    def print(self, message: str) -> None:
        """直接输出消息（不受 json_mode 影响）"""
        sys.stdout.write("{}\n".format(message))

    # ------------------------------------------------------------------
    # 收尾
    # ------------------------------------------------------------------
    def get_json(self) -> str:
        """获取序列化后的结果文本（兼容旧调用；等价于 ``render(self._data)``）"""
        return self.render(self._data)

    def output_result(self) -> int:
        """
        输出最终结果并返回退出码

        Returns:
            退出码: 0=成功，否则为最近一次 error(code) 指定的码（默认 1）
        """
        if self.json_mode:
            self._data["code"] = self._exit_code
            # 扩展格式可能自带结尾换行，统一收敛成一个，避免出现空行
            sys.stdout.write(self.render(self._data).rstrip("\n") + "\n")

        return self._exit_code


class JsonOutputFormatter(OutputFormatter):
    """JSON 输出（默认结构化格式，行为与旧版 ``OutputFormatter(json_mode=True)`` 一致）"""

    name = "json"


def register_formatter(
    name: str, factory: Callable[..., OutputFormatter], *, replace: bool = False
) -> None:
    """注册一种输出格式。

    Args:
        name: 格式名（``create_formatter(fmt=name)`` 用它查找，大小写不敏感）
        factory: 工厂。签名须为 ``factory(*, json_mode, command, json_indent)``，
            返回 ``OutputFormatter`` 子类实例
        replace: 允许覆盖同名格式（默认拒绝，避免两个模块静默互相踩）

    Raises:
        ValueError: name 为空、factory 不可调用，或同名格式已存在且 replace=False
    """
    key = (name or "").strip().lower()
    if not key:
        raise ValueError("输出格式名不能为空")
    if not callable(factory):
        raise ValueError("输出格式工厂必须可调用: {!r}".format(factory))
    if key in _FORMATTER_FACTORIES and not replace:
        raise ValueError("输出格式已注册: {}（需要覆盖请传 replace=True）".format(key))
    _FORMATTER_FACTORIES[key] = factory


def available_formats() -> list[str]:
    """返回已注册的输出格式名（排序后，便于 `--format` 的帮助文案）"""
    return sorted(_FORMATTER_FACTORIES)


def create_formatter(
    json_mode: bool = False, command: str = "", *, fmt: str | None = None, json_indent: int = 2
) -> OutputFormatter:
    """
    创建输出格式化器

    Args:
        json_mode: 是否使用结构化输出模式
        command: 当前命令名称
        fmt: 输出格式名（省略时按 ``json_mode`` 选 "json" / "text"）
        json_indent: JSON 缩进空格数

    Returns:
        OutputFormatter 实例（具体类型取决于注册的格式）

    Raises:
        ValueError: 指定的格式未注册
    """
    name = (fmt or ("json" if json_mode else "text")).strip().lower()
    factory = _FORMATTER_FACTORIES.get(name)
    if factory is None:
        raise ValueError(
            "未知输出格式: {}（可用: {}）".format(name, ", ".join(available_formats()) or "无")
        )
    # 非文本格式一律按结构化处理：success/error 走 _data 收集，输出才完整
    return factory(
        json_mode=bool(json_mode or name != "text"), command=command, json_indent=json_indent
    )


register_formatter(OutputFormatter.name, OutputFormatter)
register_formatter(JsonOutputFormatter.name, JsonOutputFormatter)


def _version_module() -> Any:
    """加载版本元数据模块：包内优先，脚本模式回退顶层 ``version``。

    用 importlib 而非 try/except 双导入，既保留原有的回退行为，又避免同一
    名字在两条分支重复绑定（mypy no-redef）。
    """
    try:
        return importlib.import_module("xhm.version")
    except ImportError:
        return importlib.import_module("version")


def print_version() -> None:
    """打印版本信息"""
    print("xhm v{}".format(_version_module().__version__))


def get_version_json() -> dict[str, str]:
    """获取版本信息（JSON 格式）"""
    mod = _version_module()
    return {
        "version": mod.__version__,
        "author": mod.__author__,
        "description": mod.__description__,
    }
