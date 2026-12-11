#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同目录/项目内模块动态导入助手（评审 P2-8 收敛动态导入样板）。

项目存在两种运行模式，导入方式需兼容两者（AGENTS.md 导入规范）：
- 包模式：``python -m xhm.modules.xxx``
- 脚本模式（crontab）：``cd dir && python3 xxx.py`` —— 相对导入不可用，
  需把目标目录临时加入 ``sys.path`` 后经 ``importlib`` 导入。

本模块提供：
- ``import_sibling(name)``：即时导入与调用方同目录的模块；
- ``lazy_module(name)``：惰性代理，首次访问属性/调用时才导入并缓存。

使用方式::

    # 原有样板（每个模块重复 6-8 行）
    _cache = None
    def _get_dml_safety():
        global _cache
        if _cache is None:
            _dir = os.path.dirname(os.path.abspath(__file__))
            sys.path.insert(0, _dir)
            _cache = importlib.import_module('dml_safety')
            sys.path.remove(_dir)
        return _cache

    # 收敛后
    from common.importer import lazy_module, import_sibling
    dml_safety = lazy_module('dml_safety')     # 惰性 + 缓存
    mod = import_sibling('dml_safety')          # 即时导入
"""

import contextlib
import importlib
import importlib.util
import os
import sys
import threading
from typing import Any, Callable

# 兜底路径下串行化 sys.path 修改（评审 P3-13）
_IMPORT_LOCK = threading.RLock()


def import_sibling(module_name: str) -> Any:
    """动态导入与调用方模块同目录的模块（兼容脚本模式）。

    Args:
        module_name: 同目录模块名（不含 .py 后缀）

    Returns:
        导入的模块对象

    Raises:
        ImportError: 模块不存在或导入失败
    """
    caller_file = sys._getframe(1).f_globals.get("__file__") or __file__
    base_dir = os.path.dirname(os.path.abspath(caller_file))
    return _import_with_dir(module_name, base_dir)


def import_from_root(module_name: str) -> Any:
    """从项目根（xhm/ 目录）导入 common 层模块（兼容脚本模式）。

    适用于脚本模式下懒加载 ``common.xxx`` 的场景；项目根依据本模块
    （common/importer.py）位置推导，不依赖调用方文件布局。

    Args:
        module_name: 完整模块名（如 'common.mysql_client'）

    Returns:
        导入的模块对象

    Raises:
        ImportError: 模块不存在或导入失败
    """
    project_root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    # OCR：sys.path 全局变更必须持 _IMPORT_LOCK（与 _import_with_dir 的
    # P3-13 规则一致）——并发线程会交错 insert/remove；remove 未守护时
    # ValueError 会顶替原始 ImportError。
    with _IMPORT_LOCK:
        inserted = project_root not in sys.path
        if inserted:
            sys.path.insert(0, project_root)
        try:
            return importlib.import_module(module_name)
        except ImportError:
            if inserted:
                with contextlib.suppress(ValueError):
                    sys.path.remove(project_root)
            raise


def _import_with_dir(module_name: str, base_dir: str) -> Any:
    """导入 base_dir 下的模块，尽量不改动全局 ``sys.path``。

    评审 P3-13：原实现 ``sys.path.insert(0, base_dir)`` 后 ``remove(base_dir)``，
    而 ``sys.path`` 是进程级全局状态 —— 线程池里并发导入时，A 线程的 remove
    会把 B 线程刚插入的同名路径删掉，偶发 ModuleNotFoundError。现在的顺序：

    1. 已在 ``sys.modules`` 中直接返回（绝大多数调用）；
    2. 单文件模块用 ``spec_from_file_location`` 按路径加载，完全不动 sys.path；
    3. 包/相对导入等兜底场景仍走 sys.path，但用全局锁串行化。
    """
    module_file = os.path.join(base_dir, module_name + ".py")
    # OCR 批次七：裸名 fast path 必须校验 __file__ 归属——本项目有 13+ 个
    # config.py（modules/sql/yuan/ 与 modules/sql/ 各一份等），先导入的目录
    # 会赢下进程级裸名，后续目录的 lazy_module("config") 会静默拿到别家
    # 模块。__file__ 不匹配时放弃 fast path，按本目录路径重新加载并覆盖裸名。
    expected_file = os.path.normcase(os.path.abspath(module_file))
    cached = sys.modules.get(module_name)
    if cached is not None:
        cached_file = os.path.normcase(os.path.abspath(getattr(cached, "__file__", "") or ""))
        if cached_file == expected_file:
            return cached

    if os.path.isfile(module_file):
        with _IMPORT_LOCK:
            cached = sys.modules.get(module_name)
            if cached is not None:
                cached_file = os.path.normcase(
                    os.path.abspath(getattr(cached, "__file__", "") or "")
                )
                if cached_file == expected_file:
                    return cached
            spec = importlib.util.spec_from_file_location(module_name, module_file)
            if spec is None or spec.loader is None:
                raise ImportError("无法为 {} 创建导入规格".format(module_file))
            module = importlib.util.module_from_spec(spec)
            # 先登记再执行：模块内的自引用/循环导入可见
            sys.modules[module_name] = module
            try:
                spec.loader.exec_module(module)
            # 保留宽捕获（模块加载边界）：exec_module 执行的是任意业务模块
            # 顶层代码，异常类型不可预知，无法枚举；这里只负责清理半初始化的
            # sys.modules 缓存后原样上抛。仍用 Exception 而非 BaseException，
            # 以免拦截 KeyboardInterrupt/SystemExit（与正常导入语义一致）。
            except Exception:
                sys.modules.pop(module_name, None)
                raise
            return module

    # 兜底：目录不是单文件模块（如子包），临时改 sys.path 并串行化
    with _IMPORT_LOCK:
        sys.path.insert(0, base_dir)
        try:
            return importlib.import_module(module_name)
        finally:
            with contextlib.suppress(ValueError):
                sys.path.remove(base_dir)


def _default_loader(module_name: str, base_dir: str) -> Callable[[], Any]:
    """构造（目录 + 模块名）的加载函数供惰性代理使用。"""

    def _load() -> Any:
        """执行带目录上下文的模块导入。"""
        return _import_with_dir(module_name, base_dir)

    return _load


class LazyModule:
    """惰性模块代理：首次访问属性/调用时才导入并缓存结果。"""

    def __init__(self, loader: Callable[[], Any]):
        """初始化代理。

        Args:
            loader: 返回模块对象的加载函数
        """
        self._loader = loader
        self._module: Any = None

    def load(self) -> Any:
        """导入并返回已缓存的模块对象。"""
        if self._module is None:
            self._module = self._loader()
        return self._module

    def __getattr__(self, attr: str) -> Any:
        """按需导入后返回模块属性。"""
        return getattr(self.load(), attr)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """按需导入后将调用委托给模块本身。"""
        return self.load()(*args, **kwargs)


def lazy_module(module_name: str, base_dir: str = "") -> LazyModule:
    """创建惰性模块代理（评审 P2-8 样板收敛）。

    Args:
        module_name: 同目录模块名（不含 .py）；若 base_dir 指向项目根，
            可传完整模块名（如 'common.mysql_client'）
        base_dir: 可选显式目录；缺省取调用方 __file__ 所在目录

    Returns:
        LazyModule 实例（首次属性访问/调用即导入并缓存）
    """
    caller_file = sys._getframe(1).f_globals.get("__file__") or __file__
    if not base_dir:
        base_dir = os.path.dirname(os.path.abspath(caller_file))
    return LazyModule(_default_loader(module_name, base_dir))
