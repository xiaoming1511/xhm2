#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""短信发送实现：调用发送命令并解析结果。"""

from __future__ import annotations

import os
import sys

from common.utils import (
    ValidationError,
    read_text_auto,
    run_remote_command,
    safe_main,
)


def _get_remote_cmd_prefix() -> str:
    """惰性读取远程短信命令前缀（兼容脚本模式，评审 P2-14）。"""
    from modules.alert.sendsms.config import REMOTE_CMD_PREFIX

    return str(REMOTE_CMD_PREFIX)


def read_file_content(file_path: str) -> str:
    """read file content"""
    return read_text_auto(file_path, strip=True)


def _sms_gateway() -> tuple[str, str]:
    """解析短信网关（评审 P1-16：禁止代码硬编码，配置集中）。

    优先级：环境变量 SMS_REMOTE_HOST/SMS_REMOTE_USER > framework.yaml
    sendsms.remote_host/remote_user；均未配置时报错而非静默使用写死值。

    Returns:
        (remote_host, remote_user)
    """
    from modules.alert.sendsms.config import REMOTE_HOST, REMOTE_USER

    remote_host = os.getenv("SMS_REMOTE_HOST") or REMOTE_HOST
    remote_user = os.getenv("SMS_REMOTE_USER") or REMOTE_USER
    if not remote_host or not remote_user:
        raise ValidationError(
            "未配置短信网关：framework.yaml sendsms.remote_host/remote_user "
            "或环境变量 SMS_REMOTE_HOST/SMS_REMOTE_USER"
        )
    return str(remote_host), str(remote_user)


def send_sms(message: str, channel: str, code: str) -> tuple[bool, str]:
    """send sms"""
    import shlex

    remote_host, remote_user = _sms_gateway()
    safe_msg = shlex.quote(str(message))
    safe_channel = shlex.quote(str(channel))
    safe_code = shlex.quote(str(code))
    full_remote_cmd = "{} {} {} {}".format(
        _get_remote_cmd_prefix(), safe_msg, safe_channel, safe_code
    )
    ok, output = run_remote_command(remote_host, full_remote_cmd, user=remote_user, timeout=30)
    return ok, output


@safe_main
def main() -> None:
    """main"""
    from common.output import create_formatter

    json_mode = "--json" in sys.argv
    args = [a for a in sys.argv[1:] if a != "--json"]
    fmt = create_formatter(json_mode=json_mode, command="sendsms")

    if len(args) < 2:
        raise ValidationError("参数不足，用法: sendsms <消息/文件路径> <通道> [代码] [--json]")

    input_source = args[0]
    user_channel = args[1]
    # OCR 批次二十八：默认短信代码不再硬编码在入口，收敛到
    # modules/alert/sendsms/config.py 的 DEFAULT_SMS_CODE
    # （framework.yaml sendsms.default_code / 环境变量 SMS_DEFAULT_CODE 可覆盖），
    # 不同环境的默认代码不同时 CLI 直调不再发错。
    from modules.alert.sendsms.config import DEFAULT_SMS_CODE

    user_code = args[2] if len(args) > 2 else str(DEFAULT_SMS_CODE)

    # OCR：exists 对目录同样 True——目录输入会让 read_text_auto 抛
    # IsADirectoryError 被归为「未知异常」而非用法错误。isfile 才读文件。
    msg_content = read_file_content(input_source) if os.path.isfile(input_source) else input_source

    success, output = send_sms(msg_content, user_channel, user_code)
    if success:
        fmt.success("发送成功", data={"code": user_code, "channel": user_channel})
    else:
        fmt.error("发送失败: {}".format(output))
    # 必须把 code 交回去：告警链路上游（alert.py / nginx_max.sh）要靠退出码
    # 判断「这条短信到底发出去没有」，原实现丢弃返回值 → 发送失败也 exit 0。
    sys.exit(fmt.output_result())


if __name__ == "__main__":
    main()
