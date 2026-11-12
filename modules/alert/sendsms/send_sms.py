#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""短信发送实现：调用发送命令并解析结果。"""

import os
import sys
from typing import Tuple

from common.utils import safe_print, read_text_auto, run_remote_command, safe_main, ValidationError, NetworkError


def _get_remote_cmd_prefix() -> str:
    """惰性读取远程短信命令前缀（兼容脚本模式，评审 P2-14）。"""
    from modules.alert.sendsms.config import REMOTE_CMD_PREFIX
    return REMOTE_CMD_PREFIX


def read_file_content(file_path: str) -> str:
    """read file content"""
    return read_text_auto(file_path, strip=True)


def _sms_gateway() -> Tuple[str, str]:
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
            "或环境变量 SMS_REMOTE_HOST/SMS_REMOTE_USER")
    return str(remote_host), str(remote_user)


def send_sms(message: str, channel: str, code: str) -> Tuple[bool, str]:
    """send sms"""
    import shlex
    remote_host, remote_user = _sms_gateway()
    safe_msg = shlex.quote(str(message))
    safe_channel = shlex.quote(str(channel))
    safe_code = shlex.quote(str(code))
    full_remote_cmd = "{} {} {} {}".format(_get_remote_cmd_prefix(), safe_msg, safe_channel, safe_code)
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
    user_code = args[2] if len(args) > 2 else "10086120"

    if os.path.exists(input_source):
        msg_content = read_file_content(input_source)
    else:
        msg_content = input_source

    success, output = send_sms(msg_content, user_channel, user_code)
    if success:
        fmt.success("发送成功", data={"code": user_code, "channel": user_channel})
    else:
        fmt.error("发送失败: {}".format(output))
    fmt.output_result()


if __name__ == "__main__":
    main()
