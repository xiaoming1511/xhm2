#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
push.py - 文件推送公共模块

提供统一的文件推送接口，支持多渠道（本地复制、SCP 远程推送等）。
采用策略模式 + 管理器编排，松耦合设计便于扩展新渠道。

============================================================
设计概览
============================================================
- PushChannel  (ABC)        : 推送渠道抽象基类，定义 push() 契约
- LocalCopyChannel          : 本地复制渠道（含 chmod）
- ScpChannel                : SCP 远程推送渠道（含 mkdir、远程 chmod）
- PushManager               : 多渠道编排器（注册/链式推送/错误隔离/日志）
- push_file()               : 便捷函数，一行调用
- PushResult  (dataclass)   : 推送结果（成功标志、消息、渠道名）

============================================================
错误处理
============================================================
- 单渠道失败不中断其他渠道（错误隔离）
- 失败结果通过 PushResult.success=False 返回，不抛异常
- 全部渠道尝试完毕后汇总结果
- 日志同时输出到 safe_print 和可选的 log_file

============================================================
使用示例
============================================================
方式一：便捷函数（单文件推送）

    from common.push import push_file, LocalCopyChannel, ScpChannel

    push_file(
        "report.tok",
        channels=[
            LocalCopyChannel("/home/itm6/asiainfo/data31", file_mode=0o755),
            ScpChannel("10.108.131.97", "/data/bsm_dashboard/yx", file_mode=0o755),
        ],
    )

方式二：管理器（多文件、按需选择渠道）

    from common.push import PushManager, LocalCopyChannel, ScpChannel

    mgr = PushManager(
        [
            LocalCopyChannel("/home/itm6/asiainfo/data31", file_mode=0o755),
            ScpChannel("10.108.131.97", "/data/bsm_dashboard/yx", file_mode=0o755),
        ],
        log_file="push.log",
    )
    mgr.push_all("report.tok")          # 推送到所有已注册渠道
    mgr.push_to("scp", "report.txt")    # 仅推送到指定渠道

方式三：扩展自定义渠道

    from common.push import PushChannel, PushResult

    class FtpChannel(PushChannel):
        @property
        def name(self) -> str:
            return "ftp"

        def push(self, local_path, file_mode=None):
            # 实现 FTP 上传逻辑
            return PushResult(success=True, channel=self.name, message="OK")

    mgr = PushManager([FtpChannel()])
    mgr.push_all("report.txt")

============================================================
日志格式
============================================================
每条记录格式：
    [2026-07-10 12:00:00] [CHANNEL_NAME] OK|FAIL: <message>

默认输出到 stdout（经 safe_print），若指定 log_file 则同时追加写入文件。
"""

from __future__ import annotations

import datetime
import os
import shlex
from abc import ABC, abstractmethod
from dataclasses import dataclass

from common.framework_config import get_ssh_user
from common.ssh_utils import run_remote_command, run_scp_command
from common.utils import (
    ensure_dir,
    run_command,
    safe_print,
    write_text,
)

# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class PushResult:
    """推送结果。

    Attributes:
        success: 是否成功
        channel: 渠道名称
        message: 结果消息（成功时为目标路径，失败时为错误信息）
    """

    success: bool
    channel: str
    message: str = ""


# ---------------------------------------------------------------------------
# 渠道抽象基类
# ---------------------------------------------------------------------------


class PushChannel(ABC):
    """推送渠道抽象基类。

    所有渠道必须实现 ``name`` 属性和 ``push`` 方法。
    可选实现 ``validate`` 方法用于推送前配置校验。
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """渠道名称（唯一标识，如 'local'、'scp'）"""
        raise NotImplementedError

    @abstractmethod
    def push(self, local_path: str, file_mode: int | None = None) -> PushResult:
        """执行推送。

        Args:
            local_path: 本地源文件路径
            file_mode: 可选的权限模式（八进制，如 0o755）

        Returns:
            PushResult 推送结果
        """
        raise NotImplementedError

    def validate(self) -> bool:
        """推送前校验配置（可选实现）。

        Returns:
            True 表示配置有效，False 表示无效
        """
        return True


