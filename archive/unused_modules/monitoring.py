#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
monitoring.py - 监控框架模块

提供监控系统的抽象基类和基础功能，供具体实现使用。
"""

from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

from common.utils import safe_print

# 条件比较符映射（评审 P2-7：替代 _evaluate_condition 的 elif 链）
_CONDITION_OPERATORS: Dict[str, Callable[[float, float], bool]] = {
    ">": lambda v, t: v > t,
    "<": lambda v, t: v < t,
    ">=": lambda v, t: v >= t,
    "<=": lambda v, t: v <= t,
    "==": lambda v, t: v == t,
    "!=": lambda v, t: v != t,
}

# 评审 P1-2：psutil 缺失时指标不可用，禁止静默记 0 假装正常
_PSUTIL_WARNED = False


def _warn_no_psutil() -> None:
    """进程内打印一次 psutil 缺失警告。"""
    global _PSUTIL_WARNED
    if not _PSUTIL_WARNED:
        _PSUTIL_WARNED = True
        safe_print(
            "[!] psutil 未安装（pip install psutil），系统指标不可用，输出为占位数据而非真实值"
        )


# ============================================================
# 枚举和数据类
# ============================================================


class AlertLevel(Enum):
    """告警级别"""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class MetricType(Enum):
    """指标类型"""

    CPU = "cpu"
    MEMORY = "memory"
    DISK = "disk"
    PROCESS = "process"
    NETWORK = "network"
    SERVICE = "service"
    CUSTOM = "custom"


@dataclass
class Metric:
    """监控指标"""

    name: str
    value: float
    metric_type: MetricType
    timestamp: datetime = field(default_factory=datetime.now)
    labels: Dict[str, str] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Alert:
    """告警信息"""

    name: str
    level: AlertLevel
    message: str
    source: str = ""
    metric: Optional[Metric] = None
    timestamp: datetime = field(default_factory=datetime.now)
    acknowledged: bool = False
    resolved: bool = False


@dataclass
class AlertRule:
    """告警规则"""

    name: str
    metric_name: str
    condition: str  # >, <, >=, <=, ==, !=
    threshold: float
    level: AlertLevel = AlertLevel.WARNING
    message_template: str = ""
    enabled: bool = True


@dataclass
class MonitorResult:
    """监控结果"""

    host: str
    service: str
    status: bool
    message: str
    metrics: Dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=datetime.now)


# ============================================================
# 抽象基类
# ============================================================


class BaseCollector(ABC):
    """指标收集器抽象基类"""

    def __init__(self, name: str) -> None:
        """init"""
        self._name = name
        self._metrics: Dict[str, Metric] = {}
        self._history: Dict[str, deque] = {}
        self._max_history = 1000

    @property
    def name(self) -> str:
        """name"""
        return self._name

    def collect(self, metric: Metric) -> None:
        """收集指标"""
        self._metrics[metric.name] = metric
        if metric.name not in self._history:
            self._history[metric.name] = deque(maxlen=self._max_history)
        self._history[metric.name].append(metric)

    def get_metric(self, name: str) -> Optional[Metric]:
        """获取指标"""
        return self._metrics.get(name)

    def get_all_metrics(self) -> Dict[str, Metric]:
        """获取所有指标"""
        return self._metrics.copy()

    def get_history(self, name: str, limit: int = 100) -> List[Metric]:
        """获取指标历史"""
        if name not in self._history:
            return []
        return list(self._history[name])[-limit:]

    @abstractmethod
    def collect_metrics(self) -> None:
        """收集指标（子类实现）"""
        pass


class BaseMonitor(ABC):
    """监控器抽象基类"""

    def __init__(self, name: str, service_type: str) -> None:
        """init"""
        self._name = name
        self._service_type = service_type
        self._results: List[MonitorResult] = []

    @property
    def name(self) -> str:
        """name"""
        return self._name

    @property
    def service_type(self) -> str:
        """service type"""
        return self._service_type

    @abstractmethod
    def check(self, target: str) -> MonitorResult:
        """检查目标（子类实现）"""
        pass

    def check_multiple(self, targets: List[str]) -> List[MonitorResult]:
        """检查多个目标"""
        results = []
        for target in targets:
            try:
                result = self.check(target)
                results.append(result)
            except Exception as e:
                results.append(
                    MonitorResult(
                        host=target,
                        service=self._service_type,
                        status=False,
                        message=str(e),
                    )
                )
        return results


class BaseAlertHandler(ABC):
    """告警处理器抽象基类"""

    def __init__(self, name: str) -> None:
        """init"""
        self._name = name

    @property
    def name(self) -> str:
        """name"""
        return self._name

    @abstractmethod
    def send_alert(self, alert: Alert) -> bool:
        """发送告警（子类实现）"""
        pass


# ============================================================
# 核心组件
# ============================================================


class MetricCollector(BaseCollector):
    """指标收集器"""

    def __init__(self, name: str = "default") -> None:
        """init"""
        super().__init__(name)

    def collect_metrics(self) -> None:
        """收集系统指标。

        psutil 缺失时输出显式警告并记录 available=false 的占位指标
        （保留 key 以便下游解析，但标记不可用，避免被当作真实 0% 数据）。
        """
        try:
            import psutil
        except ImportError:
            _warn_no_psutil()
            for name in ("cpu_usage", "memory_usage", "disk_usage"):
                self.collect(
                    Metric(
                        name=name,
                        value=0.0,
                        metric_type=MetricType.CUSTOM,
                        labels={"available": "false"},
                    )
                )
            return

        # 评审 L3：interval=None 非阻塞（取距上次调用的增量），
        # 原来 interval=1 会让每次采集串行阻塞 1 秒。
        cpu_percent = psutil.cpu_percent(interval=None)
        self.collect(
            Metric(
                name="cpu_usage",
                value=cpu_percent,
                metric_type=MetricType.CPU,
            )
        )

        memory = psutil.virtual_memory()
        self.collect(
            Metric(
                name="memory_usage",
                value=memory.percent,
                metric_type=MetricType.MEMORY,
            )
        )

        disk = psutil.disk_usage("/")
        self.collect(
            Metric(
                name="disk_usage",
                value=disk.percent,
                metric_type=MetricType.DISK,
            )
        )


class AlertManager:
    """告警管理器"""

    def __init__(self) -> None:
        """init"""
        self._rules: List[AlertRule] = []
        # 评审 L1：原来是无上限 list，长驻巡检进程每次触发都 append，内存只增不减。
        # 与 _alert_history 保持一致用 deque 限长（最近 10000 条足够排查）。
        self._alerts: deque = deque(maxlen=10000)
        self._alert_history: deque = deque(maxlen=10000)
        self._handlers: List[BaseAlertHandler] = []

    def add_rule(self, rule: AlertRule) -> None:
        """添加告警规则"""
        self._rules.append(rule)

    def remove_rule(self, name: str) -> bool:
        """移除告警规则"""
        for i, rule in enumerate(self._rules):
            if rule.name == name:
                self._rules.pop(i)
                return True
        return False

    def add_handler(self, handler: BaseAlertHandler) -> None:
        """添加告警处理器"""
        self._handlers.append(handler)

    def check_alerts(self, metrics: Dict[str, Metric]) -> List[Alert]:
        """检查告警"""
        triggered_alerts = []

        for rule in self._rules:
            if not rule.enabled:
                continue

            metric = metrics.get(rule.metric_name)
            if metric is None:
                continue

            triggered = self._evaluate_condition(metric.value, rule.condition, rule.threshold)

            if triggered:
                message = (
                    rule.message_template or f"{rule.metric_name} {rule.condition} {rule.threshold}"
                )
                alert = Alert(
                    name=rule.name,
                    level=rule.level,
                    message=message,
                    metric=metric,
                )
                triggered_alerts.append(alert)
                self._alerts.append(alert)
                self._alert_history.append(alert)

                # 通过处理器发送告警
                for handler in self._handlers:
                    try:
                        handler.send_alert(alert)
                    except Exception as exc:
                        # 评审 P1-2：处理器异常必须可见，不能静默吞掉
                        safe_print(
                            "[!] 告警处理器 {} 异常: {}".format(getattr(handler, "name", "?"), exc)
                        )

        return triggered_alerts

    def _evaluate_condition(self, value: float, condition: str, threshold: float) -> bool:
        """评估条件（评审 P2-7：比较符映射表替代 elif 链）。"""
        operator = _CONDITION_OPERATORS.get(condition)
        if operator is None:
            return False
        return operator(value, threshold)

    def get_alerts(self, level: Optional[AlertLevel] = None, limit: int = 100) -> List[Alert]:
        """获取告警列表"""
        alerts = [a for a in self._alerts if a.level == level] if level else self._alerts.copy()
        return alerts[-limit:]

    def get_alert_history(self, limit: int = 100) -> List[Alert]:
        """获取告警历史"""
        return list(self._alert_history)[-limit:]

    def acknowledge_alert(self, index: int) -> bool:
        """确认告警"""
        if 0 <= index < len(self._alerts):
            self._alerts[index].acknowledged = True
            return True
        return False


# ============================================================
# 监控系统
# ============================================================


class MonitoringSystem:
    """监控系统"""

    def __init__(self) -> None:
        """init"""
        self._collectors: Dict[str, BaseCollector] = {}
        self._monitors: Dict[str, BaseMonitor] = {}
        self._alert_manager = AlertManager()

    @property
    def alert_manager(self) -> AlertManager:
        """alert manager"""
        return self._alert_manager

    def register_collector(self, collector: BaseCollector) -> None:
        """注册指标收集器"""
        self._collectors[collector.name] = collector

    def register_monitor(self, monitor: BaseMonitor) -> None:
        """注册监控器"""
        self._monitors[monitor.name] = monitor

    def get_collector(self, name: str) -> Optional[BaseCollector]:
        """获取收集器"""
        return self._collectors.get(name)

    def get_monitor(self, name: str) -> Optional[BaseMonitor]:
        """获取监控器"""
        return self._monitors.get(name)

    def collect_all_metrics(self) -> Dict[str, Metric]:
        """收集所有指标"""
        all_metrics: Dict[str, Metric] = {}
        for collector in self._collectors.values():
            collector.collect_metrics()
            all_metrics.update(collector.get_all_metrics())
        return all_metrics

    def check_all_targets(self, targets: List[str]) -> List[MonitorResult]:
        """检查所有目标"""
        all_results: List[MonitorResult] = []
        for monitor in self._monitors.values():
            results = monitor.check_multiple(targets)
            all_results.extend(results)
        return all_results

    def get_status(self) -> Dict[str, Any]:
        """获取系统状态"""
        return {
            "collectors": list(self._collectors.keys()),
            "monitors": list(self._monitors.keys()),
            "alert_rules": len(self._alert_manager._rules),
            "active_alerts": len([a for a in self._alert_manager._alerts if not a.resolved]),
        }


# ============================================================
# 全局实例
# ============================================================

_monitoring_system: Optional[MonitoringSystem] = None


def get_monitoring_system() -> MonitoringSystem:
    """获取监控系统实例"""
    global _monitoring_system
    if _monitoring_system is None:
        _monitoring_system = MonitoringSystem()
    return _monitoring_system
