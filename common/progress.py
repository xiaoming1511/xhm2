#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
progress.py - 统一进度报告器

支持 JSON 和文本两种进度输出模式。
"""

import json
import sys
import time
from typing import Any, Dict, Optional

# 进度条渲染：交互式终端下优先使用 rich（彩色进度条 + 耗时/剩余时间），
# 管道、重定向、JSON 模式、或 rich 缺失时回退到下方手写的 \r 文本进度条。
try:
    from rich.progress import (
        Progress,
        BarColumn,
        TextColumn,
        TimeElapsedColumn,
        TimeRemainingColumn,
    )
    _RICH_AVAILABLE = True
except ImportError:  # pragma: no cover - rich 为可选依赖
    _RICH_AVAILABLE = False


def _stdout_is_tty() -> bool:
    """当前 stdout 是否为交互终端（测试用 StringIO / 重定向时为 False）。"""
    try:
        return bool(sys.stdout.isatty())
    except Exception:
        return False


class ProgressReporter:
    """统一进度报告器"""
    
    def __init__(
        self,
        total: int,
        json_mode: bool = False,
        description: str = "",
    ):
        """
        初始化进度报告器
        
        Args:
            total: 总任务数
            json_mode: 是否使用 JSON 输出模式
            description: 进度描述
        """
        self.total = total
        self.current = 0
        self.json_mode = json_mode
        self.description = description
        self.start_time = time.time()
        self._last_update = 0.0
        # rich 仅在交互 TTY 且非 JSON 模式启用；其余场景保持原文本输出契约
        self._use_rich = _RICH_AVAILABLE and not json_mode and _stdout_is_tty()
        self._rich_progress: Optional[Any] = None
        self._rich_task: Optional[Any] = None

    def _start_rich(self) -> None:
        """惰性启动 rich 进度条（重复调用无副作用）。"""
        if self._rich_progress is not None:
            return
        self._rich_progress = Progress(
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TextColumn("{task.completed}/{task.total}"),
            TimeElapsedColumn(),
            TimeRemainingColumn(),
        )
        self._rich_task = self._rich_progress.add_task(
            self.description or "进度", total=self.total)
        self._rich_progress.start()

    def _stop_rich(self) -> None:
        """停止 rich 进度条并释放终端（异常安全）。"""
        if self._rich_progress is not None:
            try:
                self._rich_progress.stop()
            finally:
                self._rich_progress = None
                self._rich_task = None

    def _update_rich(self, increment: int, message: str) -> bool:
        """尝试用 rich 渲染一次；成功返回 True，不可用/异常则降级返回 False。"""
        if not self._use_rich:
            return False
        try:
            self._start_rich()
            self._rich_progress.update(  # type: ignore[union-attr]
                self._rich_task, advance=increment,
                description=message or self.description)
            return True
        except Exception:
            self._use_rich = False
            self._stop_rich()
            return False

    def _update_text(self, message: str) -> None:
        """手写 \\r 文本进度条（带更新频率限制）。"""
        now = time.time()
        if now - self._last_update < 0.1 and self.current < self.total:
            return
        self._last_update = now
        percent = int(self.current / self.total * 100) if self.total > 0 else 0
        bar_len = 30
        filled = int(bar_len * self.current / self.total) if self.total > 0 else 0
        bar = "█" * filled + "░" * (bar_len - filled)
        elapsed = time.time() - self.start_time
        eta = (elapsed / self.current * (self.total - self.current)) if self.current > 0 else 0
        sys.stdout.write(
            "\r[{}] {}% ({}/{}) {:.1f}s elapsed, ~{:.1f}s remaining {}".format(
                bar, percent, self.current, self.total, elapsed, eta, message
            )
        )
        sys.stdout.flush()

    def update(self, increment: int = 1, message: str = "") -> None:
        """
        更新进度

        Args:
            increment: 增量
            message: 进度消息
        """
        self.current += increment

        if self.json_mode:
            # JSON 模式：输出结构化进度
            progress_data = {
                "type": "progress",
                "current": self.current,
                "total": self.total,
                "percent": int(self.current / self.total * 100) if self.total > 0 else 0,
                "message": message,
            }
            sys.stdout.write(json.dumps(progress_data, ensure_ascii=False) + "\n")
            return

        # 交互终端优先用 rich 渲染；失败则降级到手写文本进度条
        if not self._update_rich(increment, message):
            self._update_text(message)
    
    def finish(self, message: str = "完成") -> None:
        """
        完成进度
        
        Args:
            message: 完成消息
        """
        elapsed = time.time() - self.start_time
        if self._use_rich:
            self._stop_rich()

        if self.json_mode:
            result_data = {
                "type": "complete",
                "total": self.total,
                "elapsed": round(elapsed, 2),
                "message": message,
            }
            sys.stdout.write(json.dumps(result_data, ensure_ascii=False) + "\n")
        else:
            sys.stdout.write(
                "\n[完成] {} - 共 {} 项，耗时 {:.2f} 秒\n".format(
                    message, self.total, elapsed
                )
            )
    
    def error(self, message: str) -> None:
        """
        报告错误
        
        Args:
            message: 错误消息
        """
        if self._use_rich:
            self._stop_rich()
        if self.json_mode:
            error_data = {
                "type": "error",
                "current": self.current,
                "total": self.total,
                "message": message,
            }
            sys.stderr.write(json.dumps(error_data, ensure_ascii=False) + "\n")
        else:
            sys.stderr.write("\n[错误] {}\n".format(message))
    
    def get_stats(self) -> Dict[str, Any]:
        """获取统计信息"""
        elapsed = time.time() - self.start_time
        return {
            "current": self.current,
            "total": self.total,
            "percent": int(self.current / self.total * 100) if self.total > 0 else 0,
            "elapsed": round(elapsed, 2),
            "rate": round(self.current / elapsed, 2) if elapsed > 0 else 0,
        }


def create_progress_reporter(
    total: int,
    json_mode: bool = False,
    description: str = "",
) -> ProgressReporter:
    """
    创建进度报告器
    
    Args:
        total: 总任务数
        json_mode: 是否使用 JSON 输出模式
        description: 进度描述
    
    Returns:
        ProgressReporter 实例
    """
    return ProgressReporter(total=total, json_mode=json_mode, description=description)