# ---------------------------------------------------------------------------
# 具体渠道：本地复制
# ---------------------------------------------------------------------------


class LocalCopyChannel(PushChannel):
    """本地复制渠道。

    将源文件复制到指定的本地目录，可设置权限。

    Args:
        dest_dir: 目标目录
        file_mode: 可选权限模式（八进制，如 0o755）
        copy_flags: cp 命令参数，默认 ["-f"]
    """

    def __init__(
        self,
        dest_dir: str,
        file_mode: int | None = None,
        copy_flags: list[str] | None = None,
    ) -> None:
        """Configure a local-copy destination and optional file mode."""
        self.dest_dir = dest_dir
        self.file_mode = file_mode
        self.copy_flags = copy_flags if copy_flags is not None else ["-f"]

    @property
    def name(self) -> str:
        """Return the local channel identifier."""
        return "local"

    def validate(self) -> bool:
        """Validate the configured destination directory."""
        if not self.dest_dir:
            safe_print("[!] [local] 目标目录为空")
            return False
        return True

    def push(self, local_path: str, file_mode: int | None = None) -> PushResult:
        """Copy a local file and apply the requested mode to the copy."""
        if not os.path.exists(local_path):
            return PushResult(False, self.name, "源文件不存在: {}".format(local_path))

        mode = file_mode if file_mode is not None else self.file_mode

        try:
            ensure_dir(self.dest_dir)
        except OSError as exc:
            return PushResult(False, self.name, "创建目录失败: {}".format(exc))

        # cp -p 保留权限（本地 cp -p 同时保留 mode/mtime/atime）。
        # OCR 批次七：无条件带上 -p——原先「调用方已传 -p 则本侧返回 []」
        # 再从用户列表里滤掉 -p，结果 argv 里一个 -p 都没有，
        # 文档承诺的保留权限行为恰好在调用方主动要求时失效。
        dest_path = os.path.join(self.dest_dir, os.path.basename(local_path))
        copy_flags = ["-p"]
        copy_flags += [f for f in self.copy_flags if f != "-p"]
        cmd = ["cp", *copy_flags, local_path, dest_path]
        ok, _, err = run_command(cmd)
        if not ok:
            return PushResult(False, self.name, "复制失败: {}".format(err))

        # 评审 P3-7：权限只作用在**目标副本**上。原实现 chmod 源文件，
        # 多渠道推同一文件且 file_mode 不同时会互相覆盖，还会把用户文件改掉。
        if mode is not None:
            try:
                os.chmod(dest_path, mode)
            except OSError as exc:
                # OCR 批次二十六：文件已成功复制，仅权限未生效——原先返回
                # 失败会让调用方误判为未投递而重推/误报目标状态。改为成功
                # 但在消息中带上 chmod 失败详情。
                return PushResult(
                    True,
                    self.name,
                    "{} (chmod 失败: {})".format(dest_path, exc),
                )

        return PushResult(True, self.name, dest_path)


# ---------------------------------------------------------------------------
# 具体渠道：SCP 远程推送
# ---------------------------------------------------------------------------


