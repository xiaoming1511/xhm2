#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
日志监控与异常检测脚本
功能：每10分钟巡检多台服务器的 mpaasEnd 服务日志，
      统计同一工号对同一接口调用超过阈值的异常组合，并归档保存。
兼容 Python 3.13+
"""

from __future__ import annotations

import os
import re
from collections import Counter
from datetime import datetime, timedelta
from typing import Iterator

from common.config import COMMAND_TIMEOUT, DEFAULT_REMOTE_USER
from common.exceptions import XhmError
from common.inventory_monitoring import get_active_cluster_jar_hosts
from common.settings import get_output_encoding
from common.utils import read_text_auto, run_remote_command, safe_main, safe_print


def fetch_remote_logs(host: str, start_ts: str, end_ts: str) -> str:
    """通过 SSH 连接远程主机，读取指定时间范围内的日志。

    评审 M4：原实现每 10 分钟把**整个** mpaasEnd 日志 ``cat`` 过 SSH、
    在控制机上再按时间戳过滤。日志量增长后，传输耗时与内存占用线性膨胀，
    很容易撑爆 cron 窗口。

    现在把时间窗口下推到远端用 awk 过滤（只回传命中行），本地再按原逻辑
    复核一遍（防止 awk 缺失/格式差异导致误收）。
    """
    import shlex

    from modules.monitor.gonghao.config import REMOTE_LOG_PATH

    start_int, end_int = int(start_ts), int(end_ts)
    # 第 12 列为毫秒时间戳；$12+0 让非数字行自然落选
    awk_prog = ("awk -F'|' -v s={s} -v e={e} '$12+0 > s && $12+0 <= e' {path} 2>/dev/null").format(
        s=start_int, e=end_int, path=shlex.quote(REMOTE_LOG_PATH)
    )
    ok, raw_output = run_remote_command(
        host, awk_prog, user=DEFAULT_REMOTE_USER, timeout=COMMAND_TIMEOUT
    )
    if not ok:
        safe_print("[WARN] SSH 执行失败 host={}, err={}".format(host, raw_output[:200]))
        return ""

    filtered_lines = []
    for line in raw_output.splitlines():
        if not line.strip():
            continue
        fields = line.split("|")
        if len(fields) < 12 or not fields[11].strip().isdigit():
            continue
        if start_int < int(fields[11]) <= end_int:
            filtered_lines.append(line)

    safe_print("[INFO] {} 采集日志: {} 行".format(host, len(filtered_lines)))
    return "\n".join(filtered_lines)


def _fetch_all_parallel(hosts: list[str], start_ts: str, end_ts: str) -> list[str]:
    """并行采集多台主机的日志片段（评审 M4）。

    单台失败只打印告警并返回空串，不影响其它主机（与原串行行为一致）。
    并发度取 framework.yaml defaults.parallel_workers，默认 4。
    """
    if not hosts:
        return []

    from concurrent.futures import ThreadPoolExecutor

    from common.framework_config import get as get_config

    try:
        workers = max(1, int(get_config("defaults", "parallel_workers", 4)))
    except (TypeError, ValueError):
        workers = 4
    workers = min(workers, len(hosts))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fetch_remote_logs, h, start_ts, end_ts) for h in hosts]
        chunks: list[str] = []
        for future in futures:
            try:
                chunks.append(future.result())
            except Exception as exc:  # 单台异常不影响整体
                safe_print("[WARN] 采集异常: {}".format(exc))
                chunks.append("")
    return chunks


def _iter_parsed_records(all_log: str) -> Iterator[tuple[int, int, str, str]]:
    """按行解析实时日志，产出 ``(start, end, 接口, 工号)``。

    工号为空的行使调用方无从归属，直接跳过；接口为空的行仍会产出（工号
    非空），因为明细文件按工号归档，接口字段缺失不影响原样写入。

    偏移 ``(start, end)`` 指向 ``all_log`` 中不含换行符的行内容，调用方可
    用 ``all_log[start:end]`` 回取原始行，无需在内存里再复制一份日志。
    """
    for start, end in _iter_line_spans(all_log):
        line = all_log[start:end]
        if not line.strip():
            continue
        fields = line.split("|")
        if len(fields) < 10:
            continue
        gonghao = fields[9].strip()
        if not gonghao:
            continue
        yield start, end, fields[5].strip(), gonghao


def parse_and_count(all_log: str, threshold: int) -> list[tuple[int, str, str]]:
    """解析日志，按 (接口, 工号) 统计调用次数，返回超过阈值的结果。"""
    counter: Counter[tuple[str, str]] = Counter()
    for _start, _end, jiekou, gonghao in _iter_parsed_records(all_log):
        if jiekou:
            counter[(jiekou, gonghao)] += 1

    return [(cnt, jk, gh) for (jk, gh), cnt in counter.most_common() if cnt >= threshold]


def analyze_realtime_logs(
    all_log: str, threshold: int
) -> tuple[list[tuple[int, str, str]], dict[str, list[int]]]:
    """单次扫描同时产出计数结果与明细行偏移（实时模式）。

    旧路径先用 :func:`parse_and_count` 全量扫描计数，再由
    :func:`save_anomaly_logs_multi` 为写明细再扫描一次（异常工号多时还会
    按块多次重扫）。这里一次遍历同时完成两件事，写明细时按偏移回取原行，
    不再重复 ``splitlines()`` / ``split("|")``。

    由于异常工号集合要等计数结束才能确定，扫描期间需要为每个工号记录行
    偏移；计数完成后立即剪除未超阈值的工号，只保留写明细所需的那部分。

    Returns:
        ``(results, spans)``：``results`` 结构同 :func:`parse_and_count`；
        ``spans`` 为 ``{工号: [start, end, start, end, ...]}``，仅含异常工号。
    """
    counter: Counter[tuple[str, str]] = Counter()
    spans: dict[str, list[int]] = {}
    for start, end, jiekou, gonghao in _iter_parsed_records(all_log):
        if jiekou:
            counter[(jiekou, gonghao)] += 1
        spans.setdefault(gonghao, []).extend((start, end))

    results = [(cnt, jk, gh) for (jk, gh), cnt in counter.most_common() if cnt >= threshold]
    targets = {gh for _cnt, _jk, gh in results}
    for gonghao in [gh for gh in spans if gh not in targets]:
        del spans[gonghao]
    return results, spans


def _parse_minute_window(time_str: str) -> tuple[str, int] | None:
    """从时间串解析 (YYYYMMDDHH, 10 分钟窗口起始分钟)。

    评审 P3-15：旧实现直接 ``t[10:12]`` 切分钟，时间串格式一变（或月份/分钟
    越界）就会静默算出错误窗口且无任何提示。这里改为 strptime 校验，
    非法值返回 None 由调用方跳过。

    Args:
        time_str: 原始时间字段，如 ``2026-11-11 12:03:45`` / ``20261111120345``

    Returns:
        ``("2026111112", 0)`` 形式的小时键与窗口分钟；无法解析时 None
    """
    digits = "".join(ch for ch in str(time_str) if ch.isdigit())
    if len(digits) < 12:
        return None
    try:
        moment = datetime.strptime(digits[:12], "%Y%m%d%H%M")
    except ValueError:
        # 月份/日期/时分越界：原实现会算出一个不存在的窗口，这里直接丢弃
        return None
    return moment.strftime("%Y%m%d%H"), (moment.minute // 10) * 10


def parse_and_count_by_window(all_log: str, threshold: int) -> list[tuple[int, str, str, str]]:
    """解析日志，按 (工号, 接口, 10分钟窗口) 统计调用次数，返回超过阈值的结果。

    与历史awk脚本保持一致的逻辑：
    1. 提取第12字段作为时间戳
    2. 将分钟归入10分钟窗口（0,10,20,30,40,50）
    3. 按 (工号, 接口, 窗口) 聚合计数
    4. 返回超过阈值的记录

    Returns:
        [(count, jiekou, gonghao, window), ...]
    """
    counter: Counter[tuple[str, str, str]] = Counter()

    for line in _iter_lines(all_log):
        if not line.strip():
            continue
        fields = line.split("|")
        if len(fields) < 12:
            continue

        jiekou = fields[5].strip()
        gonghao = fields[9].strip()
        time_str = fields[11].strip()

        if not jiekou or not gonghao or not time_str:
            continue

        parsed = _parse_minute_window(time_str)
        if parsed is None:
            continue
        hour_key, window_minute = parsed

        # 构建窗口标识：YYYYMMDDHH + 窗口分钟
        window = "{}{:02d}".format(hour_key, window_minute)

        counter[(gonghao, jiekou, window)] += 1

    # 返回超过阈值的记录
    results = [(cnt, jk, gh, wd) for (gh, jk, wd), cnt in counter.most_common() if cnt >= threshold]
    return results


def _iter_line_spans(text: str) -> Iterator[tuple[int, int]]:
    """按行产出 ``(start, end)`` 偏移，不复制行内容（评审 P2-10）。

    行内容可用 ``text[start:end]`` 回取；``end`` 指向换行符或字符串末尾。
    需要「解析一次、多处复用」时用它代替 ``splitlines()``，避免为每一遍
    用途都把整份日志复制成 list。
    """
    start = 0
    length = len(text)
    while start < length:
        index = text.find("\n", start)
        if index < 0:
            yield start, length
            return
        yield start, index
        start = index + 1


def _iter_lines(text: str) -> Iterator[str]:
    """按行迭代字符串，不生成完整的行列表（评审 P2-10）。

    ``str.splitlines()`` 会把整份日志复制成 list，几十 MB 日志下峰值内存翻倍；
    这里用 find 逐行切，内存只与单行长度相关。
    """
    for start, end in _iter_line_spans(text):
        yield text[start:end]


def _count_lines(text: str) -> int:
    """统计行数而不把整份文本复制成 list（与 ``splitlines()`` 计数一致）。"""
    return sum(1 for _ in _iter_lines(text))


def _safe_component(name: str) -> str:
    """净化用作目录名的工号，阻断 ``../`` 之类的路径穿越。

    工号取自日志内容的第 10 字段，属于不可信输入；旧实现直接 join 进输出路径，
    构造 ``../../xxx`` 即可把文件写到目标目录之外。
    """
    cleaned = re.sub(r"[^0-9A-Za-z_.-]", "_", str(name)).replace("..", "_")
    return cleaned or "_"


# OCR 批次二十七：save_anomaly_logs 为死代码——仓库内无任何调用方（唯一
# 使用方走 save_anomaly_logs_multi），且其 output_path 形参未经过
# _safe_component 净化，保留一个不净化的归档写入变体容易被误用重新引入
# 路径穿越问题。待下线（deprecated）；确认无外部依赖后删除。
def save_anomaly_logs(all_log: str, target_gonghao: str, output_path: str) -> int:
    """从汇总日志中提取指定工号的日志（精确匹配第10字段）。待下线：无调用方。

    流式过滤 + 分块写盘，内存占用与单行长度相关，与日志总量无关。
    返回写入行数。
    """
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    written = 0
    chunk: list[str] = []
    with open(output_path, "w", encoding=get_output_encoding(), newline="\n") as f:
        for line in _iter_lines(all_log):
            fields = line.split("|")
            if len(fields) >= 10 and fields[9].strip() == target_gonghao:
                chunk.append(line)
                written += 1
                if len(chunk) >= 1000:
                    f.write("\n".join(chunk) + "\n")
                    chunk = []
        if chunk:
            f.write("\n".join(chunk) + "\n")
    return written


def save_anomaly_logs_multi(
    all_log: str, targets: list[str], base_dir: str, period: str
) -> dict[str, int]:
    """把日志按工号分发到各自文件（单遍扫描，评审 P2-10 / P3-10）。

    旧实现每个异常工号都完整重扫一遍日志（O(工号数 × 日志量)）；上一版改成
    一次扫描边扫边写，但为控制句柄数按固定大小分块，异常工号多时仍要按块
    多次重扫。现在单遍扫描只为调用方指定的工号记录行偏移，随后逐个工号
    回取原行写盘：扫描次数恒为 1，同时打开的句柄恒为 1。

    Returns:
        {工号: 写入行数}
    """
    unique_targets = list(dict.fromkeys(targets))
    if not unique_targets:
        return {}
    spans = _collect_line_spans(all_log, set(unique_targets))
    return _write_detail_files(all_log, spans, unique_targets, base_dir, period)


def _collect_line_spans(all_log: str, targets: set[str] | None = None) -> dict[str, list[int]]:
    """收集工号明细行的偏移索引。

    Args:
        all_log: 汇总日志内容
        targets: 需要收集的工号集合；``None`` 表示收集全部工号（实时模式在
            计数完成前无法确定异常工号，只能先全量建索引，随后剪除）

    Returns:
        ``{工号: [start, end, start, end, ...]}``，按日志出现顺序排列。
    """
    spans: dict[str, list[int]] = {}
    for start, end in _iter_line_spans(all_log):
        line = all_log[start:end]
        if not line.strip():
            continue
        fields = line.split("|")
        if len(fields) < 10:
            continue
        gonghao = fields[9].strip()
        if not gonghao or (targets is not None and gonghao not in targets):
            continue
        spans.setdefault(gonghao, []).extend((start, end))
    return spans


def _write_detail_files(
    all_log: str,
    spans: dict[str, list[int]],
    targets: list[str],
    base_dir: str,
    period: str,
) -> dict[str, int]:
    """按偏移索引把各工号的原始行写入各自 item.txt。

    逐个工号打开、写入、关闭：写入内容与旧实现逐字节一致（原始行 + ``\\n``），
    但不再需要同时持有多个文件句柄，异常工号再多也不会逼近 ``ulimit -n``。

    Returns:
        {工号: 写入行数}
    """
    counts: dict[str, int] = {}
    for target in targets:
        path = os.path.join(base_dir, "logs", period, _safe_component(target), "item.txt")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        offsets = spans.get(target, [])
        written = 0
        with open(path, "w", encoding=get_output_encoding(), newline="\n") as handle:
            for pos in range(0, len(offsets), 2):
                handle.write(all_log[offsets[pos] : offsets[pos + 1]])
                handle.write("\n")
                written += 1
        counts[target] = written
    return counts


def check_special_rules(jiekou: str, count: int) -> bool:
    """检查特殊接口规则，返回是否应跳过该记录。"""
    from modules.monitor.gonghao.config import SPECIAL_RULES

    return any(
        rule["pattern"] in jiekou and count < rule["min_count"] for rule in SPECIAL_RULES
    )  # 不跳过


# ==================== 历史高频功能 ====================


def get_log_backup_hosts() -> list[str]:
    """获取日志备份主机列表（Ansible inventory 中的 log 组）。"""
    from common.inventory_utils import expand_target_hosts, get_raw_inventory
    from modules.monitor.gonghao.config import LOG_BACKUP_GROUP

    raw = get_raw_inventory()
    hosts = expand_target_hosts(LOG_BACKUP_GROUP, raw)
    if not hosts:
        raise ValueError("日志备份主机组 '{}' 无可用主机".format(LOG_BACKUP_GROUP))
    safe_print("[INFO] 日志备份主机: {} 台".format(len(hosts)))
    return list(hosts)


def build_mpaasend_file_patterns(start_date: str, end_date: str) -> list[str]:
    """构造历史日志文件通配符路径列表（按日期范围，每小时一个文件）。

    Args:
        start_date: 起始日期，格式 YYYYMMDD
        end_date: 结束日期，格式 YYYYMMDD

    Returns:
        通配符路径列表，如 ['/hsh/mpass/common/10.108.232.*/hsh-mini-common-service-mpaasEnd*2026-07-21_00*', ...]
    """
    patterns: list[str] = []
    from modules.monitor.gonghao.config import LOG_BACKUP_MPAASEND_PATTERN

    start = datetime.strptime(start_date, "%Y%m%d")
    end = datetime.strptime(end_date, "%Y%m%d")
    current = start
    while current <= end:
        date_str = current.strftime("%Y-%m-%d")
        for hour in range(24):  # 每小时一个文件
            patterns.append(LOG_BACKUP_MPAASEND_PATTERN.format(date=date_str, hour=hour))
        current += timedelta(days=1)
    safe_print(
        "[INFO] 构造 {} 个文件模式 ({} ~ {}, 每小时一个)".format(
            len(patterns), start_date, end_date
        )
    )
    return patterns


def _read_file_batch(host: str, batch: list[str], timeout_per_batch: int | None = None) -> str:
    """分批读取远程文件（支持 .gz 解压）。"""
    from modules.monitor.gonghao.config import LOG_BACKUP_USER, READ_BATCH_TIMEOUT

    if timeout_per_batch is None:
        timeout_per_batch = READ_BATCH_TIMEOUT
    files_str = "\n".join(batch)
    # 评审 P3-11：原用 bash 专有语法 ``[[ $f == *.gz ]]``。ssh 走的是**登录
    # shell**，dash/busybox 环境下 ``[[`` 直接语法错误，而输出又被
    # 2>/dev/null 吞掉 —— 表现为「命令成功、日志为空」，工号监控静默失效。
    # 改用 POSIX case，sh/bash 都能跑。
    cmd = (
        """while read f; do case "$f" in *.gz) zcat "$f" ;; *) cat "$f" ;; """
        """esac; done 2>/dev/null << 'EOF'\n{}\nEOF"""
    ).format(files_str)
    ok, result = run_remote_command(host, cmd, user=LOG_BACKUP_USER, timeout=timeout_per_batch)
    return result if ok else ""


def _extract_date_patterns(file_patterns: list[str]) -> list[str]:
    """Extract validated ISO dates from generated file patterns."""
    dates: set[str] = set()
    for pattern in file_patterns or []:
        match = re.search(r"\d{4}-\d{2}-\d{2}", pattern)
        if match:
            dates.add(match.group(0))
    return sorted(dates)


def _build_historical_find_command(date_patterns: list[str]) -> str:
    """Build a bounded remote find command for historical log files."""
    from modules.monitor.gonghao.config import LOG_BACKUP_BASE_DIR, LOG_BACKUP_FILE_PREFIX

    if not date_patterns:
        return 'find {} -name "{}*" -type f 2>/dev/null'.format(
            LOG_BACKUP_BASE_DIR, LOG_BACKUP_FILE_PREFIX
        )
    conditions = " -o ".join(
        '-name "{}*{}*"'.format(LOG_BACKUP_FILE_PREFIX, date_value) for date_value in date_patterns
    )
    return r"find {} \( {} \) -type f 2>/dev/null".format(LOG_BACKUP_BASE_DIR, conditions)


def _read_historical_batches(host: str, file_list: list[str]) -> tuple[list[str], int]:
    """Read historical files in bounded batches and count output lines."""
    from modules.monitor.gonghao.config import BATCH_SIZE

    results: list[str] = []
    total_lines = 0
    for start in range(0, len(file_list), BATCH_SIZE):
        batch_result = _read_file_batch(host, file_list[start : start + BATCH_SIZE])
        if batch_result:
            total_lines += _count_lines(batch_result)
            results.append(batch_result)
    return results, total_lines


def fetch_historical_logs(host: str, file_patterns: list[str]) -> str:
    """从备份主机拉取历史 mpaasEnd 日志（支持 gz 压缩和非压缩文件，分批处理避免超时）。

    Args:
        host: 备份主机 IP
        file_patterns: 日志文件通配符列表

    Returns:
        所有匹配日志的拼接结果
    """
    date_patterns = _extract_date_patterns(file_patterns)
    from modules.monitor.gonghao.config import FIND_TIMEOUT, LOG_BACKUP_USER

    find_cmd = _build_historical_find_command(date_patterns)
    ok, result = run_remote_command(host, find_cmd, user=LOG_BACKUP_USER, timeout=FIND_TIMEOUT)
    if not ok:
        safe_print("[ERROR] [{}] 无法查找日志文件".format(host))
        return ""

    file_list = [f.strip() for f in result.splitlines() if f.strip()]
    if not file_list:
        safe_print("[WARN] [{}] 未找到任何匹配的日志文件".format(host))
        return ""
    safe_print("[INFO] [{}] 发现 {} 个日志文件，开始分批读取...".format(host, len(file_list)))
    all_results, total_lines = _read_historical_batches(host, file_list)

    if not all_results:
        safe_print("[ERROR] [{}] 所有文件读取失败".format(host))
        return ""

    safe_print("[INFO] [{}] 采集完成: {} 行日志".format(host, total_lines))
    return "\n".join(all_results)


def _step_get_hosts() -> list[str] | None:
    """STEP 1: 获取备份主机列表。

    OCR 批次二十七：删除从未被读取的 ``start_date``/``end_date`` 死参数
    （本步骤并不按日期过滤），避免误导维护者。
    """
    safe_print("[STEP 1/5] 获取日志备份主机列表...")
    try:
        hosts = get_log_backup_hosts()
        safe_print(
            "[OK] [STEP 1/5] 成功获取 {} 台备份主机: {}".format(len(hosts), ", ".join(hosts))
        )
        return hosts
    except (ImportError, XhmError, OSError, ValueError, TypeError, KeyError) as e:
        safe_print("[ERROR] [STEP 1/5] 获取备份主机列表失败: {}".format(e))
        return None


def _step_build_patterns(start_date: str, end_date: str) -> list[str] | None:
    """STEP 2: 构造文件通配符。"""
    safe_print("[STEP 2/5] 构造日志文件通配符...")
    try:
        patterns = build_mpaasend_file_patterns(start_date, end_date)
        safe_print("[OK] [STEP 2/5] 成功构造 {} 个文件模式".format(len(patterns)))
        return patterns
    except (ImportError, ValueError, TypeError, KeyError) as e:
        safe_print("[ERROR] [STEP 2/5] 构造文件通配符失败: {}".format(e))
        return None


def _step_fetch_logs(hosts: list[str], file_patterns: list[str]) -> str | None:
    """STEP 3: 从备份主机拉取日志。"""
    safe_print("[STEP 3/5] 开始从备份主机拉取日志...")
    # OCR 批次二十七：改用列表累积 + 一次性 join。原 ``all_log += ...`` 在
    # 历史模式下每台主机都要复制整段累积缓冲，N 台主机是 O(N²) 字节拷贝
    # （可达数百 MB 级），与 main() 的 _fetch_all_parallel 模式保持一致。
    chunks: list[str] = []
    for host in hosts:
        safe_print("[INFO] [STEP 3/5] 处理主机: {}".format(host))
        log_content = fetch_historical_logs(host, file_patterns)
        if log_content:
            chunks.append(log_content)
            safe_print("[OK] [STEP 3/5] 主机 {} 采集成功".format(host))
        else:
            safe_print("[WARN] [STEP 3/5] 主机 {} 未采集到数据".format(host))
    all_log = "\n".join(chunks)
    if not all_log.strip():
        safe_print("[INFO] 未获取到任何历史日志，分析终止")
        return None
    safe_print("[OK] [STEP 3/5] 共采集到 {} 行日志".format(_count_lines(all_log)))
    return all_log.strip()


def _step_analyze(all_log: str) -> list[tuple[int, str, str, str]] | None:
    """STEP 4: 日志分析与统计。"""
    from modules.monitor.gonghao.config import THRESHOLD

    safe_print("[STEP 4/5] 开始分析日志...")
    safe_print("[INFO] 阈值: {} 次/10分钟".format(THRESHOLD))
    try:
        results = parse_and_count_by_window(all_log, THRESHOLD)
        safe_print("[OK] [STEP 4/5] 分析完成，发现 {} 个异常高频条目".format(len(results)))
        return results
    except (ValueError, TypeError, KeyError, IndexError) as e:
        safe_print("[ERROR] [STEP 4/5] 日志分析失败: {}".format(e))
        return None


def _step_write_results(
    results: list[tuple[int, str, str, str]], start_date: str, end_date: str
) -> bool:
    """STEP 5: 写入历史汇总文件。"""
    from modules.monitor.gonghao.config import BASE_DIR

    safe_print("[STEP 5/5] 写入汇总文件...")
    try:
        output_file = os.path.join(BASE_DIR, "gaopin_{}_{}.txt".format(start_date, end_date))
        os.makedirs(os.path.dirname(output_file), exist_ok=True)
        with open(output_file, "w", encoding=get_output_encoding(), newline="\n") as f:
            for count, jiekou, gonghao, window in results:
                if not check_special_rules(jiekou, count):
                    f.write("{}|{}|{}|{}\n".format(count, jiekou, gonghao, window))
        safe_print("[OK] [STEP 5/5] 汇总文件已写入: {}".format(output_file))
    except (OSError, ValueError) as e:
        safe_print("[ERROR] [STEP 5/5] 写入汇总文件失败: {}".format(e))
        return False
    return True


def run_historical(start_date: str, end_date: str) -> None:
    """历史高频分析：5 步流程。"""
    from modules.monitor.gonghao.config import THRESHOLD

    safe_print("[INFO] 历史高频分析: {} ~ {}".format(start_date, end_date))

    hosts = _step_get_hosts()
    if not hosts:
        return
    patterns = _step_build_patterns(start_date, end_date)
    if not patterns:
        return
    all_log = _step_fetch_logs(hosts, patterns)
    if not all_log:
        return
    results = _step_analyze(all_log)
    if results is None:
        # OCR 批次二十七：区分「分析失败（None，_step_analyze 已打错误日志）」
        # 与「分析完成但无异常条目（空列表）」——失败不能被包装成干净的
        # 无异常运行，那会掩盖监控任务的真实故障。
        safe_print("[ERROR] 日志分析失败，历史高频分析终止")
        return
    if not results:
        safe_print("[INFO] 分析完成 - 未发现超过阈值 {} 的高频条目".format(THRESHOLD))
        return
    if _step_write_results(results, start_date, end_date):
        safe_print("[INFO] 历史高频分析完成")
    safe_print("[INFO] =========================================")


@safe_main
def main() -> None:
    """main"""
    from modules.monitor.gonghao.config import BASE_DIR, THRESHOLD

    now = datetime.now()
    ten_minutes_ago = now - timedelta(minutes=10)
    start_ts = ten_minutes_ago.strftime("%Y%m%d%H%M") + "00000"
    end_ts = now.strftime("%Y%m%d%H%M") + "00000"
    period = now.strftime("%Y%m%d%H%M")
    today = now.strftime("%Y%m%d")

    day_dir = os.path.join(BASE_DIR, today)
    tongji_dir = os.path.join(day_dir, "tongji")
    os.makedirs(tongji_dir, exist_ok=True)

    hosts = get_active_cluster_jar_hosts()
    safe_print("[INFO] 时间范围: {} ~ {} ({}台主机)".format(start_ts, end_ts, len(hosts)))

    # 评审 M4：主机间并行采集（原来串行 SSH，单台抖动会拖长整轮巡检）
    all_log = "\n".join(_fetch_all_parallel(hosts, start_ts, end_ts)).strip()
    # 单次扫描同时出计数结果与明细行索引，避免写明细时再全量重扫一遍
    results, detail_spans = analyze_realtime_logs(all_log, THRESHOLD)
    if not results:
        safe_print("[INFO] 未发现异常高频条目")
        return

    safe_print("[INFO] 共发现 {} 个异常高频条目".format(len(results)))

    time_file = os.path.join(tongji_dir, "{}.txt".format(period))
    with open(time_file, "w", encoding=get_output_encoding(), newline="\n") as f:
        for count, jiekou, gonghao in results:
            f.write("{}|{}|{}|{}\n".format(count, jiekou, gonghao, period))

    _build_summary(tongji_dir, day_dir, today)
    _save_anomaly_details(day_dir, period, results, all_log, detail_spans)
    safe_print("[INFO] 所有异常日志提取完成")


def _build_summary(tongji_dir: str, day_dir: str, today: str) -> None:
    """汇总当日所有 tongji 文件到 gaopin 文件。"""
    from glob import glob

    tongji_files = sorted(glob(os.path.join(tongji_dir, "*.txt")))
    summary_lines = []
    for tf in tongji_files:
        # 历史文件可能是 UTF-8（旧版本写入），新文件是 GBK，用 read_text_auto 兼容两种
        for line in read_text_auto(tf).splitlines():
            parts = line.strip().split("|")
            if len(parts) >= 4:
                try:
                    count = int(parts[0])
                except ValueError:
                    # OCR 批次八：单行截断/半截写入（如上次进程被杀的残留）
                    # 不能让整个当日汇总崩溃；跳过并提示。
                    safe_print(
                        "[!] 跳过非法统计行 {}: {!r}".format(os.path.basename(tf), line[:80])
                    )
                    continue
                jiekou = parts[1]
                if not check_special_rules(jiekou, count):
                    summary_lines.append((parts[3], count, jiekou, parts[2]))
    summary_lines.sort(key=lambda x: x[0])
    gaopin_file = os.path.join(day_dir, "gaopin{}.txt".format(today))
    with open(gaopin_file, "w", encoding=get_output_encoding(), newline="\n") as f:
        for p, cnt, jk, gh in summary_lines:
            f.write("{}|{}|{}|{}\n".format(cnt, jk, gh, p))
    safe_print("[INFO] 当日汇总已写入 {}".format(gaopin_file))
    safe_print("[INFO] 时间段统计已写入 {}".format(os.path.join(tongji_dir, "*.txt")))


def _save_anomaly_details(
    day_dir: str,
    period: str,
    results: list[tuple[int, str, str]],
    all_log: str,
    spans: dict[str, list[int]] | None = None,
) -> None:
    """提取异常条目明细到日志目录（复用计数阶段的行索引）。

    Args:
        spans: 计数阶段产出的行偏移索引；未提供时回退到单遍扫描收集，
            仅为兼容旧的调用方式保留。
    """
    targets = list(dict.fromkeys(gonghao for _count, _jiekou, gonghao in results))
    if not targets:
        return
    if spans is None:
        spans = _collect_line_spans(all_log, set(targets))
    _write_detail_files(all_log, spans, targets, day_dir, period)


if __name__ == "__main__":
    import sys

    if len(sys.argv) >= 2 and sys.argv[1] == "--history":
        # 历史高频: python gonghao.py --history 20260721 20260723
        if len(sys.argv) < 4:
            safe_print("用法: python gonghao.py --history <开始日期> <结束日期>")
            sys.exit(2)
        run_historical(sys.argv[2], sys.argv[3])
    elif len(sys.argv) >= 2 and sys.argv[1] in ("-h", "--help"):
        # 统一走 safe_print：避免 GBK/ASCII 终端下 UnicodeEncodeError
        safe_print("用法:")
        safe_print("  实时监控:   python gonghao.py")
        safe_print("  历史高频:   python gonghao.py --history 20260721 20260723")
    else:
        main()
