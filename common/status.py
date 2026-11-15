#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""监控状态码常量（全框架统一的**码值**，语义按模块定义）。

各监控模块此前各自写字面量 ``"0"/"1"/"2"``，一旦某处口径变更（例如把 ``"2"``
改成 ``"9"``），告警阈值、终端标签、JSON 消费方就会各说各话。这里把**码值**和
``1 = 正常`` 这一条公共语义收拢到一处。

注意：``0`` 与 ``2`` 的**具体含义按模块定义**，不可跨模块套用 ——

    模块            "0"                      "2"
    check_files     文件数不符合预期（业务）  目录不可达/执行失败（环境）
    check_nginx     进程不存在（离线）        进程在但端口未监听（业务异常）

告警侧按模块分别配阈值，不要假设「0 一定是业务、2 一定是环境」。
"""

STATUS_OK = "1"
STATUS_BIZ_FAIL = "0"
STATUS_ENV_FAIL = "2"

# OCR 批次二十八：全局常量名硬编码了「业务失败 vs 环境失败」的二分法，但
# docstring 已明确 0/2 的语义按模块定义——check_nginx 的 "2" 是**业务**异常
# （进程存活但端口未监听），让调用方 import STATUS_ENV_FAIL 表达业务失败
# 会自相矛盾。为 check_nginx 提供语义显式的别名常量；既有全局常量保留
# （check_files 的口径与全局命名一致，不受影响）。
NGINX_OFFLINE = "0"    # check_nginx：进程不存在（离线）
NGINX_BIZ_FAIL = "2"   # check_nginx：进程存活但端口未监听

LABELS = {
    STATUS_OK: "正常",
    STATUS_BIZ_FAIL: "异常",
    STATUS_ENV_FAIL: "环境异常",
}


def label(status: str) -> str:
    """返回状态码的通用中文标签；未知状态码原样返回。

    仅用于兜底展示。模块有专门文案时（如 check_nginx 的「离线」）应使用
    模块自己的映射表。

    Args:
        status: 状态码字符串（"0"/"1"/"2"）

    Returns:
        中文标签，未知时返回原始值
    """
    return LABELS.get(str(status), str(status))
