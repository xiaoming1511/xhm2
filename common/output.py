#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
output.py - 统一输出格式化器

支持 JSON 和文本两种输出模式，方便 Shell 脚本调用。
"""

import json
import sys
from datetime import datetime
from typing import Any, Dict


class OutputFormatter:
    """统一输出格式化器"""

    def __init__(self, json_mode: bool = False, command: str = "") -> None:
        """
        初始化输出格式化器

        Args:
            json_mode: 是否使用 JSON 输出模式
            command: 当前命令名称
        """
        self.json_mode = json_mode
        self.command = command
        self._exit_code = 0
        self._data: Dict[str, Any] = {
            "success": True,
            "command": command,
            "timestamp": datetime.now().isoformat(),
            "data": None,
            "errors": [],
            "warnings": [],
            "code": 0,
        }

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
                sys.stdout.write("[+] {}\n".format(message))

    def error(self, message: str, code: int = 1) -> None:
        """输出错误消息（评审 P2-*：code 进入 JSON 并映射退出码）"""
        if self.json_mode:
            self.add_error(message, code=code)
        else:
            sys.stderr.write("[-] {}\n".format(message))
            self._exit_code = code

    def warning(self, message: str) -> None:
        """输出警告消息"""
        if self.json_mode:
            self.add_warning(message)
        else:
            sys.stdout.write("[!] {}\n".format(message))

    def info(self, message: str) -> None:
        """输出信息消息"""
        if self.json_mode:
            pass  # JSON 模式下不输出 info 消息
        else:
            sys.stdout.write("[*] {}\n".format(message))

    def print(self, message: str) -> None:
        """直接输出消息（不受 json_mode 影响）"""
        sys.stdout.write("{}\n".format(message))

    def get_json(self) -> str:
        """获取 JSON 格式输出"""
        return json.dumps(self._data, ensure_ascii=False, indent=2)

    def output_result(self) -> int:
        """
        输出最终结果并返回退出码

        Returns:
            退出码: 0=成功，否则为最近一次 error(code) 指定的码（默认 1）
        """
        if self.json_mode:
            self._data["code"] = self._exit_code
            sys.stdout.write(self.get_json() + "\n")

        return self._exit_code


def create_formatter(json_mode: bool = False, command: str = "") -> OutputFormatter:
    """
    创建输出格式化器

    Args:
        json_mode: 是否使用 JSON 输出模式
        command: 当前命令名称

    Returns:
        OutputFormatter 实例
    """
    return OutputFormatter(json_mode=json_mode, command=command)


def print_version() -> None:
    """打印版本信息"""
    try:
        from xhm.version import __version__
    except ImportError:
        from version import __version__
    print("xhm v{}".format(__version__))


def get_version_json() -> Dict[str, str]:
    """获取版本信息（JSON 格式）"""
    try:
        from xhm.version import __author__, __description__, __version__
    except ImportError:
        from version import __author__, __description__, __version__
    return {
        "version": __version__,
        "author": __author__,
        "description": __description__,
    }
