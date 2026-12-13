#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核心工具函数库：命令执行、编码回退、并行与异常辅助。"""

from __future__ import annotations

import atexit
import contextlib
import datetime
import os
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterable, Sequence

"""
utils.py - 运维与日志工具通用库
提供文件操作、命令执行、SSH/SCP通信、Ansible配置解析及并行同步分发等功能。
"""


# --- 异常体系：从 exceptions.py 导入 ---
# 本模块是兼容门面，下列名字供 `from common.utils import X` 使用，并统一
# 登记在文件末尾的 `__all__`；不得当作「未使用导入」删除（ruff --fix 曾
# 误删导致全仓 ImportError）。
from common.exceptions import (  # noqa: E402  门面再导出，勿删
    AnsibleInventoryError,
    ConfigError,
    ConfigParseError,
    FileOperationError,
    MySQLQueryError,
    NetworkError,
    RemoteError,
    SCPTransferError,
    SqlError,
    SSHCommandError,
    SSHConnectionError,
    ValidationError,
    XhmError,
)


def safe_main(func: Callable[..., Any]) -> Callable[..., Any]:
    """统一入口装饰器：捕获异常并格式化输出，设置退出码。

    装饰 ``def main():`` 后，异常处理自动生效：
    - ``XhmError``    → 打印业务错误，exit(2)
    - ``KeyboardInterrupt`` → 打印中断提示，exit(130)
    - ``Exception``   → 打印未知异常，exit(1)

    用法::

        @safe_main
        def main():
            ...

        if __name__ == "__main__":
            main()
    """
    import functools

    from common.exit_codes import EXIT_CONFIG, EXIT_INTERRUPTED, EXIT_RUNTIME

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> None:
        """wrapper"""
        try:
            func(*args, **kwargs)
        except KeyboardInterrupt:
            safe_print("\n[!] 用户中断，已退出。")
            sys.exit(EXIT_INTERRUPTED)
        except XhmError as e:
            safe_print("[!] 业务错误: {}".format(e))
            sys.exit(EXIT_CONFIG)
        # 顶层 CLI 边界：未知异常统一转成退出码，不能把 traceback 抛给用户。
        except Exception as e:
            safe_print("[!] 未知异常: {}".format(e))
            sys.exit(EXIT_RUNTIME)

    return wrapper


# --- 常量与配置：从 inventory_utils 导入（门面再导出，同上不得删除）---
from common.inventory_utils import (  # noqa: E402  门面再导出，勿删
    ANSIBLE_ALL_GROUP_VARS_FILE,
    ANSIBLE_GROUP_VARS_DIR,
    ANSIBLE_HOST_VARS_DIR,
    ANSIBLE_INVENTORY_BASE,
    ANSIBLE_INVENTORY_FILE,
    ANSIBLE_JAR_GROUP_VARS_FILE,
    ANSIBLE_LOG_GROUP_VARS_FILE,
    DEFAULT_SUBNET,
    DEFAULT_TEXT_ENCODINGS,
    DEFAULT_USER,
)


def _debug(msg: str) -> None:
    """打印调试信息"""
    safe_print(msg)


def ensure_dir(path: str) -> None:
    """确保目录存在，若不存在则递归创建"""
    if path and not os.path.exists(path):
        os.makedirs(path, exist_ok=True)


# --- 文本处理：从 text.py 导入（保持向后兼容）---
from common.text import (  # noqa: E402  门面再导出，勿删
    decode_bytes,
    open_file_with_encoding,
    read_text_auto,
)

# 日志文件句柄缓存（评审 P2-7）：原实现每次 safe_print 都 open/write/close，
# 高频输出时每行 3 次 syscall。改为复用同一句柄；路径变更时自动切换。
#
# 评审 P3-⑧：句柄常开后，外部 logrotate 把文件改名重建，写入仍落在旧 inode 上，
# 新日志文件不再增长。这里按固定间隔 stat 一次比较 (st_dev, st_ino)，
# 发现被替换/删除就重开——间隔 2s，比每行 stat 便宜，又能保证轮转后及时切换。
_log_file_handle: Any | None = None
_log_file_path: str | None = None
_log_file_ident: tuple[int, int] | None = None
_log_file_checked: float = 0.0
_LOG_REOPEN_INTERVAL = 2.0
_log_file_lock = threading.Lock()


