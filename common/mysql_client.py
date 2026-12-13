#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MySQL 流式执行模块：构建命令、启动子进程、双线程并发读取 stdout/stderr
流式写入输出文件（避免大结果集 OOM 与 stderr 死锁）。

[EXTENSION]: 底层流式函数可被其他数据源客户端复用（如 clickhouse_client）：
_start_proc, _stream_output_to_file, _finalize_mysql_proc, create_secure_tmp, _cleanup_on_exception
"""

from __future__ import annotations

import codecs
import contextlib
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, BinaryIO

from common.exceptions import ValidationError
from common.framework_config import get as get_config
from common.mysql_charset import _get_task_charset, _mysql_charset_to_codec
from common.text import decode_bytes
from common.utils import (
    ensure_dir,
    register_proc,
    safe_print,
    unregister_proc,
)

# 库名/表名合法字符：字母数字下划线美元符（MySQL 标识符子集）
_DB_IDENT_PATTERN = re.compile(r"^[A-Za-z0-9_$]+$")


def _safe_positional(value: Any, kind: str) -> str:
    """校验作为位置参数传给 mysql/mysqldump 的库名/表名（评审 P1-2）。

    位置参数若以 ``-`` 开头会被 mysql 客户端当作命令行选项解析，
    从而绕过 ``_DUMP_OPTION_DENYLIST``（如 ``--result-file=/etc/xxx``），
    因此在此统一拒绝非标识符与选项形态的值。

    Raises:
        ValidationError: 值以 '-' 开头或含非法字符
    """
    text = str(value)
    if text.startswith("-"):
        raise ValidationError("{} 不允许以 '-' 开头（会被当作命令行选项）: {}".format(kind, text))
    if not _DB_IDENT_PATTERN.fullmatch(text):
        # OCR 批次二十六：原来用 match，Python 正则的 $ 也匹配末尾换行之前，
        # "db\n" 能通过校验。改用 fullmatch 后仅允许字母/数字/下划线/$，
        # 不再把带换行的值传给 mysql 客户端。
        raise ValidationError("{} 含非法字符（仅允许字母/数字/下划线/$）: {}".format(kind, text))
    return text


# 模块级 DB 连接限流信号量，懒加载
_db_semaphore: threading.Semaphore | None = None
_db_semaphore_lock = threading.Lock()

# 无换行缓冲上限（评审 P2-8）：超过后先落盘，避免大字段把内存吃满
_MAX_PENDING_BYTES = 4 * 1024 * 1024

_mysql_cmd_cache: str | None = None
_mysqldump_cmd_cache: str | None = None


def create_secure_tmp(output_path: str) -> tuple[int, str]:
    """在输出目录内创建随机命名临时输出文件（0o600），防可预测路径攻击（评审 M6）。

    使用 tempfile.mkstemp 生成不可预测文件名并原子创建（0o600）；
    与最终输出文件同目录，保证后续 os.replace 原子落位（同一文件系统）。

    Args:
        output_path: 最终输出文件路径

    Returns:
        (已打开的文件描述符, 临时文件路径)

    Raises:
        OSError: 目录不可写或创建失败
    """
    output_dir = os.path.dirname(output_path) or "."
    fd, tmp_path = tempfile.mkstemp(
        prefix="{}.tmp_".format(os.path.basename(output_path)),
        dir=output_dir,
    )
    return fd, tmp_path


def get_mysql_cmd() -> str:
    """获取缓存的 mysql 命令路径，首次调用时从配置路径中查找可用客户端。"""
    global _mysql_cmd_cache
    if _mysql_cmd_cache is None:
        mysql_paths = get_config(
            "sql", "mysql_paths", ["/usr/local/mysql/bin/mysql", "/usr/bin/mysql", "mysql"]
        )
        for path in mysql_paths:
            if os.path.isabs(path) and os.path.exists(path):
                _mysql_cmd_cache = path
                break
            if not os.path.isabs(path) and shutil.which(path):
                _mysql_cmd_cache = shutil.which(path)
                break
        else:
            _mysql_cmd_cache = "mysql"
        safe_print("[i] 使用 MySQL 客户端: {}".format(_mysql_cmd_cache))
    return _mysql_cmd_cache


def get_mysqldump_cmd() -> str:
    """获取缓存的 mysqldump 命令路径，首次调用时从配置路径中查找可用客户端。"""
    global _mysqldump_cmd_cache
    if _mysqldump_cmd_cache is None:
        dump_paths = get_config(
            "sql",
            "mysqldump_paths",
            ["/usr/local/mysql/bin/mysqldump", "/usr/bin/mysqldump", "mysqldump"],
        )
        for path in dump_paths:
            if os.path.isabs(path) and os.path.exists(path):
                _mysqldump_cmd_cache = path
                break
            if not os.path.isabs(path) and shutil.which(path):
                _mysqldump_cmd_cache = shutil.which(path)
                break
        else:
            _mysqldump_cmd_cache = "mysqldump"
        safe_print("[i] 使用 mysqldump 客户端: {}".format(_mysqldump_cmd_cache))
    return _mysqldump_cmd_cache


# 硬拒绝选项（即使加入白名单配置也拒绝）：--result-file/--where 越界写文件；
# --execute/--tab 任意导出/执行；--user/--password/--defaults-file 凭据泄露/劫持
_DUMP_OPTION_DENYLIST = {
    "--result-file",
    "--where",
    "--execute",
    "--tab",
    "--defaults-file",
    "--plugin-dir",
    "--user",
    "--password",
}


def _validate_dump_options(task: dict[str, Any]) -> list[str]:
    """白名单校验 mysqldump 选项，返回合法选项列表（评审 M2）。

    只允许 ``sql.mysqldump_allowed_options`` 配置中列出的选项；
    硬拒绝集（--result-file/--where/--execute/--tab 等）即使被加入配置也拒绝；
    非法选项打印警告并忽略，不阻断执行。

    Args:
        task: 任务配置字典（可选 dump_options 字段）

    Returns:
        通过校验的选项列表
    """
    allowed = (
        get_config(
            "sql",
            "mysqldump_allowed_options",
            [
                "--single-transaction",
                "--no-tablespaces",
                "--routines",
                "--triggers",
                "--events",
                "--set-gtid-purged=OFF",
                "--skip-add-locks",
                "--skip-lock-tables",
            ],
        )
        or []
    )
    allowed_set = set(allowed)
    raw = task.get("dump_options", "--single-transaction --no-tablespaces")
    validated: list[str] = []
    for token in [] if not raw else raw.split():
        if not token.startswith("--"):
            safe_print("[!] 忽略非选项参数: {}".format(token))
            continue
        name = token.split("=", 1)[0]
        if name in _DUMP_OPTION_DENYLIST:
            safe_print("[!] 忽略被禁止的 mysqldump 选项: {}".format(token))
            continue
        if token not in allowed_set:
            safe_print("[!] mysqldump 选项不在白名单，已忽略: {}".format(token))
            continue
        validated.append(token)
    return validated


def build_mysqldump_cmd(task: dict[str, Any]) -> list[str]:
    """Build mysqldump command arguments."""
    charset = _get_task_charset(task)
    login_path = task.get("login_path") or get_config("sql", "default_login_path", "")
    database = task.get("database") or get_config("sql", "default_database", "")
    cmd = [get_mysqldump_cmd()]
    if login_path:
        cmd.append("--login-path={}".format(login_path))
    cmd.append("--default-character-set={}".format(charset))
    # dump_options 经白名单校验透传（评审 M2：防 --result-file/--where 越界写文件）
    cmd.extend(_validate_dump_options(task))
    if database:
        cmd.append(_safe_positional(database, "库名"))
    tables = task.get("tables", [])
    if tables:
        cmd.extend(_safe_positional(table, "表名") for table in tables)
    return cmd


def build_mysql_cmd(task: dict[str, Any], sql: str | None = None) -> list[str]:
    """Build mysql command arguments.

    Args:
        task: 任务配置字典（可选 charset 字段覆盖默认字符集）
        sql:  若提供则用 -e 传 SQL（兼容旧调用，仅用于纯 ASCII 元数据查询）；
              若为 None 则返回基础命令，SQL 通过 stdin 传入（推荐，无编码问题）。
    """
    charset = _get_task_charset(task)
    login_path = task.get("login_path") or get_config("sql", "default_login_path", "")
    database = task.get("database") or get_config("sql", "default_database", "")
    cmd = [get_mysql_cmd()]
    if login_path:
        cmd.append("--login-path={}".format(login_path))
    cmd.extend(
        [
            "--default-character-set={}".format(charset),
            "-N",
            "-B",
        ]
    )
    if sql is not None:
        cmd.extend(["-e", sql])
    if database:
        cmd.append(_safe_positional(database, "库名"))
    return cmd


def build_mysql_query_cmd(
    *,
    login_path: str | None = None,
    user: str = "",
    host: str = "",
    port: int | str = "",
    password: str = "",
    charset: str = "",
    sql: str | None = None,
    client: str = "mysql",
) -> list[str]:
    """构建一次性查询的 mysql 命令（login-path 或显式账号二选一）。

    供生产入口 ``modules/sql/queryAndUpdate_sql.py`` 与演练副本共用：两个
    入口只在「凭据来源」与「SQL 传递方式」上不同，其余 argv 顺序由本函数
    统一保证：

    - ``password`` 非空 → 显式凭据：``--default-character-set`` → ``-u/-h/-P``；
    - 否则 → ``--login-path``，``--default-character-set`` 紧随其后。

    ``--login-path`` / ``--default-character-set`` 这类影响选项文件处理的选项
    必须排在 ``-u/-h/-P`` 之前（MySQL BUG #70856/#94239），顺序写错会报
    ``unknown variable 'login-path=xxx'``。

    Args:
        login_path: ``--login-path`` 值；``None`` 表示不传（显式凭据模式下忽略）。
            传空字符串时仍拼出 ``--login-path=``，与入口原有行为一致。
        user: 显式凭据用户名（``password`` 非空时生效）
        host: 显式凭据主机
        port: 显式凭据端口
        password: 仅用于**选择**凭据模式；口令本身经 :func:`build_mysql_env`
            以 ``MYSQL_PWD`` 传给子进程，不进入 argv
        charset: ``--default-character-set`` 值；空字符串表示不传
        sql: 非 ``None`` 时用 ``-e`` 传入；``None`` 表示由调用方经 stdin 传 SQL
        client: mysql 客户端路径（默认直接调用 PATH 中的 ``mysql``）

    Returns:
        可直接交给 subprocess 的 argv 列表
    """
    cmd = [client]
    if password:
        if charset:
            cmd.append("--default-character-set={}".format(charset))
        cmd.extend(["-u", str(user), "-h", str(host), "-P", str(port)])
    else:
        if login_path is not None:
            cmd.append("--login-path={}".format(login_path))
        if charset:
            cmd.append("--default-character-set={}".format(charset))
    cmd.extend(["-N", "-s"])
    if sql is not None:
        cmd.extend(["-e", sql])
    return cmd


def build_mysql_env(password: str | None = None) -> dict[str, str]:
    """构造 mysql 子进程环境：口令经 ``MYSQL_PWD`` 传递，避免出现在 argv。

    ``--password=xxx`` 会出现在 ``ps``/``/proc/<pid>/cmdline``，本机任何用户
    都能读到；``MYSQL_PWD`` 只有同用户（或 root）可读。

    Args:
        password: 口令；空/``None`` 时**删除**继承的 ``MYSQL_PWD``，
            避免父进程环境里的旧口令被 mysql 客户端静默采用

    Returns:
        基于当前 ``os.environ`` 的新环境字典
    """
    env = dict(os.environ)
    if password:
        env["MYSQL_PWD"] = str(password)
    else:
        env.pop("MYSQL_PWD", None)
    return env


def get_db_semaphore(max_workers: int) -> threading.Semaphore:
    """获取 DB 连接限流信号量（懒加载，线程安全）。

    并发上限取 min(max_workers, sql.max_db_connections)。
    默认与 max_workers 相同（不额外限制），仅在配置更小值时生效。
    """
    global _db_semaphore
    if _db_semaphore is None:
        with _db_semaphore_lock:
            if _db_semaphore is None:
                configured = get_config("sql", "max_db_connections", None)
                limit = max_workers
                if configured is not None and configured > 0:
                    limit = min(max_workers, int(configured))
                _db_semaphore = threading.Semaphore(max(1, limit))
    return _db_semaphore


def _read_stream_to_bytes(stream: BinaryIO, buffer: dict[str, bytes], key: str) -> None:
    """在独立线程中读取完整字节流，写入 buffer[key]。

    用于并发读取子进程 stderr，防止 stderr 管道缓冲写满导致死锁
    （主线程在循环读 stdout 时，子进程可能因 stderr 缓冲满而阻塞写入）。
    """
    try:
        buffer[key] = stream.read()
    # 后台读线程边界：stderr 是 subprocess 管道，read() 只会抛 OSError
    # （含 BrokenPipeError）或 ValueError（流已被关闭）；读取失败降级为空 stderr，
    # 不把这两类预期异常抛进线程。其余异常属于编程错误，向上暴露而非静默吞掉。
    except (OSError, ValueError):
        buffer[key] = b""
    finally:
        with contextlib.suppress(OSError, ValueError):
            stream.close()


def _make_timeout_handler(proc: subprocess.Popen[bytes], timeout: int) -> threading.Timer | None:
    """创建子进程超时终止处理器。"""
    if not timeout or timeout <= 0:
        return None

    def _terminate_on_timeout() -> None:
        """terminate on timeout"""
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    return threading.Timer(timeout, _terminate_on_timeout)


def _start_proc(
    cmd: list[str],
    timeout: int,
    stdin_data: bytes | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[
    subprocess.Popen[bytes],
    threading.Timer | None,
    threading.Thread,
    dict[str, bytes],
]:
    """启动子进程，返回 (proc, timer, stderr_thread, stderr_buffer)。

    严格控制子进程环境变量，仅保留 PATH 和 HOME（mysql --login-path 依赖 ~/.mylogin.cnf）。
    extra_env 接受额外的环境变量键值对（用于传递密码等敏感信息，避免命令行泄露）。
    timeout=0 表示永不超时，不启动超时计时器。
    stdin_data 不为 None 时，将其写入子进程 stdin 后关闭（用于管道传 SQL，避免命令行编码问题）。
    """
    child_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
    }
    if extra_env:
        child_env.update(extra_env)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.PIPE if stdin_data is not None else None,
        text=False,
        env=child_env,
    )
    register_proc(proc)

    # 评审 P1-7：先启动超时计时器，再写 stdin。
    # 若先写 stdin，DB 连接不可达时子进程不读管道，父线程阻塞在 write，
    # 而计时器尚未生效，配置的 timeout 形同虚设（信号量槽位被长期占用）。
    timer = _make_timeout_handler(proc, timeout)
    if timer:
        timer.start()

    # OCR 批次四：stderr 读取线程必须早于 stdin 写入启动。
    # 大 SQL（超过管道容量 64KB）写 stdin 时，若子进程先往 stderr 输出
    # （解析报错、连接告警），stderr 管道填满后子进程阻塞、不再读 stdin，
    # 父进程又阻塞在 write —— 双向死锁；timeout=0 时连计时器都没有，永久挂死。
    stderr_buffer: dict[str, bytes] = {}
    stderr_thread = threading.Thread(
        target=_read_stream_to_bytes,
        args=(proc.stderr, stderr_buffer, "data"),
        daemon=True,
    )
    stderr_thread.start()

    if stdin_data is not None and proc.stdin is not None:
        try:
            proc.stdin.write(stdin_data)
            proc.stdin.close()
        except (OSError, ValueError):
            pass

    return proc, timer, stderr_thread, stderr_buffer


def _detect_stream_codec(data: bytes) -> str:
    """探测字节流编码（取头部样本，避免尾部被截断的多字节字符干扰）。

    Args:
        data: 待探测的字节（通常是一段超长单行的前缀）

    Returns:
        可解码的编码名，全部失败时回退 latin-1（永不抛错）
    """
    sample = data[: 64 * 1024]
    # OCR 批次四：用增量解码器（final=False）容忍尾部半个多字节字符。
    # 直接 decode 时 64KB 截断若正好切在 UTF-8 中文字符中间会失败，回退到
    # gbk；而 UTF-8 中文字节序列又常能被 GBK 成功解码，于是被误判成 gbk，
    # 后续按 errors="replace" 写出大片乱码。
    for enc in ("utf-8", "gbk", "gb18030", "latin-1"):
        try:
            codecs.getincrementaldecoder(enc)().decode(sample, final=False)
            return enc
        except UnicodeDecodeError:
            continue
    return "latin-1"


def _emit_stream_progress(label: str, rows: int, now_ts: float, start_time: float) -> None:
    """打印一次流式处理进度日志（已处理行数 + 耗时）。"""
    safe_print("[i] {} 进行中: 已处理 {} 行，耗时 {:.0f}s".format(label, rows, now_ts - start_time))


def _finalize_overflow_line(
    lines: list[bytes],
    overflow_decoder: Any,
    out_f: BinaryIO,
    separator: str,
) -> list[bytes]:
    """用增量解码器收尾一条超长行，写出后返回剩余行。

    解码器里可能压着半个多字节字符（``getstate()[0]``），必须与行首拼回
    同一次 ``final=True`` 解码，避免同一物理行前后段按不同编码拼接。
    """
    held = b""
    try:
        held = overflow_decoder.getstate()[0]
    except (AttributeError, ValueError):
        held = b""
    first_text = overflow_decoder.decode(held + lines[0], final=True)
    out_f.write((first_text.replace("\t", separator) + "\n").encode("utf-8"))
    return lines[1:]


def _consume_stream_lines(
    lines: list[bytes],
    overflow_decoder: Any | None,
    out_f: BinaryIO,
    separator: str,
) -> int:
    """写出已按换行切好的完整行，返回写出的行数。

    若上一块遗留了超长行的增量解码器，先用它收尾第一行（见
    :func:`_finalize_overflow_line`），其余行各自独立解码。
    """
    written = 0
    if lines and overflow_decoder is not None:
        # OCR 批次二十六：超长行终于换行。原实现把解码器里压着的"半个
        # 字符"字节（held）拼回 lines[0] 后，整行尾部又交给 decode_bytes
        # 重新独立探测编码——同一物理行可能出现「前半段按 A 编码、尾部
        # 按 B 编码」的拼接乱码（如头部 utf-8、尾部 gbk）。改用同一个
        # 解码器收尾整行（final=True），再重置解码器，避免二次探测。
        lines = _finalize_overflow_line(lines, overflow_decoder, out_f, separator)
        written += 1
    for line_bytes in lines:
        line = decode_bytes(line_bytes)
        out_f.write((line.replace("\t", separator) + "\n").encode("utf-8"))
        written += 1
    return written


def _finalize_stream_tail(
    pending: bytes,
    overflow_decoder: Any | None,
    out_f: BinaryIO,
    separator: str,
) -> None:
    """写出流末尾不带换行符的最后一块（不追加换行）。"""
    if overflow_decoder is not None:
        # 该行前半段已由增量解码器写出，尾部必须用同一个解码器收尾
        tail = overflow_decoder.decode(pending, final=True)
    else:
        tail = decode_bytes(pending)
    out_f.write(tail.replace("\t", separator).encode("utf-8"))


def _stream_output_to_file(
    proc: subprocess.Popen[bytes], out_f: BinaryIO, separator: str, label: str
) -> int:
    """流式读取 proc.stdout 并写入 out_f，返回写入行数。

    按块读取字节流，按行分隔后做分隔符替换，长查询时定期打印进度日志。

    内存上限（评审 P2-8）：若某个"行"迟迟没有换行符（大 TEXT/BLOB 字段），
    ``pending`` 会无界增长。超过 ``_MAX_PENDING_BYTES`` 时改用**增量解码器**
    把已完整解码的字符先行落盘，未解码完的半个多字节字符留在解码器内部，
    因此不会出现跨块截断导致的乱码。
    """
    rows = 0
    progress_interval = 10  # 秒
    last_progress_time = time.time()
    start_time = last_progress_time
    pending = b""
    overflow_decoder: Any | None = None

    def _flush_overflow() -> None:
        """把超长行的前半段落盘（增量解码，保留不完整字符）。"""
        nonlocal overflow_decoder, pending
        if overflow_decoder is None:
            overflow_decoder = codecs.getincrementaldecoder(_detect_stream_codec(pending))(
                errors="replace"
            )
        text = overflow_decoder.decode(pending, final=False)
        pending = b""
        if text:
            out_f.write(text.replace("\t", separator).encode("utf-8"))

    if proc.stdout is None:  # Popen(stdout=PIPE) 的不变量；-O 下 assert 会被剥离
        raise RuntimeError("mysql 子进程 stdout 管道缺失（_stream_output_to_file）")
    while True:
        chunk = proc.stdout.read(65536)
        if not chunk:
            break
        pending += chunk
        if b"\n" not in pending:
            # 整块都没有换行：超阈值就先落盘，避免缓冲区无界增长
            if len(pending) >= _MAX_PENDING_BYTES:
                _flush_overflow()
            now_ts = time.time()
            if now_ts - last_progress_time >= progress_interval:
                _emit_stream_progress(label, rows, now_ts, start_time)
                last_progress_time = now_ts
            continue
        # 按换行切分，最后一块可能不完整，留到下次
        lines = pending.split(b"\n")
        pending = lines.pop()
        rows += _consume_stream_lines(lines, overflow_decoder, out_f, separator)
        # 行已结束，增量解码器状态作废（残余字节属于该行的尾部，已随 lines 写出）
        overflow_decoder = None
        # 进度日志：距离上次打印超过间隔则输出
        now_ts = time.time()
        if now_ts - last_progress_time >= progress_interval:
            _emit_stream_progress(label, rows, now_ts, start_time)
            last_progress_time = now_ts
    # 处理最后一块（不带换行的尾部）
    if pending or overflow_decoder is not None:
        _finalize_stream_tail(pending, overflow_decoder, out_f, separator)
        rows += 1
    return rows


def _stream_raw_to_file(proc: subprocess.Popen[bytes], out_f: BinaryIO, label: str) -> int:
    """流式读取 proc.stdout 并原始写入 out_f（不做转换），返回写入行数。"""
    rows = 0
    progress_interval = 10
    last_progress_time = time.time()
    start_time = last_progress_time
    if proc.stdout is None:  # Popen(stdout=PIPE) 的不变量；-O 下 assert 会被剥离
        raise RuntimeError("mysql 子进程 stdout 管道缺失（_stream_raw_to_file）")
    while True:
        chunk = proc.stdout.read(65536)
        if not chunk:
            break
        out_f.write(chunk)
        rows += chunk.count(b"\n")
        now_ts = time.time()
        if now_ts - last_progress_time >= progress_interval:
            elapsed = now_ts - start_time
            safe_print("[i] {} 进行中: 已写入 {} 行，耗时 {:.0f}s".format(label, rows, elapsed))
            last_progress_time = now_ts
    return rows


# 收尾阶段等待子进程退出的兜底秒数。此处超时计时器已被取消，
# 若子进程卡在 DB 锁或已关闭管道上，无超时的 wait 会让工作线程永久挂死。
_FINALIZE_WAIT_SECONDS = 30


def _finalize_mysql_proc(
    proc: subprocess.Popen[bytes],
    timer: threading.Timer | None,
    stderr_thread: threading.Thread,
    stderr_buffer: dict[str, bytes],
) -> tuple[int, str]:
    """收尾：取消计时器、关闭 stdout、等待 stderr 线程、注销子进程。

    Returns:
        (returncode, stderr_text)
    """
    if timer is not None:
        timer.cancel()
    if proc.stdout:
        proc.stdout.close()
    # 等待 stderr 读取线程结束，确保拿到完整错误信息
    stderr_thread.join(timeout=10)
    stderr_bytes = stderr_buffer.get("data", b"")
    # OCR 批次四：wait 必须带兜底超时。本函数也会从异常路径进入（stdout 写入
    # 失败等），此时计时器已取消，子进程若因等待 DB 锁/管道异常而不退出，
    # 无超时的 wait 会永久挂死工作线程，配置的 timeout 形同虚设。
    try:
        proc.wait(timeout=_FINALIZE_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(Exception):
            proc.kill()
        proc.wait()
    unregister_proc(proc)
    stderr_text = decode_bytes(stderr_bytes).strip()
    return proc.returncode, stderr_text


def _remove_tmp_file(tmp_path: str) -> None:
    """尽力删除临时文件，忽略不存在/权限错误。"""
    try:
        if tmp_path:
            os.remove(tmp_path)
    except OSError:
        pass


def _cleanup_on_exception(proc: subprocess.Popen[bytes] | None, tmp_path: str) -> None:
    """异常时清理子进程和临时文件。"""
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        # 异常清理路径：Popen.terminate/wait 只会抛 OSError（进程已退出/无权限）
        # 或 TimeoutExpired；终止失败不能掩盖原始异常，尽力 kill 后继续收尾。
        except (OSError, subprocess.TimeoutExpired):
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc.kill()
    if proc is not None:
        unregister_proc(proc)
    if os.path.exists(tmp_path):
        with contextlib.suppress(OSError):
            os.remove(tmp_path)


def run_mysql_streaming(
    task: dict[str, Any], sql: str, output_path: str, separator: str, timeout: int, label: str
) -> tuple[bool, int, str]:
    """流式执行 mysql 并写入输出文件，避免大结果集 OOM。

    使用双线程并发读取 stdout/stderr，防止 stderr 缓冲写满导致死锁：
    - 主线程流式处理 stdout（按行写入文件）
    - 后台线程全量读取 stderr 到 bytes 变量

    Returns:
        (是否成功, 写入行数, 错误信息)
    """
    ensure_dir(os.path.dirname(output_path))

    proc = None
    rows = 0
    tmp_path = ""
    try:
        # SQL 通过 stdin 管道传入，避免 -e 命令行参数在 GBK locale 下的编码问题
        # stdin 字节按任务字符集编码，确保字符串字面量与表列排序规则一致
        mysql_charset = _get_task_charset(task)
        sql_encoding = _mysql_charset_to_codec(mysql_charset)
        sql_bytes = (sql + "\n").encode(sql_encoding)
        proc, timer, stderr_thread, stderr_buffer = _start_proc(
            build_mysql_cmd(task, sql=None), timeout, stdin_data=sql_bytes
        )
        try:
            # 评审 M6：随机命名临时文件（防可预测路径劫持）
            fd, tmp_path = create_secure_tmp(output_path)
            with os.fdopen(fd, "wb") as out_f:
                rows = _stream_output_to_file(proc, out_f, separator, label)
        finally:
            returncode, stderr_text = _finalize_mysql_proc(
                proc, timer, stderr_thread, stderr_buffer
            )

        if returncode != 0:
            _remove_tmp_file(tmp_path)
            return False, rows, stderr_text or "mysql 退出码 {}".format(returncode)

        os.replace(tmp_path, output_path)
        return True, rows, ""
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        LookupError,
        subprocess.SubprocessError,
        ValidationError,
    ) as exc:
        _cleanup_on_exception(proc, tmp_path)
        return False, rows, str(exc)


def run_mysql_streaming_multi(
    task: dict[str, Any],
    statements: list[str],
    output_path: str,
    separator: str,
    timeout: int,
    label: str,
) -> tuple[bool, int, str]:
    """顺序执行多条 SELECT，结果连续写入同一输出文件（sqls 支持）。

    每条语句单独起一个 mysql 进程（各自超时），但共用同一个临时输出文件：
    全部成功后才 ``os.replace`` 到目标路径，任一条失败则丢弃临时文件、
    原文件保持不变——与单语句版本的原子语义一致。

    注意：不把多条语句拼成 ``;`` 串交给 mysql，而是逐个执行。原因是
    ``validate_sql_safety`` 只允许单条语句，逐条执行可保证「校验的」和
    「执行的」是同一批语句，不会因为拼接引入多语句注入面。

    Args:
        task: 任务配置（字符集/库名等连接参数）
        statements: 已渲染并通过安全校验的语句列表
        output_path: 最终输出路径
        separator: 列分隔符
        timeout: **每条语句**的超时秒数（0=永不超时）
        label: 日志标签

    Returns:
        (是否成功, 写入总行数, 错误信息)
    """
    ensure_dir(os.path.dirname(output_path))

    proc: subprocess.Popen[bytes] | None = None
    rows = 0
    tmp_path = ""
    total = len(statements)
    try:
        mysql_charset = _get_task_charset(task)
        sql_encoding = _mysql_charset_to_codec(mysql_charset)
        # 评审 M6：随机命名临时文件（防可预测路径劫持）
        fd, tmp_path = create_secure_tmp(output_path)
        with os.fdopen(fd, "wb") as out_f:
            for seq, sql in enumerate(statements, 1):
                stmt_label = label if total == 1 else "{} 语句#{}/{}".format(label, seq, total)
                if total > 1:
                    safe_print("[i] {} 开始执行".format(stmt_label))
                sql_bytes = (sql + "\n").encode(sql_encoding)
                proc, timer, stderr_thread, stderr_buffer = _start_proc(
                    build_mysql_cmd(task, sql=None), timeout, stdin_data=sql_bytes
                )
                try:
                    rows += _stream_output_to_file(proc, out_f, separator, stmt_label)
                finally:
                    returncode, stderr_text = _finalize_mysql_proc(
                        proc, timer, stderr_thread, stderr_buffer
                    )
                    proc = None

                if returncode != 0:
                    _remove_tmp_file(tmp_path)
                    detail = stderr_text or "mysql 退出码 {}".format(returncode)
                    if total > 1:
                        return False, rows, "语句#{}/{} 失败: {}".format(seq, total, detail)
                    return False, rows, detail

        os.replace(tmp_path, output_path)
        return True, rows, ""
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        LookupError,
        subprocess.SubprocessError,
        ValidationError,
    ) as exc:
        _cleanup_on_exception(proc, tmp_path)
        return False, rows, str(exc)


def run_mysqldump(
    task: dict[str, Any], output_path: str, timeout: int, label: str
) -> tuple[bool, int, str]:
    """执行 mysqldump 导出表数据和结构到文件。

    流式写入输出文件，避免大表导出 OOM。

    Returns:
        (是否成功, 写入行数, 错误信息)
    """
    ensure_dir(os.path.dirname(output_path))

    proc = None
    rows = 0
    tmp_path = ""
    try:
        proc, timer, stderr_thread, stderr_buffer = _start_proc(build_mysqldump_cmd(task), timeout)
        try:
            # 评审 M6：随机命名临时文件（防可预测路径劫持）
            fd, tmp_path = create_secure_tmp(output_path)
            with os.fdopen(fd, "wb") as out_f:
                rows = _stream_raw_to_file(proc, out_f, label)
        finally:
            returncode, stderr_text = _finalize_mysql_proc(
                proc, timer, stderr_thread, stderr_buffer
            )

        if returncode != 0:
            _remove_tmp_file(tmp_path)
            return False, rows, stderr_text or "mysqldump 退出码 {}".format(returncode)

        os.replace(tmp_path, output_path)
        return True, rows, ""
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        LookupError,
        subprocess.SubprocessError,
        ValidationError,
    ) as exc:
        _cleanup_on_exception(proc, tmp_path)
        return False, rows, str(exc)


def run_mysql_query(task: dict[str, Any], sql: str, timeout: int = 60) -> tuple[bool, str, str]:
    """轻量 SQL 查询（用于 EXPLAIN、元数据查询等），SQL 通过 stdin 传入避免编码问题。

    Returns:
        (是否成功, stdout 文本, stderr 文本)
    """
    mysql_charset = _get_task_charset(task)
    sql_encoding = _mysql_charset_to_codec(mysql_charset)
    sql_bytes = (sql + "\n").encode(sql_encoding)
    proc = None
    try:
        proc, timer, stderr_thread, stderr_buffer = _start_proc(
            build_mysql_cmd(task, sql=None), timeout, stdin_data=sql_bytes
        )
        if proc.stdout is None:  # Popen(stdout=PIPE) 的不变量；-O 下 assert 会被剥离
            raise RuntimeError("mysql 子进程 stdout 管道缺失（run_mysql_query）")
        stdout_bytes = proc.stdout.read()
        returncode, stderr_text = _finalize_mysql_proc(proc, timer, stderr_thread, stderr_buffer)
        stdout_text = decode_bytes(stdout_bytes).strip()
        if returncode != 0:
            return False, stdout_text, stderr_text or "mysql 退出码 {}".format(returncode)
        return True, stdout_text, ""
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        LookupError,
        subprocess.SubprocessError,
        ValidationError,
    ) as exc:
        if proc is not None:
            _cleanup_on_exception(proc, "")
        return False, "", str(exc)
