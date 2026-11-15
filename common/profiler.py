#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
profiler.py - 性能分析工具

提供系统性能分析、进程分析、网络分析、性能报告生成等功能。
"""

import os
import time
import socket
from collections import deque
from typing import Any, Dict, List, Optional, Tuple
from datetime import datetime
from dataclasses import dataclass, field

from common.utils import safe_print

# 评审 P1-2：psutil 为可选依赖（项目仅依赖 PyYAML）。模块级安全导入，
# 缺失时置 None 并显式告警，避免函数内 `import psutil` 失败后
# except 元组引用未绑定名称抛 NameError、以及指标被静默记 0。
try:
    import psutil  # type: ignore  # noqa: F401
except ImportError:
    psutil = None  # type: ignore
_PSUTIL_WARNED = False


def _warn_no_psutil() -> None:
    """打印一次 psutil 缺失警告（进程内只提示一次）。"""
    global _PSUTIL_WARNED
    if not _PSUTIL_WARNED:
        _PSUTIL_WARNED = True
        safe_print("[!] psutil 未安装（pip install psutil），性能/系统指标不可用，"
                   "输出为占位数据而非真实值")


@dataclass
class SystemMetrics:
    """系统指标"""
    cpu_percent: float = 0.0
    memory_percent: float = 0.0
    memory_used: int = 0
    memory_total: int = 0
    disk_percent: float = 0.0
    disk_used: int = 0
    disk_total: int = 0
    available: bool = True
    timestamp: datetime = field(default_factory=datetime.now)


@dataclass
class ProcessMetrics:
    """进程指标"""
    pid: int
    name: str
    cpu_percent: float = 0.0
    memory_percent: float = 0.0
    memory_used: int = 0
    num_threads: int = 0
    num_fds: int = 0


@dataclass
class NetworkMetrics:
    """网络指标"""
    connections: int = 0
    bytes_sent: int = 0
    bytes_recv: int = 0
    packets_sent: int = 0
    packets_recv: int = 0
    available: bool = True


class SystemProfiler:
    """系统性能分析器"""
    
    def __init__(self) -> None:
        """init"""
        # 评审 L1：限长，避免长驻进程内存只增不减
        self._history: deque = deque(maxlen=1000)
    
    def collect_metrics(self) -> SystemMetrics:
        """收集系统指标

        Returns:
            系统指标（psutil 缺失时 available=False，非假装正常）
        """
        if psutil is None:
            _warn_no_psutil()
            metrics = SystemMetrics(available=False)
        else:
            # 评审 L3：interval=None 取「距上次调用」的增量，非阻塞；
            # 原来 interval=1 每次采集都会把调用线程卡住整整 1 秒。
            cpu_percent = psutil.cpu_percent(interval=None)
            memory = psutil.virtual_memory()
            disk = psutil.disk_usage("/")

            metrics = SystemMetrics(
                cpu_percent=cpu_percent,
                memory_percent=memory.percent,
                memory_used=memory.used,
                memory_total=memory.total,
                disk_percent=disk.percent,
                disk_used=disk.used,
                disk_total=disk.total,
            )

        self._history.append(metrics)
        return metrics
    
    def get_history(self, limit: int = 100) -> List[SystemMetrics]:
        """获取历史指标
        
        Args:
            limit: 返回数量限制
            
        Returns:
            历史指标列表
        """
        return self._history[-limit:]
    
    def get_average_metrics(self, last_n: int = 10) -> SystemMetrics:
        """获取平均指标
        
        Args:
            last_n: 最近 N 个数据点
            
        Returns:
            平均指标
        """
        history = self._history[-last_n:]
        if not history:
            return SystemMetrics()
        
        return SystemMetrics(
            cpu_percent=sum(m.cpu_percent for m in history) / len(history),
            memory_percent=sum(m.memory_percent for m in history) / len(history),
            memory_used=sum(m.memory_used for m in history) // len(history),
            memory_total=history[0].memory_total,
            disk_percent=sum(m.disk_percent for m in history) / len(history),
            disk_used=sum(m.disk_used for m in history) // len(history),
            disk_total=history[0].disk_total,
        )


class ProcessProfiler:
    """进程性能分析器"""
    
    def __init__(self) -> None:
        """init"""
        self._processes: Dict[int, ProcessMetrics] = {}
    
    def get_process_metrics(self, pid: int) -> Optional[ProcessMetrics]:
        """获取进程指标

        Args:
            pid: 进程 ID

        Returns:
            进程指标；psutil 缺失或进程不可达时返回 None
        """
        if psutil is None:
            _warn_no_psutil()
            return None
        try:
            process = psutil.Process(pid)
            with process.oneshot():
                metrics = ProcessMetrics(
                    pid=pid,
                    name=process.name(),
                    cpu_percent=process.cpu_percent(),
                    memory_percent=process.memory_percent(),
                    memory_used=process.memory_info().rss,
                    num_threads=process.num_threads(),
                    num_fds=process.num_fds() if hasattr(process, 'num_fds') else 0,
                )

            self._processes[pid] = metrics
            return metrics
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return None

    def get_all_processes(self) -> List[ProcessMetrics]:
        """获取所有进程指标

        Returns:
            进程指标列表；psutil 缺失时返回空列表
        """
        if psutil is None:
            _warn_no_psutil()
            return []
        processes = []
        for proc in psutil.process_iter(['pid', 'name']):
            try:
                metrics = self.get_process_metrics(proc.info['pid'])
                if metrics:
                    processes.append(metrics)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return processes
    
    def get_top_processes(self, n: int = 10, sort_by: str = "cpu") -> List[ProcessMetrics]:
        """获取 top N 进程
        
        Args:
            n: 返回数量
            sort_by: 排序字段（cpu 或 memory）
            
        Returns:
            进程指标列表
        """
        processes = self.get_all_processes()
        
        if sort_by == "cpu":
            processes.sort(key=lambda p: p.cpu_percent, reverse=True)
        elif sort_by == "memory":
            processes.sort(key=lambda p: p.memory_percent, reverse=True)
        
        return processes[:n]


class NetworkProfiler:
    """网络性能分析器"""
    
    def __init__(self) -> None:
        """init"""
        # 评审 L1：限长，避免长驻进程内存只增不减
        self._history: deque = deque(maxlen=1000)
    
    def collect_metrics(self) -> NetworkMetrics:
        """收集网络指标

        Returns:
            网络指标（psutil 缺失时 available=False，非假装正常）
        """
        if psutil is None:
            _warn_no_psutil()
            metrics = NetworkMetrics(available=False)
        else:
            counters = psutil.net_io_counters()
            connections = len(psutil.net_connections())

            metrics = NetworkMetrics(
                connections=connections,
                bytes_sent=counters.bytes_sent,
                bytes_recv=counters.bytes_recv,
                packets_sent=counters.packets_sent,
                packets_recv=counters.packets_recv,
            )

        self._history.append(metrics)
        return metrics
    
    def get_history(self, limit: int = 100) -> List[NetworkMetrics]:
        """获取历史指标
        
        Args:
            limit: 返回数量限制
            
        Returns:
            历史指标列表
        """
        return self._history[-limit:]


class PerformanceProfiler:
    """性能分析器"""
    
    def __init__(self) -> None:
        """init"""
        self._system = SystemProfiler()
        self._process = ProcessProfiler()
        self._network = NetworkProfiler()
    
    @property
    def system(self) -> SystemProfiler:
        """系统分析器"""
        return self._system
    
    @property
    def process(self) -> ProcessProfiler:
        """进程分析器"""
        return self._process
    
    @property
    def network(self) -> NetworkProfiler:
        """网络分析器"""
        return self._network
    
    def collect_all_metrics(self) -> Dict[str, Any]:
        """收集所有指标
        
        Returns:
            所有指标字典
        """
        return {
            "system": self._system.collect_metrics(),
            "network": self._network.collect_metrics(),
            "timestamp": datetime.now().isoformat(),
        }
    
    def generate_report(self) -> str:
        """生成性能报告

        Returns:
            报告内容（psutil 缺失时明确标注不可用，不再输出假"正常"）
        """
        metrics = self.collect_all_metrics()
        system = metrics["system"]
        network = metrics["network"]

        lines = [
            "=" * 60,
            "性能分析报告",
            "=" * 60,
            f"生成时间: {metrics['timestamp']}",
            "",
            "系统指标:",
        ]
        if not system.available:
            lines.append("  ⚠️ psutil 未安装，系统指标不可用")
        else:
            lines.extend([
                f"  CPU 使用率: {system.cpu_percent:.1f}%",
                f"  内存使用率: {system.memory_percent:.1f}%",
                f"  内存使用: {system.memory_used / 1024 / 1024:.1f} MB / {system.memory_total / 1024 / 1024:.1f} MB",
                f"  磁盘使用率: {system.disk_percent:.1f}%",
                f"  磁盘使用: {system.disk_used / 1024 / 1024 / 1024:.1f} GB / {system.disk_total / 1024 / 1024 / 1024:.1f} GB",
            ])

        lines.append("网络指标:")
        if not network.available:
            lines.append("  ⚠️ psutil 未安装，网络指标不可用")
        else:
            lines.extend([
                f"  活跃连接数: {network.connections}",
                f"  发送字节: {network.bytes_sent / 1024 / 1024:.1f} MB",
                f"  接收字节: {network.bytes_recv / 1024 / 1024:.1f} MB",
            ])

        lines.append("")
        if system.available and network.available:
            _append_report_advice(lines, system, network)

        lines.append("=" * 60)
        return "\n".join(lines)


def _append_report_advice(lines: List[str], system: SystemMetrics,
                          network: NetworkMetrics) -> None:
    """追加性能建议段（generate_report 辅助）。"""
    lines.append("性能建议:")
    if system.cpu_percent > 80:
        lines.append("  ⚠️ CPU 使用率过高，建议优化或扩容")
    if system.memory_percent > 80:
        lines.append("  ⚠️ 内存使用率过高，建议优化或扩容")
    if system.disk_percent > 80:
        lines.append("  ⚠️ 磁盘使用率过高，建议清理或扩容")
    if network.connections > 1000:
        lines.append("  ⚠️ 活跃连接数过多，建议检查连接池配置")

    if (system.cpu_percent <= 80 and
            system.memory_percent <= 80 and
            system.disk_percent <= 80):
        lines.append("  ✅ 系统运行正常")


# 全局性能分析器实例
_profiler: Optional[PerformanceProfiler] = None


def get_profiler() -> PerformanceProfiler:
    """获取性能分析器
    
    Returns:
        性能分析器实例
    """
    global _profiler
    if _profiler is None:
        _profiler = PerformanceProfiler()
    return _profiler
