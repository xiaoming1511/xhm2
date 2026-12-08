# -*- coding: utf-8 -*-
"""smoke 测试公共辅助：环境变量、临时凭据文件、有界轮询、隔离 HOME。

设计约束：

- 所有连接参数只从 ``XHM_SMOKE_*`` 读取，并提供本地默认值；
- 不在日志/断言里输出口令或私钥内容；
- 等待外部服务一律使用带 deadline 的轮询（:func:`wait_until`），不裸 sleep；
- MySQL 凭据写入 0o600 的临时 ``--defaults-extra-file``，避免进 argv；
- SSH 使用临时 HOME 中的 ``~/.ssh/config`` 指定端口/私钥，测试结束自动清理。
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
import time
import unittest
import uuid

SMOKE_ENABLED = os.environ.get("XHM_SMOKE") == "1"
SMOKE_REASON = "集成 smoke 默认跳过；设置 XHM_SMOKE=1 并启动本地 MySQL/Redis/sshd 后运行"
#: 所有 smoke 用例类统一使用的 skip 守卫
smoke_only = unittest.skipUnless(SMOKE_ENABLED, SMOKE_REASON)


def env(name: str, default: str) -> str:
    """读取环境变量；未设置或空串时返回默认值。"""
    value = os.environ.get(name)
    return default if value is None or value == "" else value


MYSQL_HOST = env("XHM_SMOKE_MYSQL_HOST", "127.0.0.1")
MYSQL_PORT = int(env("XHM_SMOKE_MYSQL_PORT", "3306"))
MYSQL_USER = env("XHM_SMOKE_MYSQL_USER", "root")
MYSQL_PASSWORD = env("XHM_SMOKE_MYSQL_PASSWORD", "")
MYSQL_DATABASE = env("XHM_SMOKE_MYSQL_DATABASE", "xhm_smoke")

REDIS_HOST = env("XHM_SMOKE_REDIS_HOST", "127.0.0.1")
REDIS_PORT = int(env("XHM_SMOKE_REDIS_PORT", "6379"))

SSH_HOST = env("XHM_SMOKE_SSH_HOST", "127.0.0.1")
SSH_PORT = int(env("XHM_SMOKE_SSH_PORT", "22"))
SSH_USER = env("XHM_SMOKE_SSH_USER", os.environ.get("USER") or "root")
SSH_KEY = os.path.expanduser(env("XHM_SMOKE_SSH_KEY", "~/.ssh/id_ed25519"))


def unique_name(prefix: str) -> str:
    """生成进程内唯一的名字（表名/键名/临时文件），避免用例之间互相干扰。"""
    return "{}{}".format(prefix, uuid.uuid4().hex[:12])


def wait_until(predicate, *, timeout: float = 30.0, interval: float = 0.25, description="条件"):
    """有界轮询直到 predicate 为真；超时抛 AssertionError（带最后一次异常）。

    Args:
        predicate: 无参可调用对象，返回真值表示就绪
        timeout: 最长等待秒数
        interval: 轮询间隔秒数
        description: 超时信息里的描述
    """
    deadline = time.monotonic() + timeout
    last_error = None
    while True:
        try:
            if predicate():
                return
        except Exception as exc:  # 服务尚未就绪时连接异常是预期情况
            last_error = exc
        if time.monotonic() >= deadline:
            detail = "；最后错误: {}".format(last_error) if last_error is not None else ""
            raise AssertionError("等待 {} 超时（{}s）{}".format(description, timeout, detail))
        time.sleep(interval)


@contextlib.contextmanager
def isolated_home():
    """临时 HOME，避免测试读取真实用户的 ~/.my.cnf、~/.ssh/config。

    优先放在 ``/tmp``：OpenSSH 的 ControlPath 有 104 字节上限，macOS 默认
    ``TMPDIR`` 很长，套上 controlmasters 后容易超限（生产代码未做长度兜底）。
    """
    base = "/tmp" if os.path.isdir("/tmp") else None
    with tempfile.TemporaryDirectory(prefix="xhm_smoke_home_", dir=base) as home:
        ssh_dir = os.path.join(home, ".ssh")
        os.makedirs(ssh_dir, mode=0o700)
        yield home


def activate_home(stack, home: str) -> None:
    """把 ``HOME`` 指向临时目录，并在 ExitStack 关闭时恢复。"""
    from unittest import mock

    patcher = mock.patch.dict(os.environ, {"HOME": home})
    patcher.start()
    stack.callback(patcher.stop)


def _passwd_home() -> str:
    """当前用户在 passwd 里的 home（OpenSSH 读配置用的是它，不是 ``$HOME``）。"""
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError):
        return os.path.expanduser("~")


@contextlib.contextmanager
def ssh_config_block():
    """在真实 ``~/.ssh/config`` 顶部临时插入 smoke Host 块，退出时原样恢复。

    为什么不能只改 ``$HOME``：OpenSSH 用 passwd 里的 home 定位 ``~/.ssh/config``，
    不读 ``HOME`` 环境变量。项目里的 ``run_remote_command`` / ``run_scp_command``
    也不接受端口与私钥参数，因此在真实配置顶部临时加一个只匹配
    ``XHM_SMOKE_SSH_HOST`` 的 Host 块，是唯一不改生产代码又能指定
    Port/IdentityFile 的方式。

    该块在退出时（包括失败）恢复原文件；原本没有 config 时删除新建文件。
    ControlPath 仍通过 ``HOME`` 指向临时目录（见 :func:`activate_home`），
    不会在用户 ``~/.ssh`` 里留下 socket。
    """
    if not os.path.isfile(SSH_KEY):
        raise AssertionError("XHM_SMOKE_SSH_KEY 指向的私钥不存在: {}".format(SSH_KEY))
    ssh_dir = os.path.join(_passwd_home(), ".ssh")
    created_dir = not os.path.isdir(ssh_dir)
    os.makedirs(ssh_dir, exist_ok=True)
    if created_dir:
        os.chmod(ssh_dir, 0o700)
    config_path = os.path.join(ssh_dir, "config")
    original = None
    original_mode = None
    if os.path.isfile(config_path):
        with open(config_path, "r", encoding="utf-8") as handle:
            original = handle.read()
        original_mode = os.stat(config_path).st_mode & 0o777

    fd, known_hosts = tempfile.mkstemp(prefix="xhm_smoke_known_hosts_")
    os.close(fd)
    block = (
        "# >>> xhm smoke (temporary) >>>\n"
        "Host {host}\n"
        "  HostName {host}\n"
        "  Port {port}\n"
        "  User {user}\n"
        "  IdentityFile {key}\n"
        "  IdentitiesOnly yes\n"
        "  StrictHostKeyChecking accept-new\n"
        "  UserKnownHostsFile {known}\n"
        "# <<< xhm smoke (temporary) <<<\n"
    ).format(host=SSH_HOST, port=SSH_PORT, user=SSH_USER, key=SSH_KEY, known=known_hosts)
    try:
        with open(config_path, "w", encoding="utf-8") as handle:
            handle.write(block + (original or ""))
        os.chmod(config_path, 0o600)
        yield
    finally:
        with contextlib.suppress(OSError):
            if original is None:
                os.remove(config_path)
            else:
                with open(config_path, "w", encoding="utf-8") as handle:
                    handle.write(original)
                if original_mode is not None:
                    os.chmod(config_path, original_mode)
        with contextlib.suppress(OSError):
            os.remove(known_hosts)
        if created_dir:
            with contextlib.suppress(OSError):
                os.rmdir(ssh_dir)


def _cnf_quote(value: str) -> str:
    """把值写成 MySQL option file 的双引号形式（转义 ``\\`` 与 ``"``）。"""
    return '"{}"'.format(str(value).replace("\\", "\\\\").replace('"', '\\"'))