class ScpChannel(PushChannel):
    """SCP 远程推送渠道。

    通过 SCP 将文件推送到远程主机，可自动创建远程目录并设置权限。

    Args:
        host: 远程主机 IP
        dest_dir: 远程目标目录
        file_mode: 可选权限模式（八进制，如 0o755）
        user: SSH 用户名，默认从 framework_config 获取
        connect_timeout: 连接超时（秒），用于远程 mkdir/chmod
        scp_timeout: SCP 传输超时（秒）
    """

    def __init__(
        self,
        host: str,
        dest_dir: str,
        file_mode: int | None = None,
        user: str | None = None,
        connect_timeout: int = 30,
        scp_timeout: int = 60,
    ) -> None:
        """Configure an SCP destination, credentials, and timeouts."""
        self.host = host
        self.dest_dir = dest_dir
        self.file_mode = file_mode
        self.user = user
        self.connect_timeout = connect_timeout
        self.scp_timeout = scp_timeout

    @property
    def name(self) -> str:
        """Return the SCP channel identifier."""
        return "scp"

    def validate(self) -> bool:
        """Validate the remote host and destination directory."""
        if not self.host:
            safe_print("[!] [scp] 远程主机为空")
            return False
        if not self.dest_dir:
            safe_print("[!] [scp] 远程目录为空")
            return False
        return True

    def _ssh_user(self) -> str:
        """Return the configured or framework-default SSH user."""
        return self.user or get_ssh_user()

    def push(self, local_path: str, file_mode: int | None = None) -> PushResult:
        """Create the remote directory, transfer one file, then set remote mode."""
        if not os.path.exists(local_path):
            return PushResult(False, self.name, "源文件不存在: {}".format(local_path))

        mode = file_mode if file_mode is not None else self.file_mode
        ssh_user = self._ssh_user()
        remote_target = self.dest_dir.rstrip("/") + "/"
        file_name = os.path.basename(local_path)

        # 1. 确保远程目录存在（dest_dir 单引号转义，防命令注入，评审 M2）
        ok, out = run_remote_command(
            self.host,
            "mkdir -p " + shlex.quote(self.dest_dir),
            user=ssh_user,
            timeout=self.connect_timeout,
        )
        if not ok:
            return PushResult(False, self.name, "远程目录创建失败: {}".format(out))

        # 2. SCP 推送（-p 保留权限和时间戳）
        ok, _, err = run_scp_command(
            local_path,
            remote_target,
            host=self.host,
            user=ssh_user,
            timeout=self.scp_timeout,
            preserve_perms=True,
        )
        if not ok:
            return PushResult(False, self.name, "SCP 推送失败: {}".format(err))

        # 3. 远程 chmod（评审 P3-7：不再改本地源文件权限；复用 ControlMaster
        #    连接，SSH 握手已在上一步建好，这里只是多一条命令）
        if mode is not None:
            remote_file = remote_target + file_name
            ok, out = run_remote_command(
                self.host,
                "chmod {:o} {}".format(mode, shlex.quote(remote_file)),
                user=ssh_user,
                timeout=self.connect_timeout,
            )
            if not ok:
                return PushResult(False, self.name, "远程设置权限失败: {}".format(out))

        return PushResult(True, self.name, "{}:{}".format(self.host, remote_target + file_name))


# ---------------------------------------------------------------------------
# 管理器：多渠道编排
# ---------------------------------------------------------------------------