def _close_log_file_locked() -> None:
    """关闭并清空缓存的日志文件句柄；调用方必须已持有 ``_log_file_lock``。

    ``_log_file_lock`` 是不可重入的 ``threading.Lock``，因此**不能**在持锁
    路径中调用会再次加锁的 ``_close_log_file()``——那会在日志写入失败时自
    死锁。``_append_log_line`` 的异常分支只能调用本函数。
    """
    global _log_file_handle, _log_file_path, _log_file_ident, _log_file_checked
    if _log_file_handle is not None:
        with contextlib.suppress(OSError):
            _log_file_handle.close()
    _log_file_handle = None
    _log_file_path = None
    _log_file_ident = None
    _log_file_checked = 0.0


def _close_log_file() -> None:
    """关闭缓存的日志文件句柄（进程退出时由 atexit 调用）。"""
    with _log_file_lock:
        _close_log_file_locked()


def _log_file_rotated(log_file: str) -> bool:
    """判断日志文件是否已被 logrotate 替换/删除（走缓存句柄前调用）。"""
    try:
        stat = os.stat(log_file)
    except OSError:
        return True
    return (stat.st_dev, stat.st_ino) != _log_file_ident


def _append_log_line(text: str, log_file: str) -> None:
    """把一行文本追加到日志文件（句柄复用，0o600，失败不影响主流程）。"""
    global _log_file_handle, _log_file_path, _log_file_ident, _log_file_checked
    with _log_file_lock:
        try:
            now = time.monotonic()
            need_reopen = _log_file_handle is None or _log_file_path != log_file
            if not need_reopen and (now - _log_file_checked) >= _LOG_REOPEN_INTERVAL:
                # 定期确认路径仍指向同一 inode（防 logrotate 后写旧文件）
                _log_file_checked = now
                if _log_file_rotated(log_file):
                    need_reopen = True
            if need_reopen:
                if _log_file_handle is not None:
                    with contextlib.suppress(OSError):
                        _log_file_handle.close()
                    _log_file_handle = None
                log_dir = os.path.dirname(log_file)
                if log_dir:
                    os.makedirs(log_dir, exist_ok=True)
                # 0o600 仅在创建时生效，与旧实现权限口径一致
                fd = os.open(log_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                _log_file_handle = os.fdopen(
                    fd, "a", encoding="utf-8", errors="replace", newline="\n"
                )
                _log_file_path = log_file
                stat = os.fstat(fd)
                _log_file_ident = (stat.st_dev, stat.st_ino)
                _log_file_checked = now
            handle = _log_file_handle
            if handle is None:  # pragma: no cover - need_reopen 分支已保证打开
                return
            handle.write(text + "\n")
            # 保持「tail -f 实时可见」，只 flush 不再重开文件
            handle.flush()
        except (OSError, ValueError):
            # OCR：句柄已失效（fd 被关闭 → ValueError、磁盘满/只读 → 持续
            # OSError）时保留缓存会让 need_reopen 恒为 False——此后进程
            # 生命周期内所有日志静默丢弃。清缓存让下次调用重新 open。
            # 此处仍持有 _log_file_lock，必须走不加锁的内部版本，否则自死锁。
            _close_log_file_locked()


atexit.register(_close_log_file)


def safe_print(message: Any = "") -> None:
    """安全打印函数，防止在不同终端环境下因编码问题导致 UnicodeEncodeError。

    若设置环境变量 XHM_LOG_FILE，则同步写入日志文件（权限 0o600，防止未授权访问）。
    日志句柄在进程内复用，避免每次输出都开关文件（评审 P2-7）。
    """
    text = message if isinstance(message, str) else str(message)
    try:
        print(text)
    except UnicodeEncodeError:
        encoding = sys.stdout.encoding or "utf-8"
        print(text.encode(encoding, errors="replace").decode(encoding, errors="replace"))
    # 同步写入日志文件（如果配置了 XHM_LOG_FILE）
    log_file = os.environ.get("XHM_LOG_FILE")
    if log_file:
        _append_log_line(text, log_file)


# --- 信号处理：子进程清理机制 ---
# 全局活跃子进程集合，用于 SIGINT/SIGTERM 时清理
_active_procs: set[subprocess.Popen[Any]] = set()
_active_procs_lock = threading.Lock()


def register_proc(proc: subprocess.Popen[Any]) -> None:
    """注册活跃子进程，便于信号到来时统一清理。

    用法::

        proc = subprocess.Popen(...)
        register_proc(proc)
        try:
            ...
        finally:
            unregister_proc(proc)
    """
    with _active_procs_lock:
        _active_procs.add(proc)


def unregister_proc(proc: subprocess.Popen[Any]) -> None:
    """注销子进程（正常结束时调用）"""
    with _active_procs_lock:
        _active_procs.discard(proc)


def cleanup_active_procs() -> None:
    """清理所有活跃子进程（SIGINT/SIGTERM 时调用）"""
    with _active_procs_lock:
        procs = list(_active_procs)
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    # OCR：kill 后必须 wait 收尸，否则子进程成僵尸直到 GC
                    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                        proc.wait(timeout=3)
            # 清理阶段 best-effort：单个子进程清理失败不能阻断其余进程清理。
            except Exception as exc:
                # OCR：全吞会让清理失效完全不可见，至少留痕
                safe_print("[!] 子进程清理失败: {}".format(exc))


def install_signal_handlers() -> None:
    """安装 SIGINT/SIGTERM 信号处理器，确保中断时清理子进程并优雅退出。

    用法（在 main 函数入口调用一次）::

        install_signal_handlers()
    """

    def _handler(signum: int, frame: Any) -> None:
        """handler

        Args:
            signum (Any): signum 参数
            frame (Any): frame 参数
        """
        safe_print("\n[!] 收到中断信号，正在清理子进程...")
        cleanup_active_procs()
        sys.exit(130)

    import signal

    # 非主线程无法注册信号：吞掉即可，不阻断主流程
    with contextlib.suppress(ValueError, OSError):
        signal.signal(signal.SIGINT, _handler)
        signal.signal(signal.SIGTERM, _handler)


def _output_encoding() -> str:
    """业务输出文件的默认写入编码（配置 logging.output_encoding，缺省 gbk）。

    生产终端与下游系统都是 GBK，输出文件写 UTF-8 会让 cat / 导入直接乱码。
    需要 UTF-8 时设 ``XHM_OUTPUT_ENCODING=utf-8`` 或改 framework.yaml。
    """
    try:
        from common.settings import get_output_encoding

        return get_output_encoding()
    except (ImportError, XhmError):  # 配置层未就绪时退回 GBK，避免写文件直接失败
        return "gbk"


def write_text(path: str, content: str, encoding: str | None = None, append: bool = False) -> None:
    """将字符串写入文件，支持追加模式

    ``encoding`` 缺省取业务输出编码（framework.yaml 的 logging.output_encoding，
    默认 gbk），需要 UTF-8 的调用方显式传 ``encoding="utf-8"``。

    newline="\\n" 强制 LF 行尾：文本模式默认会把 \\n 转成平台换行符，
    导致 Windows 本地生成的报表是 CRLF、生产 Linux 是 LF，下游按行解析时
    末段残留 \\r。此处统一为 LF，保证两端字节一致。
    """
    ensure_dir(os.path.dirname(path))
    mode = "a" if append else "w"
    with open(path, mode, encoding=encoding or _output_encoding(), newline="\n") as f:
        f.write(content)


def atomic_write_lines(path: str, lines: Sequence[str], encoding: str | None = None) -> None:
    """原子写文件（临时文件 + ``os.replace``），编码规则同 write_text。

    覆盖式写入时，读者可能读到「已截断但未写完」的半截文件（评审 P3-⑨：
    alert 并发扫描结果文件会解析失败、漏判规则）。这里先写同目录临时文件
    再原子替换，读者要么看到旧文件、要么看到完整新文件。

    Args:
        path: 目标文件
        lines: 待写入的行（调用方保证每行自带换行）
        encoding: 编码，缺省取业务输出编码
    """
    import tempfile

    target_dir = os.path.dirname(os.path.abspath(path))
    ensure_dir(target_dir)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_atomic_", dir=target_dir)
    # OCR 批次二十六：mkstemp 固定以 0o600 建临时文件，os.replace 会把这个
    # 权限带到目标文件——与 write_text（遵循 umask，通常 0o644）
    # 不一致，跨账号消费方会突然读不了。覆盖已有文件时沿用其权限，新建时
    # 按 0o644；失败不影响写入流程。
    with contextlib.suppress(OSError):
        os.chmod(
            tmp_path,
            os.stat(path).st_mode & 0o777 if os.path.exists(path) else 0o644,
        )
    try:
        with os.fdopen(fd, "w", encoding=encoding or _output_encoding(), newline="\n") as handle:
            handle.write("".join(lines))
            handle.flush()
            os.fsync(handle.fileno())
        # Windows 上目标文件被读者打开时 replace 会短暂抛 PermissionError，
        # 重试几次即可（Linux 的 rename 不受影响）
        last_error: OSError | None = None
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError as exc:
                last_error = exc
                time.sleep(0.05 * (attempt + 1))
        # 循环内至少重试一次；能走到这里 last_error 必已赋值。
        raise last_error  # type: ignore[misc]
    # 保留 BaseException（原子写清理边界，不得收窄为 Exception）：Ctrl-C
    # （KeyboardInterrupt）或进程退出（SystemExit）发生在写盘/rename 阶段时，
    # 也必须删掉临时文件，否则残留 .tmp_atomic_*。捕获后原样 raise，
    # KeyboardInterrupt 不会被吞掉，Ctrl-C 仍能正常退出。
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def format_timestamp(fmt: str = "%Y%m%d%H%M", dt: datetime.datetime | None = None) -> str:
    """格式化时间戳，默认为 YYYYMMDDHHmm"""
    base = dt or datetime.datetime.now()
    return base.strftime(fmt)


def _reject_shell_with_sequence(cmd: Iterable[str] | str, shell: bool) -> None:
    """OCR：cmd 为序列且 shell=True 时，POSIX 只执行 cmd[0]、其余元素
    变成 $0/$1...（如 (["cp", src, dst], shell=True) 实际跑裸 cp）。
    直接拒绝这种组合，避免静默丢参数。
    """
    if shell and not isinstance(cmd, str):
        raise ValueError("shell=True 只接受字符串命令；序列命令请去掉 shell=True")


def run_command(
    cmd: Iterable[str] | str,
    *,
    shell: bool = False,
    timeout: int = 30,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    stdin_data: str | bytes | None = None,
) -> tuple[bool, str, str]:
    """
    在本地执行系统命令
    :return: (是否成功, 标准输出, 标准错误)

    stdin_data: 需要写入子进程 stdin 的内容（评审 L8：用于把口令等敏感
    数据经管道传递，避免出现在 argv/ps 里）。
    """
    _reject_shell_with_sequence(cmd, shell)
    cmd_arg = list(cmd) if not isinstance(cmd, str) else cmd
    payload = stdin_data.encode("utf-8") if isinstance(stdin_data, str) else stdin_data
    try:
        p = subprocess.run(
            cmd_arg,
            shell=shell,  # nosec B602 # shell 默认 False；序列命令 + True 已被 _reject_shell_with_sequence 拒绝
            capture_output=True,
            text=False,
            timeout=timeout,
            cwd=cwd,
            env=env,
            input=payload,
            check=False,
        )
    except (OSError, ValueError, TypeError, LookupError, subprocess.SubprocessError) as exc:
        return False, "", str(exc)

    out = decode_bytes(p.stdout or b"").strip()
    err = decode_bytes(p.stderr or b"").strip()
    return p.returncode == 0, out, err


def run_command_rc(
    cmd: Iterable[str] | str,
    *,
    shell: bool = False,
    timeout: int = 30,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    stdin_data: str | bytes | None = None,
) -> tuple[int, str, str]:
    """执行系统命令并**透传真实退出码**。

    与 :func:`run_command` 的区别只在返回值：``run_command`` 把一切非零压成
    ``False``，调用方无法区分「任务失败(2)」「主机不可达(3)」「剧本语法错(4)」；
    这里原样返回 ``returncode``，供 ansible 等需要区分失败原因的场景使用。

    Args:
        cmd: 命令（列表形式优先，避免 shell 解析）
        shell: 是否经 shell 执行（默认 False）
        timeout: 超时秒数
        cwd: 工作目录
        env: 环境变量
        stdin_data: 写入子进程 stdin 的内容（口令等敏感数据经管道传递）

    Returns:
        ``(exit_code, stdout, stderr)``；进程无法启动（二进制不存在等）时
        ``exit_code`` 为 ``-1``，便于与命令自身的非零退出区分。
    """
    _reject_shell_with_sequence(cmd, shell)
    cmd_arg = list(cmd) if not isinstance(cmd, str) else cmd
    payload = stdin_data.encode("utf-8") if isinstance(stdin_data, str) else stdin_data
    try:
        p = subprocess.run(
            cmd_arg,
            shell=shell,  # nosec B602 # shell 默认 False；序列命令 + True 已被 _reject_shell_with_sequence 拒绝
            capture_output=True,
            text=False,
            timeout=timeout,
            cwd=cwd,
            env=env,
            input=payload,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        # OCR：超时与"进程根本没起来"（二进制缺失/cwd/env 错）此前同返
        # -1，docstring 承诺 -1=无法启动；用 124（与 GNU timeout 一致）
        # 区分，并尽力带回已产生的输出
        out = decode_bytes(getattr(exc, "stdout", None) or b"").strip()
        err = decode_bytes(getattr(exc, "stderr", None) or b"").strip()
        return 124, out, err or "命令超时（{}s）".format(timeout)
    except (OSError, ValueError, TypeError, LookupError, subprocess.SubprocessError) as exc:
        return -1, "", str(exc)

    out = decode_bytes(p.stdout or b"").strip()
    err = decode_bytes(p.stderr or b"").strip()
    return p.returncode, out, err


def run_foreground_command(
    cmd: Iterable[str] | str,
    *,
    shell: bool = False,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    check: bool = False,
    timeout: int | None = None,
) -> int:
    """在前台执行命令（输出直接重定向到终端），返回退出码"""
    _reject_shell_with_sequence(cmd, shell)
    cmd_arg = list(cmd) if not isinstance(cmd, str) else cmd
    cp = subprocess.run(cmd_arg, shell=shell, cwd=cwd, env=env, check=False, timeout=timeout)  # nosec B602 # shell 默认 False；序列命令 + True 已被 _reject_shell_with_sequence 拒绝
    if check and cp.returncode != 0:
        raise RuntimeError("命令执行失败，returncode={}".format(cp.returncode))
    return int(cp.returncode)


def _emit_transcoded(raw: bytes, source_encoding: str) -> None:
    """把子进程输出的一行按**本进程终端编码**写出。

    UTF-8 字节直接落到 GBK 终端就是乱码，所以必须解码后重新编码；写
    ``sys.stdout.buffer`` 而不是 ``print``，是为了避开 print 的二次编码。
    被替换成 StringIO 等场景（测试）退化为文本写出。
    """
    target = getattr(sys.stdout, "encoding", None) or "gbk"
    text = raw.decode(source_encoding, errors="replace")
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(text.encode(target, errors="replace"))
        buffer.flush()
    else:
        sys.stdout.write(text)
        sys.stdout.flush()


def run_command_streaming(
    cmd: Sequence[str],
    *,
    env: dict[str, str] | None = None,
    source_encoding: str = "utf-8",
    timeout: int | None = None,
) -> int:
    """执行命令并把输出**实时**转成本进程终端编码后打印，返回退出码。

    为什么需要：ansible 在 ``LC_ALL=C.UTF-8`` 下输出的是 UTF-8 字节，而生产终端
    是 GBK。直接继承子进程 stdout 就会把 UTF-8 字节原样吐到 GBK 终端，中文全是
    乱码 —— 这正是旧 wrapper 里 ``| zm`` 那一步在干的事，框架路径此前没有。

    与 ``run_command`` 的区别：那个**整段捕获**再返回字符串（适合解析输出，例如
    check-files 读 marker），本函数**边跑边转码打印**（适合给人看执行过程），
    长输出不会全压在内存里。

    评审 L2：补 ``timeout`` 与子进程注册。原实现既没有超时（子进程挂死会永久
    阻塞调用方），也不进 ``_ACTIVE_PROCS``（Ctrl-C 后无法被 cleanup 回收，
    留下孤儿进程继续占着 SSH 连接）。

    Args:
        cmd: 命令参数列表（不走 shell，避免引号二次解析）
        env: 子进程环境变量
        source_encoding: 子进程输出编码（ansible 由 UTF-8 locale 决定）
        timeout: 超时秒数；None 表示不限制（保持旧行为）

    Returns:
        子进程退出码；启动失败返回 127，Ctrl-C 中断返回 130，超时返回 124
    """
    try:
        proc = subprocess.Popen(
            list(cmd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            shell=False,
        )
    except OSError as exc:
        sys.stderr.write("[!] 命令启动失败: {}\n".format(exc))
        return 127

    timer = None
    # 评审 P4：超时定时器与自然退出存在竞态——子进程已经退出、主线程刚拿到
    # 退出码但还没检查标记时，定时器恰好触发，会把成功的命令误判成超时（124）。
    # 两个线程都会读写状态，统一用锁保护；主线程 wait() 返回后先置 finished，
    # 定时器回调看到 finished 或 poll() 已能拿到退出码就放弃判超时。
    state_lock = threading.Lock()
    timed_out = False
    finished = False

    def _on_timeout() -> None:
        nonlocal timed_out
        with state_lock:
            if finished or proc.poll() is not None:
                return
            timed_out = True
        with contextlib.suppress(OSError):
            proc.kill()

    if timeout and timeout > 0:
        timer = threading.Timer(timeout, _on_timeout)
        timer.daemon = True
        timer.start()

    register_proc(proc)
    try:
        if proc.stdout is None:  # Popen(stdout=PIPE) 的不变量；-O 下 assert 会被剥离
            raise RuntimeError("子进程 stdout 管道缺失（run_command_streaming）")
        for raw_line in iter(proc.stdout.readline, b""):
            _emit_transcoded(raw_line, source_encoding)
        proc.stdout.close()
        rc = int(proc.wait())
        with state_lock:
            finished = True
            was_timeout = timed_out
        if timer is not None:
            timer.cancel()
        if was_timeout:
            sys.stderr.write("[!] 命令超时（{}s）已终止: {}\n".format(timeout, cmd[0]))
            return 124
        return rc
    except KeyboardInterrupt:
        proc.terminate()
        # OCR 批次二十六：中断路径原先 terminate 后立即返回——子进程若忽略
        # SIGTERM 会变僵尸/继续运行，且读取循环被放弃导致 proc.stdout 管道
        # fd 泄漏。给子进程有界宽限期，超时升级 kill，并关闭管道。
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        if proc.stdout is not None:
            with contextlib.suppress(Exception):
                proc.stdout.close()
        return 130
    finally:
        if timer is not None:
            timer.cancel()
        unregister_proc(proc)


# --- SSH/SCP 操作：从 ssh_utils 导入（保持向后兼容）---
from common.ssh_utils import (  # noqa: E402  门面再导出，勿删
    build_ssh_command,
    cmd_to_str,
    run_remote_command,
    run_scp_command,
    shell_quote,
)


def get_dynamic_parallel_count() -> int:
    """根据系统 CPU 核心数和负载动态计算推荐的并行并发数"""
    try:
        cpu_count = os.cpu_count() or 1
        load_1, _, _ = os.getloadavg()
        available = int(cpu_count - load_1)
        return max(1, min(available, 10))
    except (AttributeError, OSError):
        return 2


# --- 并行执行：从 parallel_utils 导入（保持向后兼容）---
# --- Re-exports from inventory_monitoring ---
from common.inventory_monitoring import (  # noqa: E402  门面再导出，勿删
    _check_host_active,
    available_env_services,
    available_process_matches,
    batch_probe_host,
    build_layered_service_config,
    check_remote_port,
    check_remote_process,
    detect_active_env_suffixes,
    env_group_suffix,
    format_compact_minute,
    get_companion_group,
    get_process_match,
    normalize_ports,
    parse_compact_datetime,
    process_match_args,
    register_env_service,
    register_process_match,
    validate_config,
)

# --- Re-exports from inventory_utils ---
from common.inventory_utils import (  # noqa: E402  门面再导出，勿删
    _build_legacy_from_raw,
    _load_hosts_ini,
    _load_inventory,
    _parse_group_header,
    _parse_host_entry,
    _yaml_load,
    clear_config_cache,
    discover_role_group_names,
    expand_target_hosts,
    get_monitoring_config,
    get_raw_inventory,
    is_valid_ip,
    load_ansible_aliases,
    parse_ips,
    set_inventory_base,
)
from common.parallel_utils import (  # noqa: E402  门面再导出，勿删
    cancel_all,
    dispatch_files,
    parallel_batch_execute,
    parallel_sync,
    reset_cancel,
)

# 显式声明门面公开面：mypy strict 的 no_implicit_reexport 只把 __all__ 里的
# 名字当作再导出，否则 `from common.utils import X` / `utils.X` 在 strict
# 模块里会报 attr-defined。这里只列本门面实际提供的名字，不含内部导入的
# typing / os / subprocess 等实现细节。
__all__ = [
    "ANSIBLE_ALL_GROUP_VARS_FILE",
    "ANSIBLE_GROUP_VARS_DIR",
    "ANSIBLE_HOST_VARS_DIR",
    "ANSIBLE_INVENTORY_BASE",
    "ANSIBLE_INVENTORY_FILE",
    "ANSIBLE_JAR_GROUP_VARS_FILE",
    "ANSIBLE_LOG_GROUP_VARS_FILE",
    "DEFAULT_SUBNET",
    "DEFAULT_TEXT_ENCODINGS",
    "DEFAULT_USER",
    "AnsibleInventoryError",
    "ConfigError",
    "ConfigParseError",
    "FileOperationError",
    "MySQLQueryError",
    "NetworkError",
    "RemoteError",
    "SCPTransferError",
    "SSHCommandError",
    "SSHConnectionError",
    "SqlError",
    "ValidationError",
    "XhmError",
    "_build_legacy_from_raw",
    "_check_host_active",
    "_debug",
    "_load_hosts_ini",
    "_load_inventory",
    "_parse_group_header",
    "_parse_host_entry",
    "_yaml_load",
    "atomic_write_lines",
    "available_env_services",
    "available_process_matches",
    "batch_probe_host",
    "build_layered_service_config",
    "build_ssh_command",
    "cancel_all",
    "check_remote_port",
    "check_remote_process",
    "cleanup_active_procs",
    "clear_config_cache",
    "cmd_to_str",
    "decode_bytes",
    "detect_active_env_suffixes",
    "discover_role_group_names",
    "dispatch_files",
    "ensure_dir",
    "env_group_suffix",
    "expand_target_hosts",
    "format_compact_minute",
    "format_timestamp",
    "get_companion_group",
    "get_dynamic_parallel_count",
    "get_monitoring_config",
    "get_process_match",
    "get_raw_inventory",
    "install_signal_handlers",
    "is_valid_ip",
    "load_ansible_aliases",
    "normalize_ports",
    "open_file_with_encoding",
    "parallel_batch_execute",
    "parallel_sync",
    "parse_compact_datetime",
    "parse_ips",
    "process_match_args",
    "read_text_auto",
    "register_env_service",
    "register_proc",
    "register_process_match",
    "reset_cancel",
    "run_command",
    "run_command_rc",
    "run_command_streaming",
    "run_foreground_command",
    "run_remote_command",
    "run_scp_command",
    "safe_main",
    "safe_print",
    "set_inventory_base",
    "shell_quote",
    "unregister_proc",
    "validate_config",
    "write_text",
]
