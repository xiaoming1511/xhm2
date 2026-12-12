#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""进程级锁文件管理模块（通用，无业务耦合）。

防止同一资源被多个进程同时占用，使用原子创建（O_CREAT|O_EXCL）
避免 TOCTOU 竞态，0o600 权限防止其他用户读取 PID。

锁文件目录从 framework.yaml 的 temp.lock_dir 读取（未配置时回退到用户目录
~/.xhm/locks，避免 /tmp 全局可预测路径，见评审 M6）；锁名前缀由调用方传入，
以区分不同业务场景。
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import os
import re
from typing import Callable

from common.framework_config import get as get_config
from common.utils import ensure_dir, safe_print


def get_lock_dir() -> str:
    """获取锁文件目录（跨平台，与 Windows 完全解耦）。

    优先级：
    1. framework.yaml 的 temp.lock_dir（运维显式指定）
    2. 用户目录 ``~/.xhm/locks``（评审 M6：收敛到专用目录，
       避免默认落 /tmp 的可预测全局路径）

    在非 Windows 环境（Linux/Unix/macOS）下仅依赖标准库与 POSIX 语义。
    """
    configured = get_config("temp", "lock_dir", None)
    if configured:
        return str(configured)
    return os.path.join(os.path.expanduser("~"), ".xhm", "locks")


def _lock_dir_owned_by_user(lock_dir: str) -> bool:
    """校验锁目录属主为当前用户（评审 M6：防 /tmp 下被其他用户预创建劫持）。

    Args:
        lock_dir: 锁目录路径

    Returns:
        True 表示属主可信，或环境无法判断（Windows）
    """
    if os.name == "nt":
        return True
    try:
        st = os.stat(lock_dir)
        return st.st_uid == os.getuid()
    except (AttributeError, OSError):
        return True


def sanitize_lock_name(name: str) -> str:
    """净化锁文件名，只保留安全字符，避免跨平台路径分隔符问题。"""
    return re.sub(r"[^\w\-.]", "_", name)


def pid_alive(pid: int) -> bool:
    """检测指定 PID 的进程是否仍在运行（POSIX 标准实现）。

    使用 os.kill(pid, 0) 检测，不发送真实信号。
    在非 POSIX 环境下回退为不可知（返回 False 让锁可被接管）。
    """
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        # 进程不存在
        return False
    except PermissionError:
        # 进程存在但无权限发信号
        return True
    except OSError:
        # Windows 上 os.kill 对不存在 PID 抛的是普通 OSError（ESRCH 不映射
        # 成 ProcessLookupError），只能视为已死以允许接管；POSIX 上存活
        # 状态无法判定时（EINVAL/资源耗尽等瞬时错误）不能假定"已死"——
        # 那会把仍在运行的持有者锁当陈旧锁删掉、放行第二个进程，正是本
        # 模块要防的并发访问。保守按"存活"处理，交由人工/超时机制解决。
        return os.name != "nt"