class PushManager:
    """推送管理器。

    注册多个 PushChannel，统一编排推送流程，包含错误隔离与日志记录。

    Args:
        channels: 渠道列表
        log_file: 可选日志文件路径，若指定则将推送日志追加写入该文件

    示例::

        mgr = PushManager(
            [
                LocalCopyChannel("/data/out", file_mode=0o755),
                ScpChannel("10.108.131.97", "/data/bsm_dashboard/yx", file_mode=0o755),
            ],
            log_file="push.log",
        )
        mgr.push_all("report.tok")
        mgr.push_to("scp", "report.txt")
    """

    def __init__(
        self,
        channels: list[PushChannel] | None = None,
        log_file: str | None = None,
    ) -> None:
        """Register initial channels and an optional audit log file."""
        self._channels: list[PushChannel] = []
        self.log_file = log_file
        self._index: dict[str, PushChannel] = {}
        for channel in channels or []:
            self.add_channel(channel)

    # -- 渠道管理 --

    def add_channel(self, channel: PushChannel) -> "PushManager":
        """注册渠道（支持链式调用）。

        OCR 批次二十六：渠道名重复时原先静默覆盖 ``_index``（同名渠道只剩
        最后一个能被 push_to 命中，而 _channels/push_all/list_channels 仍保留
        两份，行为不一致且重复投递）。现在拒绝重复注册并告警，保持
        _channels 与 _index 一致。
        """
        for existing in self._channels:
            if existing.name == channel.name:
                safe_print(
                    "[!] [push] 渠道名重复，拒绝注册: {}（如需同渠道多个目标，"
                    "请为渠道实现不同 name）".format(channel.name)
                )
                return self
        self._channels.append(channel)
        self._index[channel.name] = channel
        return self

    def get_channel(self, name: str) -> PushChannel | None:
        """按名称获取渠道"""
        return self._index.get(name)

    def list_channels(self) -> list[str]:
        """列出所有已注册渠道名称"""
        return [c.name for c in self._channels]

    # -- 推送 --

    def push_all(self, local_path: str, file_mode: int | None = None) -> list[PushResult]:
        """推送文件到所有已注册渠道。

        单渠道失败不影响其他渠道，返回所有渠道的结果列表。
        """
        results: list[PushResult] = []
        for channel in self._channels:
            result = self._safe_push(channel, local_path, file_mode)
            results.append(result)
        return results

    def push_to(
        self,
        channel_name: str,
        local_path: str,
        file_mode: int | None = None,
    ) -> PushResult:
        """推送文件到指定渠道。

        若渠道不存在，返回失败结果（不抛异常）。
        """
        channel = self._index.get(channel_name)
        if channel is None:
            msg = "渠道不存在: {}".format(channel_name)
            self._log("FAIL", channel_name, msg)
            return PushResult(False, channel_name, msg)
        return self._safe_push(channel, local_path, file_mode)

    # -- 内部方法 --

    def _safe_push(
        self,
        channel: PushChannel,
        local_path: str,
        file_mode: int | None,
    ) -> PushResult:
        """安全推送：捕获异常，确保单渠道失败不影响其他渠道"""
        try:
            if not channel.validate():
                msg = "渠道配置校验失败"
                self._log("FAIL", channel.name, msg)
                return PushResult(False, channel.name, msg)
            result = channel.push(local_path, file_mode)
        # 单个渠道失败不能影响其他渠道，转为该渠道的失败结果。
        except Exception as exc:
            result = PushResult(False, channel.name, "异常: {}".format(exc))

        status = "OK" if result.success else "FAIL"
        self._log(status, result.channel, result.message)
        return result

    def _log(self, status: str, channel: str, message: str) -> None:
        """记录推送日志（safe_print + 可选文件）"""
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = "[{}] [{}] {}: {}".format(ts, channel.upper(), status, message)
        safe_print(line)
        if self.log_file:
            try:
                write_text(self.log_file, line + "\n", append=True)
            except OSError as exc:
                safe_print("[!] [push] 日志写入失败: {}".format(exc))


# ---------------------------------------------------------------------------
# 便捷函数
# ---------------------------------------------------------------------------


def push_file(
    local_path: str,
    channels: list[PushChannel],
    file_mode: int | None = None,
    log_file: str | None = None,
) -> list[PushResult]:
    """便捷推送函数：一次性推送到多个渠道。

    Args:
        local_path: 本地源文件路径
        channels: 渠道列表
        file_mode: 可选权限模式（八进制，如 0o755）
        log_file: 可选日志文件路径

    Returns:
        各渠道推送结果列表

    示例::

        push_file(
            "report.tok",
            [
                LocalCopyChannel("/data/out", file_mode=0o755),
                ScpChannel("10.108.131.97", "/data/dash", file_mode=0o755),
            ],
        )
    """
    mgr = PushManager(channels, log_file=log_file)
    return mgr.push_all(local_path, file_mode=file_mode)
