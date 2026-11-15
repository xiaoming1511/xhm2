#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
error_handler.py - 统一错误处理模块

提供错误码定义、错误日志记录、错误恢复、错误报告生成等功能。

分工说明：
- utils.py 的异常类（XhmError 等）：用于 RAISING 异常（代码中抛出）
- error_handler.py 的错误码：用于 RECORDING 和 REPORTING（记录和报告）

使用场景：
- 代码中遇到错误时：raise SSHConnectionError("连接失败")
- 需要记录错误时：record_error(ErrorCode.SSH_ERROR, "连接失败")
- 需要生成报告时：generate_error_report()
"""

import os
import time
import traceback
from enum import IntEnum
from typing import Any, Callable, Dict, List, Optional, Tuple, Type
from datetime import datetime
from dataclasses import dataclass, field

# 重试策略：优先使用 tenacity（带指数退避/停止条件/保留异常），
# 缺失时回退到下方手写循环，行为与 tenacity 路径等价。
try:
    from tenacity import (
        Retrying as _TenacityRetrying,
        stop_after_attempt as _stop_after_attempt,
        wait_exponential as _wait_exponential,
        retry_if_exception_type as _retry_if_exception_type,
    )
except ImportError:  # pragma: no cover - tenacity 为可选依赖
    _TenacityRetrying = None


class ErrorCode(IntEnum):
    """错误码定义"""
    # 成功
    SUCCESS = 0
    
    # 业务错误 (1xxx)
    BUSINESS_ERROR = 1000
    CONFIG_ERROR = 1100
    VALIDATION_ERROR = 1200
    NOT_FOUND = 1300
    PERMISSION_DENIED = 1400
    
    # 系统错误 (2xxx)
    SYSTEM_ERROR = 2000
    SSH_ERROR = 2100
    NETWORK_ERROR = 2200
    FILE_ERROR = 2300
    DATABASE_ERROR = 2400
    TIMEOUT_ERROR = 2500
    
    # 外部服务错误 (3xxx)
    EXTERNAL_ERROR = 3000
    ANSIBLE_ERROR = 3100
    NACOS_ERROR = 3200
    NGINX_ERROR = 3300


@dataclass
class ErrorInfo:
    """错误信息"""
    code: ErrorCode
    message: str
    details: Optional[Dict[str, Any]] = None
    timestamp: datetime = field(default_factory=datetime.now)
    traceback: Optional[str] = None


class ErrorHandler:
    """统一错误处理器"""
    
    _instance = None
    _errors: List[ErrorInfo] = []
    _max_errors = 1000
    
    def __new__(cls):
        """单例模式"""
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance
    
    def record_error(
        self,
        code: ErrorCode,
        message: str,
        details: Optional[Dict[str, Any]] = None,
        exc: Optional[Exception] = None,
    ) -> ErrorInfo:
        """记录错误
        
        Args:
            code: 错误码
            message: 错误消息
            details: 错误详情
            exc: 异常对象
            
        Returns:
            错误信息
        """
        error_info = ErrorInfo(
            code=code,
            message=message,
            details=details,
            traceback=traceback.format_exc() if exc else None,
        )
        
        self._errors.append(error_info)
        
        # 限制错误记录数量
        if len(self._errors) > self._max_errors:
            self._errors = self._errors[-self._max_errors:]
        
        return error_info
    
    def get_errors(
        self,
        code: Optional[ErrorCode] = None,
        limit: int = 100,
    ) -> List[ErrorInfo]:
        """获取错误记录
        
        Args:
            code: 过滤错误码
            limit: 返回数量限制
            
        Returns:
            错误记录列表
        """
        if code:
            errors = [e for e in self._errors if e.code == code]
        else:
            errors = self._errors.copy()
        
        return errors[-limit:]
    
    def clear_errors(self) -> None:
        """清空错误记录"""
        self._errors.clear()
    
    def get_error_stats(self) -> Dict[str, int]:
        """获取错误统计
        
        Returns:
            错误统计字典
        """
        stats: Dict[str, int] = {}
        for error in self._errors:
            key = error.code.name
            stats[key] = stats.get(key, 0) + 1
        return stats
    
    def generate_report(self, output_path: Optional[str] = None) -> str:
        """生成错误报告
        
        Args:
            output_path: 报告输出路径
            
        Returns:
            报告内容
        """
        lines = [
            "=" * 60,
            "错误报告",
            "=" * 60,
            f"生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"错误总数: {len(self._errors)}",
            "",
        ]
        
        # 错误统计
        stats = self.get_error_stats()
        if stats:
            lines.append("错误统计:")
            for code_name, count in sorted(stats.items()):
                lines.append(f"  {code_name}: {count}")
            lines.append("")
        
        # 最近的错误
        recent_errors = self.get_errors(limit=20)
        if recent_errors:
            lines.append("最近错误记录:")
            for error in recent_errors:
                lines.append(f"  [{error.code.name}] {error.message}")
                lines.append(f"    时间: {error.timestamp.strftime('%Y-%m-%d %H:%M:%S')}")
                if error.details:
                    lines.append(f"    详情: {error.details}")
                lines.append("")
        
        report = "\n".join(lines)
        
        # 输出到文件
        if output_path:
            # 评审：dirname("report.txt") == ""，os.makedirs("") 会抛 FileNotFoundError，
            # 生成错误报告时反而崩在错误报告逻辑里。
            _dir = os.path.dirname(output_path)
            if _dir:
                os.makedirs(_dir, exist_ok=True)
            # 错误报告是给运维看的输出文件，编码跟随 logging.output_encoding（默认 GBK）
            from common.settings import get_output_encoding
            with open(output_path, "w", encoding=get_output_encoding(),
                      newline="\n") as f:
                f.write(report)
        
        return report


# 全局错误处理器实例
_error_handler = ErrorHandler()


def record_error(
    code: ErrorCode,
    message: str,
    details: Optional[Dict[str, Any]] = None,
    exc: Optional[Exception] = None,
) -> ErrorInfo:
    """记录错误
    
    Args:
        code: 错误码
        message: 错误消息
        details: 错误详情
        exc: 异常对象
        
    Returns:
        错误信息
    """
    return _error_handler.record_error(code, message, details, exc)


def get_errors(
    code: Optional[ErrorCode] = None,
    limit: int = 100,
) -> List[ErrorInfo]:
    """获取错误记录"""
    return _error_handler.get_errors(code, limit)


def get_error_stats() -> Dict[str, int]:
    """获取错误统计"""
    return _error_handler.get_error_stats()


def generate_error_report(output_path: Optional[str] = None) -> str:
    """生成错误报告"""
    return _error_handler.generate_report(output_path)


def _record_retry_attempt(func: Callable, max_retries: int, attempt: int,
                          exc: Optional[BaseException]) -> None:
    """记录一次「仍在重试」的错误（tenacity before_sleep 与回退循环共用）。"""
    record_error(
        ErrorCode.SYSTEM_ERROR,
        f"操作失败，正在重试 ({attempt}/{max_retries})",
        details={"function": func.__name__, "error": str(exc)},
    )


def _retry_tenacity(func: Callable, max_retries: int, delay: float,
                    backoff: float,
                    exceptions: Tuple[Type[Exception], ...]) -> Any:
    """用 tenacity 执行重试（策略与旧手写循环等价）。"""
    def _before_sleep(retry_state: Any) -> None:
        """tenacity 回调：每次即将重试前记录错误。"""
        outcome = retry_state.outcome
        _record_retry_attempt(
            func, max_retries, retry_state.attempt_number,
            outcome.exception() if outcome else None,
        )

    retrying = _TenacityRetrying(
        stop=_stop_after_attempt(max_retries + 1),
        wait=_wait_exponential(multiplier=delay, exp_base=backoff),
        retry=_retry_if_exception_type(exceptions),
        before_sleep=_before_sleep,
        reraise=True,
    )
    try:
        return retrying(func)
    except exceptions as exc:
        # reraise=True：此处捕获的是最后一次异常；补记「已达上限」并原样抛出
        record_error(
            ErrorCode.SYSTEM_ERROR,
            "操作失败，已达到最大重试次数",
            details={"function": func.__name__, "error": str(exc)},
            exc=exc,
        )
        raise


def _retry_manual(func: Callable, max_retries: int, delay: float,
                  backoff: float,
                  exceptions: Tuple[Type[Exception], ...]) -> Any:
    """tenacity 不可用时的等价手写重试循环。"""
    last_exception: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        try:
            return func()
        except exceptions as e:
            last_exception = e
            if attempt < max_retries:
                _record_retry_attempt(func, max_retries, attempt + 1, e)
                time.sleep(delay * (backoff ** attempt))

    record_error(
        ErrorCode.SYSTEM_ERROR,
        "操作失败，已达到最大重试次数",
        details={"function": func.__name__, "error": str(last_exception)},
        exc=last_exception,
    )
    assert last_exception is not None
    raise last_exception


def retry(
    func: Callable,
    max_retries: int = 3,
    delay: float = 1.0,
    backoff: float = 2.0,
    exceptions: Tuple[Type[Exception], ...] = (Exception,),
) -> Any:
    """重试执行函数（带指数退避）。

    已接入 tenacity：用 ``stop_after_attempt`` / ``wait_exponential`` /
    ``retry_if_exception_type`` 表达重试策略，语义与旧手写循环一致
    （共尝试 ``max_retries + 1`` 次，第 n 次失败后等待 ``delay * backoff**(n-1)`` 秒）。
    每次失败仍通过 ``record_error`` 记录；最终失败抛出最后一次异常本身。
    tenacity 缺失时回退到 ``_retry_manual`` 的等价手写循环。

    Args:
        func: 要重试的函数（无参可调用对象）
        max_retries: 失败后的最大重试次数（总尝试次数 = max_retries + 1）
        delay: 初始延迟时间（秒）
        backoff: 退避系数
        exceptions: 需要重试的异常类型

    Returns:
        函数返回值

    Raises:
        exceptions: 达到最大尝试次数后仍失败时抛出最后一次异常
    """
    if _TenacityRetrying is not None:
        return _retry_tenacity(func, max_retries, delay, backoff, exceptions)
    return _retry_manual(func, max_retries, delay, backoff, exceptions)


def safe_execute(
    func: Callable,
    default_value: Any = None,
    error_code: ErrorCode = ErrorCode.SYSTEM_ERROR,
) -> Tuple[bool, Any]:
    """安全执行函数
    
    Args:
        func: 要执行的函数
        default_value: 失败时的默认值
        error_code: 错误码
        
    Returns:
        (是否成功, 返回值)
    """
    try:
        result = func()
        return True, result
    except Exception as e:
        record_error(
            error_code,
            f"执行失败: {str(e)}",
            details={"function": func.__name__},
            exc=e,
        )
        return False, default_value
