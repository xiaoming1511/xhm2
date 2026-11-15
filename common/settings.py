#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块配置惰性读取助手（评审 P2-8 配置三轨收敛）。

将模块级 config.py 从「import 时固化常量 + refresh_runtime_config 重抄赋值」样板
收敛为「模块级 ``__getattr__``（PEP 562，Python 3.7+）惰性读取」：
每次属性访问实时读取 framework_config（内部有缓存），天然支持配置热重载，
框架层无需再维护 refresh 映射表。

使用方式::

    # modules/xxx/config.py
    # -*- coding: utf-8 -*-
    \"\"\"...\"\"\"
    from common.settings import make_lazy_attrs

    _SPEC = {
        "API_PORT": ("service", "api_port", 8080),
        "API_HOST": ("service", "api_host", "127.0.0.1"),
    }
    __getattr__ = make_lazy_attrs(_SPEC)

    # 调用方（import 语法不变，触发模块 __getattr__）
    from modules.xxx.config import API_PORT, API_HOST
    assert API_PORT == 8080
"""

import os
from typing import Any, Callable, Dict, Tuple, Union

from common.framework_config import get as _fc_get

# 规范表条目：属性名 -> (配置节, 配置键, 默认值) 或
# (配置节, 配置键, 默认值, 加工函数)（加工函数对读取结果做转换，如 tuple/list 包裹）
SpecTable = Dict[str, Union[Tuple[str, str, Any], Tuple[str, str, Any, Callable[[Any], Any]]]]


def _read_config(section: str, key: str, default: Any) -> Any:
    """读取配置值，空串视为「未配置」并按需派生。

    framework.yaml 里的路径类配置用空串表示「按仓库根自动派生」（不能用
    删键，空段会被 YAML 解析成 None 并触发 config_validator 的类型错误）。
    此处只在**默认值可调用**时才把空串当缺失去派生，因此不影响那些
    以空串为合法值的配置项（如 ``alert.config_json``、``check_files.output_dir``）。
    """
    if callable(default):
        value = _fc_get(section, key, None)
        if value is None or (isinstance(value, str) and not value.strip()):
            return default()
        return value
    return _fc_get(section, key, default)


def lazy_get(spec: SpecTable, name: str) -> Any:
    """按规范表惰性读取一个配置属性。

    Args:
        spec: 属性名到 (配置节, 配置键, 默认值[, 加工函数]) 的规范表
        name: 属性名

    Returns:
        配置值（实时读取 framework_config；含加工函数时先加工）

    Raises:
        AttributeError: name 不在规范表中
    """
    item = spec.get(name)
    if item is None:
        raise AttributeError(name)
    if len(item) == 4:
        section, key, default, transform = item  # type: ignore
        return transform(_read_config(section, key, default))
    section, key, default = item
    return _read_config(section, key, default)


# OCR 批次二十八：返回值标注为 Callable[[str], Any]（PEP 562 标准签名），
# 原来的 Any 会丢失全部静态检查能力，下游模块 config.py 的推断也随之退化。
def make_lazy_attrs(spec: SpecTable) -> Callable[[str], Any]:
    """基于规范表构造模块级 ``__getattr__``（PEP 562）。

    Args:
        spec: 属性名到 (配置节, 配置键, 默认值) 的规范表

    Returns:
        可直接赋值给模块 ``__getattr__`` 的函数
    """

    def __getattr__(name: str) -> Any:  # noqa: N807  (PEP 562 模块级钩子)
        """按规范表惰性读取模块配置属性。"""
        return lazy_get(spec, name)

    return __getattr__


def get_output_encoding() -> str:
    """业务输出文件编码（监控结果/报表/日志落盘），缺省 gbk。

    生产终端与下游系统均为 GBK，输出文件写 UTF-8 会让 ``cat`` / 导入直接乱码；
    本地调试需要 UTF-8 时设 ``XHM_OUTPUT_ENCODING=utf-8``，或改
    framework.yaml 的 ``logging.output_encoding``。
    """
    override = (os.environ.get("XHM_OUTPUT_ENCODING") or "").strip()
    if override:
        return override
    # OCR 批次二十六：配置值可能是 None/空白/非字符串（YAML 误写成数字等），
    # 原实现会把空串或 "123" 之类直接交给 open(encoding=...)，抛
    # LookupError: unknown encoding。先 strip 再判空，兜底回 gbk。
    return str(_fc_get("logging", "output_encoding", "gbk") or "").strip() or "gbk"