@contextlib.contextmanager
def mysql_option_file():
    """创建 0o600 的临时 MySQL option file，测试结束删除。

    口令只写入文件（``--defaults-extra-file``），不出现在 argv 或环境变量里。
    """
    fd, path = tempfile.mkstemp(prefix="xhm_smoke_mysql_", suffix=".cnf")
    try:
        os.fchmod(fd, 0o600)
        content = (
            "[client]\n"
            "host={host}\n"
            "port={port}\n"
            "user={user}\n"
            "password={password}\n"
            "default-character-set=utf8mb4\n"
        ).format(
            host=_cnf_quote(MYSQL_HOST),
            port=MYSQL_PORT,
            user=_cnf_quote(MYSQL_USER),
            password=_cnf_quote(MYSQL_PASSWORD),
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        yield path
    finally:
        with contextlib.suppress(OSError):
            os.remove(path)


def mysql_command(cnf_path: str, database: str | None = None, extra: list | None = None) -> list:
    """用项目代码解析 mysql 客户端路径，拼出 smoke 用的命令。

    ``--defaults-extra-file`` 必须是 mysql 的第一个参数。
    """
    from common.mysql_client import get_mysql_cmd

    cmd = [
        get_mysql_cmd(),
        "--defaults-extra-file={}".format(cnf_path),
        # MySQL 8 默认 caching_sha2_password；容器端口是明文 TCP，首次认证
        # 需要向服务端索取 RSA 公钥，否则会报 "Authentication requires secure connection"。
        "--get-server-public-key",
        "-N",
        "-B",
        "--default-character-set=utf8mb4",
    ]
    if extra:
        cmd.extend(extra)
    if database:
        cmd.append(database)
    return cmd


def redis_cli(*args: str) -> str:
    """在本机直接调用 redis-cli（用于准备数据与独立断言，不走项目代码）。

    Returns:
        redis-cli 的 stdout（已 strip）。
    """
    exe = shutil.which("redis-cli")
    if not exe:
        raise AssertionError("未找到 redis-cli（CI 由 redis-tools 提供）")
    proc = subprocess.run(
        [exe, "-h", REDIS_HOST, "-p", str(REDIS_PORT), *list(args)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(
            "redis-cli {} 失败: {}".format(" ".join(args), (proc.stderr or "").strip())
        )
    return (proc.stdout or "").strip()


def ssh_ready() -> bool:
    """检查临时 HOME 下的 sshd 是否可登录（供 wait_until 使用）。"""
    from common.ssh_utils import run_remote_command

    ok, out = run_remote_command(SSH_HOST, "printf xhm_smoke_ready", user=SSH_USER, timeout=10)
    return bool(ok and out.strip() == "xhm_smoke_ready")


def repo_root() -> str:
    """仓库根（与生产代码使用同一解析逻辑）。"""
    from common.paths import get_repo_root

    return get_repo_root()


def cleanup_repo_temp(path: str) -> None:
    """删除临时文件；目录为空时一并删除，避免污染工作树。"""
    with contextlib.suppress(OSError):
        os.remove(path)
    with contextlib.suppress(OSError):
        os.rmdir(os.path.dirname(path))
