#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
alerting.py - 告警框架模块

提供告警发送的抽象基类和基础功能，供具体实现使用。
"""

from abc import ABC, abstractmethod
from enum import Enum
from typing import Any, Dict, List, Optional
from datetime import datetime
from dataclasses import dataclass, field

from common.utils import safe_print


class AlertChannel(Enum):
    """告警渠道"""
    CONSOLE = "console"
    FILE = "file"
    SMS = "sms"
    EMAIL = "email"
    WEBHOOK = "webhook"


@dataclass
class AlertMessage:
    """告警消息"""
    title: str
    content: str
    level: str = "warning"
    channel: AlertChannel = AlertChannel.CONSOLE
    timestamp: datetime = field(default_factory=datetime.now)
    metadata: Dict[str, Any] = field(default_factory=dict)


class BaseAlertSender(ABC):
    """告警发送器抽象基类"""
    
    def __init__(self, name: str, channel: AlertChannel) -> None:
        """init"""
        self._name = name
        self._channel = channel
        self._enabled = True
    
    @property
    def name(self) -> str:
        """name"""
        return self._name
    
    @property
    def channel(self) -> AlertChannel:
        """channel"""
        return self._channel
    
    @property
    def enabled(self) -> bool:
        """enabled"""
        return self._enabled
    
    @enabled.setter
    def enabled(self, value: bool) -> None:
        """enabled"""
        self._enabled = value
    
    @abstractmethod
    def send(self, message: AlertMessage) -> bool:
        """发送告警（子类实现）"""
        pass


class ConsoleAlertSender(BaseAlertSender):
    """控制台告警发送器"""
    
    def __init__(self) -> None:
        """init"""
        super().__init__("console", AlertChannel.CONSOLE)
    
    def send(self, message: AlertMessage) -> bool:
        """发送告警到控制台"""
        print(f"[{message.level.upper()}] {message.title}: {message.content}")
        return True


class FileAlertSender(BaseAlertSender):
    """文件告警发送器"""
    
    def __init__(self, log_file: str) -> None:
        """init"""
        super().__init__("file", AlertChannel.FILE)
        self._log_file = log_file
    
    def send(self, message: AlertMessage) -> bool:
        """发送告警到文件"""
        try:
            with open(self._log_file, "a", encoding="utf-8", newline="\n") as f:
                f.write(f"{message.timestamp.isoformat()} [{message.level.upper()}] {message.title}: {message.content}\n")
            return True
        except Exception:
            return False


class AlertManager:
    """告警管理器"""
    
    def __init__(self) -> None:
        """init"""
        self._senders: List[BaseAlertSender] = []
        self._history: List[AlertMessage] = []
    
    def add_sender(self, sender: BaseAlertSender) -> None:
        """添加告警发送器"""
        self._senders.append(sender)
    
    def remove_sender(self, name: str) -> bool:
        """移除告警发送器"""
        for i, sender in enumerate(self._senders):
            if sender.name == name:
                self._senders.pop(i)
                return True
        return False
    
    def send_alert(self, title: str, content: str, level: str = "warning", **kwargs) -> bool:
        """发送告警
        
        Args:
            title: 告警标题
            content: 告警内容
            level: 告警级别
            **kwargs: 其他参数
            
        Returns:
            是否发送成功
        """
        message = AlertMessage(title=title, content=content, level=level, **kwargs)
        
        success = True
        for sender in self._senders:
            if sender.enabled:
                try:
                    if not sender.send(message):
                        success = False
                        safe_print("[!] 告警发送器 {} 返回失败".format(sender.name))
                except Exception as exc:
                    # 评审 P1-2：告警通道异常必须可见，不能静默吞掉
                    success = False
                    safe_print("[!] 告警发送器 {} 异常: {}".format(sender.name, exc))
        
        self._history.append(message)
        return success
    
    def get_history(self, limit: int = 100) -> List[AlertMessage]:
        """获取告警历史"""
        return self._history[-limit:]
    
    def clear_history(self) -> None:
        """清空告警历史"""
        self._history.clear()


# 全局告警管理器实例
_alert_manager: Optional[AlertManager] = None


def get_alert_manager() -> AlertManager:
    """获取告警管理器实例"""
    global _alert_manager
    if _alert_manager is None:
        _alert_manager = AlertManager()
        _alert_manager.add_sender(ConsoleAlertSender())
    return _alert_manager


def send_alert(title: str, content: str, level: str = "warning") -> bool:
    """发送告警的便捷函数"""
    return get_alert_manager().send_alert(title, content, level)
