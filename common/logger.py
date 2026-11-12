#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
logger.py - 统一日志管理模块

提供统一的日志输出功能，支持日志级别、文件输出、控制台输出等。

分工说明：
- utils.py 的 safe_print()：简单输出，快速打印，防 UnicodeEncodeError
- logger.py：完整日志系统，支持级别、文件、格式、轮转

使用场景：
- 快速输出调试信息：safe_print("调试信息")
- 需要日志级别时：log_info("信息", name="module")
- 需要文件输出时：configure_logging(file_output=True)
"""

import os
import sys
import logging
import threading
from logging.handlers import RotatingFileHandler
from typing import Dict, List, Optional

# 日志级别映射
LOG_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}

# 默认配置
DEFAULT_LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
DEFAULT_LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
DEFAULT_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


class XhmLogger:
    """xhm 统一日志管理器"""
    
    _instance = None
    _loggers: Dict[str, logging.Logger] = {}
    
    def __new__(cls):
        """单例模式"""
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance
    
    def __init__(self):
        """初始化日志管理器"""
        if not hasattr(self, '_initialized'):
            self._initialized = True
            self._lock = threading.RLock()
            self._log_dir = DEFAULT_LOG_DIR
            self._log_level = logging.INFO
            self._log_format = DEFAULT_LOG_FORMAT
            self._date_format = DEFAULT_DATE_FORMAT
            self._console_output = True
            self._file_output = False
            self._max_bytes = 10 * 1024 * 1024  # 10MB
            self._backup_count = 5
    
    def configure(
        self,
        log_dir: Optional[str] = None,
        log_level: str = "INFO",
        log_format: Optional[str] = None,
        date_format: Optional[str] = None,
        console_output: bool = True,
        file_output: bool = False,
        max_bytes: int = 10 * 1024 * 1024,
        backup_count: int = 5,
    ) -> None:
        """配置日志管理器
        
        Args:
            log_dir: 日志文件目录
            log_level: 日志级别（DEBUG, INFO, WARNING, ERROR, CRITICAL）
            log_format: 日志格式
            date_format: 日期格式
            console_output: 是否输出到控制台
            file_output: 是否输出到文件
            max_bytes: 单个日志文件最大大小
            backup_count: 日志文件备份数量
        """
        if log_dir:
            self._log_dir = log_dir
            os.makedirs(log_dir, exist_ok=True)
        
        self._log_level = LOG_LEVELS.get(log_level.upper(), logging.INFO)
        
        if log_format:
            self._log_format = log_format
        
        if date_format:
            self._date_format = date_format
        
        self._console_output = console_output
        self._file_output = file_output
        self._max_bytes = max_bytes
        self._backup_count = backup_count

        # 配置变更后重建已缓存 logger 的 handler（评审 P3-14）：
        # 否则 configure(file_output=True) 在首次取 logger 之后调用会静默失效。
        self._reset_loggers()

    def _reset_loggers(self) -> None:
        """移除已缓存 logger 的全部 handler 并清空缓存，使新配置生效。"""
        with self._lock:
            for logger in list(self._loggers.values()):
                for handler in list(logger.handlers):
                    logger.removeHandler(handler)
                    try:
                        handler.close()
                    except Exception:
                        pass
            self._loggers.clear()

    def _build_handlers(self, name: str) -> List[logging.Handler]:
        """按当前配置创建 handler 列表（控制台 + 可选文件）。"""
        formatter = logging.Formatter(self._log_format, self._date_format)
        handlers: List[logging.Handler] = []

        if self._console_output:
            console_handler = logging.StreamHandler(sys.stdout)
            console_handler.setLevel(self._log_level)
            console_handler.setFormatter(formatter)
            handlers.append(console_handler)

        if self._file_output:
            os.makedirs(self._log_dir, exist_ok=True)
            log_file = os.path.join(self._log_dir, f"{name}.log")
            file_handler = RotatingFileHandler(
                log_file,
                maxBytes=self._max_bytes,
                backupCount=self._backup_count,
                encoding="utf-8",
            )
            file_handler.setLevel(self._log_level)
            file_handler.setFormatter(formatter)
            handlers.append(file_handler)

        return handlers

    def get_logger(self, name: str) -> logging.Logger:
        """获取指定名称的 logger

        Args:
            name: logger 名称

        Returns:
            配置好的 logger 实例
        """
        with self._lock:
            cached = self._loggers.get(name)
            if cached is not None:
                return cached

            logger = logging.getLogger(name)
            logger.setLevel(self._log_level)
            # 先入缓存再判重：否则外部已配 handler 的 logger 永远不缓存，
            # 且 configure() 找不到它来重建 handler（评审 P3-14）
            self._loggers[name] = logger
            if logger.handlers:
                return logger

            for handler in self._build_handlers(name):
                logger.addHandler(handler)
            return logger
    
    def debug(self, message: str, name: str = "xhm") -> None:
        """输出 DEBUG 级别日志"""
        self.get_logger(name).debug(message)
    
    def info(self, message: str, name: str = "xhm") -> None:
        """输出 INFO 级别日志"""
        self.get_logger(name).info(message)
    
    def warning(self, message: str, name: str = "xhm") -> None:
        """输出 WARNING 级别日志"""
        self.get_logger(name).warning(message)
    
    def error(self, message: str, name: str = "xhm") -> None:
        """输出 ERROR 级别日志"""
        self.get_logger(name).error(message)
    
    def critical(self, message: str, name: str = "xhm") -> None:
        """输出 CRITICAL 级别日志"""
        self.get_logger(name).critical(message)


# 全局日志管理器实例
_logger_manager = XhmLogger()


def get_logger(name: str = "xhm") -> logging.Logger:
    """获取 logger 实例
    
    Args:
        name: logger 名称
        
    Returns:
        配置好的 logger 实例
    """
    return _logger_manager.get_logger(name)


def configure_logging(
    log_dir: Optional[str] = None,
    log_level: str = "INFO",
    log_format: Optional[str] = None,
    date_format: Optional[str] = None,
    console_output: bool = True,
    file_output: bool = False,
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 5,
) -> None:
    """配置日志系统
    
    Args:
        log_dir: 日志文件目录
        log_level: 日志级别（DEBUG, INFO, WARNING, ERROR, CRITICAL）
        log_format: 日志格式
        date_format: 日期格式
        console_output: 是否输出到控制台
        file_output: 是否输出到文件
        max_bytes: 单个日志文件最大大小
        backup_count: 日志文件备份数量
    """
    _logger_manager.configure(
        log_dir=log_dir,
        log_level=log_level,
        log_format=log_format,
        date_format=date_format,
        console_output=console_output,
        file_output=file_output,
        max_bytes=max_bytes,
        backup_count=backup_count,
    )


# 便捷函数
def log_debug(message: str, name: str = "xhm") -> None:
    """输出 DEBUG 级别日志"""
    _logger_manager.debug(message, name)


def log_info(message: str, name: str = "xhm") -> None:
    """输出 INFO 级别日志"""
    _logger_manager.info(message, name)


def log_warning(message: str, name: str = "xhm") -> None:
    """输出 WARNING 级别日志"""
    _logger_manager.warning(message, name)


def log_error(message: str, name: str = "xhm") -> None:
    """输出 ERROR 级别日志"""
    _logger_manager.error(message, name)


def log_critical(message: str, name: str = "xhm") -> None:
    """输出 CRITICAL 级别日志"""
    _logger_manager.critical(message, name)
