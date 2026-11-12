#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
performance.py - 性能优化工具

提供缓存、连接池、性能监控等功能。
"""

import os
import time
import functools
from typing import IO, Any, Callable, Dict, Iterator, Optional, Tuple, Union, cast
from collections import OrderedDict
from threading import Lock

from common.utils import safe_print


class LRUCache:
    """线程安全的 LRU 缓存"""
    
    def __init__(self, maxsize: int = 128) -> None:
        """初始化 LRU 缓存
        
        Args:
            maxsize: 最大缓存容量
        """
        self._cache: OrderedDict = OrderedDict()
        self._maxsize = maxsize
        self._lock = Lock()
        self._hits = 0
        self._misses = 0
    
    def get(self, key: str) -> Optional[Any]:
        """获取缓存值
        
        Args:
            key: 缓存键
            
        Returns:
            缓存值，不存在返回 None
        """
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                self._hits += 1
                return self._cache[key]
            self._misses += 1
            return None
    
    def set(self, key: str, value: Any) -> None:
        """设置缓存值
        
        Args:
            key: 缓存键
            value: 缓存值
        """
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
            self._cache[key] = value
            if len(self._cache) > self._maxsize:
                self._cache.popitem(last=False)
    
    def delete(self, key: str) -> bool:
        """删除缓存
        
        Args:
            key: 缓存键
            
        Returns:
            是否删除成功
        """
        with self._lock:
            if key in self._cache:
                del self._cache[key]
                return True
            return False
    
    def clear(self) -> None:
        """清空缓存"""
        with self._lock:
            self._cache.clear()
            self._hits = 0
            self._misses = 0
    
    @property
    def size(self) -> int:
        """当前缓存大小"""
        return len(self._cache)
    
    @property
    def stats(self) -> Dict[str, Union[int, float]]:
        """缓存统计"""
        return {
            "size": self.size,
            "maxsize": self._maxsize,
            "hits": self._hits,
            "misses": self._misses,
            "hit_rate": self._hits / (self._hits + self._misses) if (self._hits + self._misses) > 0 else 0.0,
        }


# 全局缓存实例
_global_cache = LRUCache(maxsize=256)


def cache_result(maxsize: int = 128, ttl: Optional[int] = None) -> Callable:
    """缓存装饰器
    
    Args:
        maxsize: 最大缓存容量
        ttl: 缓存过期时间（秒），None 表示不过期
    """
    def decorator(func: Callable) -> Callable:
        """decorator"""
        cache = LRUCache(maxsize=maxsize)
        timestamps: Dict[str, float] = {}
        
        @functools.wraps(func)
        def wrapper(*args, **kwargs) -> Any:
            """wrapper"""
            # 构建缓存键
            key = str(args) + str(kwargs)
            
            # 检查缓存
            result = cache.get(key)
            if result is not None:
                # 检查是否过期
                if ttl is not None and key in timestamps:
                    if time.time() - timestamps[key] > ttl:
                        cache.delete(key)
                        del timestamps[key]
                    else:
                        return result
                else:
                    return result
            
            # 执行函数
            result = func(*args, **kwargs)
            
            # 缓存结果
            cache.set(key, result)
            if ttl is not None:
                timestamps[key] = time.time()
            
            return result
        
        _wrapped = cast(Any, wrapper)
        _wrapped.cache = cache
        _wrapped.cache_clear = cache.clear
        _wrapped.cache_stats = cache.stats
        return wrapper
    
    return decorator


def timer(func: Callable) -> Callable:
    """计时装饰器"""
    @functools.wraps(func)
    def wrapper(*args, **kwargs) -> Any:
        """wrapper"""
        start = time.time()
        result = func(*args, **kwargs)
        end = time.time()
        print(f"[PERF] {func.__name__} 执行时间: {end - start:.4f}s")
        return result
    return wrapper


def profile(func: Callable) -> Callable:
    """性能分析装饰器"""
    @functools.wraps(func)
    def wrapper(*args, **kwargs) -> Any:
        """wrapper"""
        import cProfile
        import pstats
        import io
        
        pr = cProfile.Profile()
        pr.enable()
        result = func(*args, **kwargs)
        pr.disable()
        
        # 输出性能报告
        s = io.StringIO()
        ps = pstats.Stats(pr, stream=s).sort_stats('cumulative')
        ps.print_stats(10)
        print(f"[PROFILE] {func.__name__} 性能报告:\n{s.getvalue()}")
        
        return result
    return wrapper


class ConnectionPool:
    """简单的连接池"""
    
    def __init__(self, max_size: int = 10) -> None:
        """初始化连接池
        
        Args:
            max_size: 最大连接数
        """
        self._max_size = max_size
        self._pool: list = []
        self._lock = Lock()
    
    def acquire(self) -> Any:
        """获取连接"""
        with self._lock:
            if self._pool:
                return self._pool.pop()
            return None
    
    def release(self, conn: Any) -> None:
        """释放连接"""
        with self._lock:
            if len(self._pool) < self._max_size:
                self._pool.append(conn)
    
    @property
    def size(self) -> int:
        """当前池大小"""
        return len(self._pool)


def get_global_cache() -> LRUCache:
    """获取全局缓存"""
    return _global_cache


class BatchProcessor:
    """批量处理器，优化并行执行"""
    
    def __init__(self, batch_size: int = 100, max_workers: int = 4) -> None:
        """初始化批量处理器
        
        Args:
            batch_size: 批次大小
            max_workers: 最大工作线程数
        """
        self._batch_size = batch_size
        self._max_workers = max_workers
    
    def process(self, items: list, processor: Callable) -> list:
        """批量处理项目
        
        Args:
            items: 要处理的项目列表
            processor: 处理函数
            
        Returns:
            处理结果列表
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed
        
        results = []
        batches = [items[i:i + self._batch_size] 
                   for i in range(0, len(items), self._batch_size)]
        
        with ThreadPoolExecutor(max_workers=self._max_workers) as executor:
            futures = {executor.submit(processor, batch): batch for batch in batches}
            for future in as_completed(futures):
                try:
                    result = future.result()
                    results.extend(result if isinstance(result, list) else [result])
                except Exception as exc:
                    # 评审 P1-2：批次失败必须可见，不能静默丢数据
                    safe_print("[!] 批次任务执行异常（结果被丢弃）: {}".format(exc))
        
        return results


class StreamingFileReader:
    """流式文件读取器，优化大文件处理"""
    
    def __init__(self, file_path: str, chunk_size: int = 8192) -> None:
        """初始化流式读取器
        
        Args:
            file_path: 文件路径
            chunk_size: 块大小
        """
        self._file_path = file_path
        self._chunk_size = chunk_size
        self._file: Optional[IO[str]] = None
    
    def __enter__(self) -> "StreamingFileReader":
        """enter"""
        self._file = open(self._file_path, 'r', encoding='utf-8')
        return self
    
    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """exit"""
        if self._file:
            self._file.close()
    
    def read_lines(self) -> list:
        """逐行读取文件"""
        assert self._file is not None
        return [line.rstrip('\n') for line in self._file]

    def read_chunks(self) -> Iterator[str]:
        """分块读取文件"""
        assert self._file is not None
        while True:
            chunk = self._file.read(self._chunk_size)
            if not chunk:
                break
            yield chunk