def _proc_starttime(pid: int) -> int | None:
    """读取进程启动时间（Linux /proc/<pid>/stat 第 22 字段，单位 tick）。

    评审 P2-*：与 PID 联合用于判定锁占用者，PID 被系统复用（新进程恰好
    拿到相同 PID）时启动时间不同，可识别为陈旧锁而非误判仍在运行。

    Args:
        pid: 进程 ID

    Returns:
        启动 tick；非 Linux 或读取失败返回 None
    """
    if os.name == "nt":
        return None
    try:
        with open("/proc/{}/stat".format(pid), "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
        # OCR：comm 字段（第 2 字段，括号内）可含空格甚至 ')'，按空白
        # split 会使后续字段整体错位——进程名带空格时 parts[21] 不是
        # starttime，PID 复用检测基于错误值。先取最后一个 ')' 之后的部分
        # 再切分，保证字段对齐。
        tail = raw[raw.rfind(")") + 1 :] if ")" in raw else raw
        parts = tail.split()
        if len(parts) < 20:
            return None
        # 去掉 comm 后 fields[0]=state(3), starttime 是原第 22 字段 → 偏移 19
        return int(parts[19])
    except (OSError, ValueError, IndexError):
        return None


def _lock_payload() -> str:
    """生成锁内容（JSON: pid + 进程启动时间，评审 P2-* 防 PID 复用误判）。"""
    return json.dumps({"pid": os.getpid(), "start": _proc_starttime(os.getpid())})


# OCR 批次二十八：记录已注册 atexit 回调的锁路径 -> 回调对象。长驻进程反复
# acquire/release 同一把锁时，旧实现每次 acquire 都注册新回调且从不注销，
# 回调与 lock_file 字符串会无限累积，shutdown 时还会对早已删除的路径重跑删除。
# 存回调对象是为了 release_lock 时能精确 unregister（atexit.unregister 只按
# 函数对象匹配，release_lock 直接注册会连其他锁的回调一起摘掉）。
_atexit_registered: dict[str, Callable[[], None]] = {}


def _remove_stale_lock(lock_file: str) -> bool:
    """原子接管残留锁文件。

    OCR 批次七：原先直接 unlink，存在 check-then-act 竞态——两个进程同时
    判定同一把锁陈旧时，A 先 unlink + 创建新锁，B 随后把 A 刚创建的新锁
    当旧锁删掉再建自己的，双方同时持锁，互斥保证被打破。
    改用 rename 原子抢占接管权：同一时刻只有一个进程能 rename 成功，
    失败方（FileNotFoundError）说明旧锁已被换走，本轮放弃接管。

    Returns:
        True 表示本进程赢得接管权（旧锁已移走），False 表示输给了其他进程。
    """
    stale = "{}.stale.{}".format(lock_file, os.getpid())
    try:
        os.rename(lock_file, stale)
    except OSError:
        # 文件不存在（别人已接管）或其他 I/O 问题：一律放弃本轮接管
        return False
    with contextlib.suppress(OSError):
        os.unlink(stale)
    return True


def _handle_existing_lock(lock_file: str, resource_desc: str) -> bool:
    """处理已存在的锁文件，返回 True 表示可接管，False 表示仍在运行。

    锁内容为 JSON（pid + 进程启动时间）或旧版裸 PID：
    - 进程存在且（有两者启动时间且一致，或缺失启动时间时仅按 PID 存活）
      → 判定仍在运行，拒绝；
    - 进程已退出，或 PID 复用（启动时间不一致）→ 清理残留接管。

    Args:
        lock_file: 锁文件路径
        resource_desc: 资源描述（用于日志，如配置文件路径）
    """
    old_pid: int | None = None
    old_start: int | None = None
    try:
        with open(lock_file, "r", encoding="utf-8", errors="replace") as f:
            content = f.read().strip()
        if content.startswith("{"):
            data = json.loads(content)
            # OCR 批次七：锁内容必须是对象、pid/start 字段类型必须合法。
            # int(None/浮点/非数字字符串) 抛 TypeError，data.get 在非对象
            # 上抛 AttributeError，原先都不在 except 列表里，会带着异常
            # 冒出 acquire_lock 崩掉调用方，而不是按损坏锁处理。
            # start 存成字符串时 old_start != current_start 恒为真，
            # 活锁会被误判成 PID 复用而接管——同样按损坏处理。
            if not isinstance(data, dict):
                raise ValueError("锁内容不是 JSON 对象")
            old_pid = int(data.get("pid", 0))
            old_start = data.get("start")
            if old_start is not None and not isinstance(old_start, (int, float)):
                raise ValueError("start 字段类型非法")
        else:
            old_pid = int(content)
    except (ValueError, TypeError, AttributeError, IOError):
        safe_print("[i] 锁文件损坏，自动接管")
        return _remove_stale_lock(lock_file)

    if not old_pid or not pid_alive(old_pid):
        safe_print("[i] 发现残留锁文件（PID 已退出），自动接管")
        return _remove_stale_lock(lock_file)

    # 双校验：PID 存活且启动时间一致 → 真正占用；不一致 → PID 复用（陈旧）
    current_start = _proc_starttime(old_pid)
    if old_start is not None and current_start is not None:
        if old_start != current_start:
            safe_print("[i] 锁文件 PID {} 已被系统复用（启动时间不一致），自动接管".format(old_pid))
            return _remove_stale_lock(lock_file)
        safe_print("[!] {} 正在被进程 {} 占用，请等待其完成".format(resource_desc, old_pid))
        return False

    safe_print("[!] {} 正在被进程 {} 占用，请等待其完成".format(resource_desc, old_pid))
    return False


def acquire_lock(resource_path: str, lock_prefix: str = "xhm_") -> str | None:
    """获取进程级锁文件，防止同一资源被多个进程同时占用。

    使用原子创建（O_CREAT|O_EXCL）避免 TOCTOU 竞态。

    Args:
        resource_path: 资源标识（如配置文件路径），用于生成锁文件名
        lock_prefix: 锁名前缀，用于区分不同业务场景（避免名称冲突）

    Returns:
        锁文件路径，获取失败返回 None。
    """
    lock_dir = get_lock_dir()
    try:
        ensure_dir(lock_dir)
    except OSError as exc:
        safe_print("[!] 无法创建锁目录 {}: {}".format(lock_dir, exc))
        return None

    # 属主校验（评审 M6）：目录非当前用户所有则拒绝，防止 /tmp 预创建劫持
    if not _lock_dir_owned_by_user(lock_dir):
        safe_print(
            "[!] 锁目录 {} 属主非当前用户，拒绝使用"
            "（请清理目录或配置 framework.yaml temp.lock_dir）".format(lock_dir)
        )
        return None

    # 锁名 = 前缀 + 文件名 + 绝对路径哈希（评审 P2-11）：
    # 只用 basename 时，不同目录的同名配置文件（如各模块的 config.json）
    # 会互相排斥，导致本可并行的任务被判「正在被占用」。
    absolute_path = os.path.abspath(resource_path)
    digest = hashlib.sha1(  # nosec B324 # 锁键派生，非安全用途
        os.path.realpath(absolute_path).encode("utf-8", "replace")
    ).hexdigest()[:12]
    resource_name = sanitize_lock_name(os.path.basename(absolute_path))
    lock_file = os.path.join(lock_dir, "{}{}_{}.lock".format(lock_prefix, resource_name, digest))

    # 检查残留锁 + 原子接管 + O_EXCL 创建。
    # OCR 批次七：接管（rename）成功与创建之间存在窗口，另一进程可能同时
    # 通过检查；O_EXCL 建锁失败（FileExistsError）说明对方抢先，重走检查。
    # 最多 3 轮，仍失败则保守放弃——宁可拿不到锁也不能破坏互斥。
    for _attempt in range(3):
        if os.path.exists(lock_file) and not _handle_existing_lock(lock_file, resource_path):
            return None

        try:
            fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue  # 另一进程抢先把锁建好，重新检查
        except OSError as exc:
            safe_print("[!] 无法创建锁文件: {}".format(exc))
            return None
        try:
            os.write(fd, _lock_payload().encode("ascii"))
        except OSError as exc:
            # OCR：写入失败（ENOSPC/EIO）时返回 None，但刚创建的空/半截
            # 锁文件必须删掉——否则后续进程都要先按损坏锁接管才能继续。
            # 此刻文件必然是本进程的（O_EXCL 刚创建），可直接清理。
            os.close(fd)
            with contextlib.suppress(OSError):
                os.remove(lock_file)
            safe_print("[!] 锁内容写入失败，已回滚: {}".format(exc))
            return None
        os.close(fd)

        # OCR 批次二十八：同一锁路径只注册一次 shutdown 回调
        if lock_file not in _atexit_registered:
            callback = lambda: release_lock(lock_file)  # noqa: E731
            atexit.register(callback)
            _atexit_registered[lock_file] = callback
        return lock_file

    safe_print("[!] 锁竞争激烈，多次接管失败，放弃获取（资源: {}）".format(resource_path))
    return None


def release_lock(lock_file: str) -> None:
    """释放锁文件。

    OCR：纯按路径删除有误删风险——陈旧锁接管路径存在后，另一进程可能
    已合法重建同路径锁；本进程随后的 atexit/显式释放会把**别人的锁**
    删掉，放行第三个进程并发。删除前校验内容仍是本进程的 PID+启动时间。
    """
    try:
        if os.path.exists(lock_file):
            try:
                with open(lock_file, "r", encoding="utf-8", errors="replace") as f:
                    data = json.loads(f.read())
                # OCR：解析结果不一定是对象——旧版裸 PID 锁（如 ``1234``）、外部
                # 工具/截断写成的 JSON 数组、字符串或 null 都能被 json.loads 接受，
                # 随后的 data.get 会抛 AttributeError。release_lock 是在调用方的
                # finally/atexit 里执行的，异常会覆盖真实业务异常并污染进程退出，
                # 故这里必须把非对象内容当作"不是本进程的锁"处理。
                # 取舍：非对象锁一律静默放弃（不删除、不接管）。旧格式裸 PID 锁
                # 可能仍属于存活的其他进程，无法用 pid+start 校验归属，删除或
                # 接管都有误删活锁、破坏互斥的风险，宁可留下由 acquire_lock 的
                # 陈旧锁逻辑处理。
                if not isinstance(data, dict):
                    return
                mine = data.get("pid") == os.getpid() and data.get("start") == _proc_starttime(
                    os.getpid()
                )
            except (ValueError, TypeError, AttributeError, OSError):
                mine = False
            if not mine:
                return
            # OCR 批次二十八：锁确认仍归属本进程，先注销 shutdown 回调再删除，
            # 防止回调集合无限累积（成功路径与文件已消失路径都注销）。
            callback = _atexit_registered.pop(lock_file, None)
            if callback is not None:
                atexit.unregister(callback)
            with contextlib.suppress(OSError):
                os.remove(lock_file)
    except OSError:
        pass
