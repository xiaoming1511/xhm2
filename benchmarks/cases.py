# -*- coding: utf-8 -*-
"""基准用例与机器无关的算法性断言。

设计约束（详见 ``docs/BENCHMARKS.md``）：

- 只用 :func:`time.perf_counter`；每项做两次独立 pass，每次 warmup 后多轮
  重复取中位数，最终报告/判定值取两次中位数中的较小者（min-of-two，压低
  单次整段被调度/IO 抖动抬高的误报）；
- 不连网络、MySQL、Redis、SSH：外部边界 mock，落盘用临时目录/临时文件；
- 除绝对耗时外，每个用例尽量配一条「算法性断言」（缓存命中、追加而非
  全量重写、并行加速比等），这类断言不随机器快慢漂移，比时间阈值更稳。

本模块与 ``common modules menus xhm`` 一样纳入 mypy 检查范围。
"""

from __future__ import annotations

import contextlib
import io
import itertools
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import types
from typing import Any, Callable, Dict, List, Optional, Tuple, cast

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from unittest import mock  # noqa: E402

from common import command_catalog, framework_config  # noqa: E402
from common.importer import lazy_module  # noqa: E402
from common.mysql_client import _stream_output_to_file  # noqa: E402
from common.parallel_utils import parallel_batch_execute  # noqa: E402
from modules.monitor.gonghao import gonghao as gonghao_monitor  # noqa: E402
from modules.report.dpzs_data import dpzs as dpzs_report  # noqa: E402
from modules.sql.execute_sql import task_scheduler  # noqa: E402
from modules.tools import del_redis  # noqa: E402
from xhm import version as xhm_version  # noqa: E402


def _sample(work: Callable[[], Any], warmup: int, repeats: int) -> List[float]:
    """warmup 后重复计时，返回每轮的毫秒数。

    Args:
        work: 单次操作（内部可自行循环多次，命名里标注次数）。
        warmup: 预热轮数（丢弃）。
        repeats: 计时轮数。

    Returns:
        每轮耗时（毫秒）列表，保持采集顺序。
    """
    for _ in range(warmup):
        work()
    samples: List[float] = []
    for _ in range(repeats):
        start = time.perf_counter()
        work()
        samples.append((time.perf_counter() - start) * 1000.0)
    return samples


def _measure_peak_kib(work: Callable[[], Any]) -> Tuple[Optional[float], Optional[str]]:
    """在计时样本之外单独跑一次 ``work()``，用 tracemalloc 记录峰值分配。

    tracemalloc 只统计 Python 层分配（``malloc`` 包装），不含原生库内存；
    结果仅作报告，不参与回归门禁。测量失败不能拖垮用例，返回 ``None`` 与
    原因文本。

    Args:
        work: 与计时样本相同的操作。

    Returns:
        ``(peak_kib, note)``：成功时 note 为 ``None``；失败或被跳过时
        peak_kib 为 ``None``，note 说明原因。
    """
    if tracemalloc.is_tracing():
        return None, "tracemalloc 已在别处启用，跳过峰值测量"
    try:
        tracemalloc.start()
        try:
            work()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    # 用例本身可能抛断言/IO 异常；内存测量失败只记录原因，不让用例失败。
    except Exception as exc:
        return None, "峰值测量失败: {}".format(exc)
    return round(peak / 1024.0, 3), None


class Case:
    """一条基准用例。

    Attributes:
        name: 用例名（也是基线文件的键，改名等同新增用例）。
        description: 人可读说明。
        make: 返回 ``(work, cleanup)`` 的工厂；cleanup 可为 None。
        warmup: 每次 pass 的预热轮数。
        repeats: 每次 pass 的计时轮数（单 pass 的样本数不变）。
        runs: 独立 pass 次数（默认 2）；判定值取各 pass 中位数的最小值。
        factor: 该用例的阈值倍数（默认 3；纯噪声项可放到 4）。
        measure_memory: 是否测量 ``peak_kib``；子进程类用例的 tracemalloc
            只覆盖父进程分配，应置 False（记 null 并附原因）。
    """

    def __init__(
        self,
        name: str,
        description: str,
        make: Callable[[], Tuple[Callable[[], Any], Optional[Callable[[], None]]]],
        *,
        warmup: int = 5,
        repeats: int = 21,
        runs: int = 2,
        factor: float = 3.0,
        measure_memory: bool = True,
    ) -> None:
        if runs < 1:
            raise ValueError("runs 必须 >= 1")
        self.name = name
        self.description = description
        self.make = make
        self.warmup = warmup
        self.repeats = repeats
        self.runs = runs
        self.factor = factor
        self.measure_memory = measure_memory

    def run(self) -> Dict[str, Any]:
        """执行用例，返回统计结果。

        做 ``runs`` 次相互独立的 pass（每次各自 warmup + ``repeats`` 轮计时），
        每个 pass 各取中位数，最终 ``median_ms`` 取各 pass 中位数中的较小者
        （min-of-two）。其余统计字段（mean/min/max/stdev/samples_ms）全部来自
        被选中的那个 pass，单 pass 样本数与 ``repeats`` 的语义保持不变；各 pass
        的中位数另存于 ``pass_medians``，被选中的下标存于 ``selected_pass``，
        便于事后判断哪一次被抖动抬高。
        """
        work, cleanup = self.make()
        try:
            pass_samples: List[List[float]] = [
                _sample(work, self.warmup, self.repeats) for _ in range(self.runs)
            ]
            pass_medians = [statistics.median(samples) for samples in pass_samples]
            selected_pass = min(range(len(pass_medians)), key=pass_medians.__getitem__)
            samples = pass_samples[selected_pass]
            # 峰值测量放在计时样本之后，避免 tracemalloc 开销扰动 median_ms。
            if self.measure_memory:
                peak_kib, peak_note = _measure_peak_kib(work)
            else:
                peak_kib, peak_note = (
                    None,
                    "子进程用例：tracemalloc 仅统计父进程分配，峰值无参考意义",
                )
        finally:
            if cleanup is not None:
                cleanup()
        return {
            "name": self.name,
            "description": self.description,
            "factor": self.factor,
            "repeats": self.repeats,
            "runs": self.runs,
            "median_ms": statistics.median(samples),
            "mean_ms": statistics.fmean(samples),
            "min_ms": min(samples),
            "max_ms": max(samples),
            "stdev_ms": statistics.pstdev(samples) if len(samples) > 1 else 0.0,
            "samples_ms": samples,
            "pass_medians": pass_medians,
            "selected_pass": selected_pass,
            "peak_kib": peak_kib,
            "peak_kib_note": peak_note,
        }


# ---------------------------------------------------------------- 用例工厂


def _config_cache_snapshot() -> Optional[Dict[str, Any]]:
    """保存并重建 framework_config 模块缓存，返回旧缓存用于恢复。"""
    saved = framework_config._cache
    framework_config._cache = None
    framework_config._load_config_cached()
    return saved


def _make_config_scalar() -> Tuple[Callable[[], Any], Callable[[], None]]:
    """配置缓存热路径的标量读取（PR #35 的核心优化点）。"""
    saved = _config_cache_snapshot()

    def work() -> None:
        for _ in range(1000):
            framework_config.get("defaults", "ssh_user")

    def cleanup() -> None:
        framework_config._cache = saved

    return work, cleanup


def _make_config_section() -> Tuple[Callable[[], Any], Callable[[], None]]:
    """整节读取：返回嵌套 dict 的独立副本（验证专用浅拷贝路径）。"""
    saved = _config_cache_snapshot()

    def work() -> None:
        for _ in range(100):
            framework_config.get("monitor", "services")

    def cleanup() -> None:
        framework_config._cache = saved

    return work, cleanup


def _make_scheduler_append() -> Tuple[Callable[[], Any], Callable[[], None]]:
    """task_scheduler 单任务标记：只追加一行 journal 并 fsync。"""
    work_dir = tempfile.mkdtemp(prefix="xhm_bench_sched_")
    config_path = os.path.join(work_dir, "tasks.json")
    counter = itertools.count()

    def work() -> None:
        task_scheduler.mark_task_run(config_path, "task-{}".format(next(counter)))

    def cleanup() -> None:
        shutil.rmtree(work_dir, ignore_errors=True)

    return work, cleanup


# 大结果集流式解析样本：2 万行，含制表符（触发分隔符替换）与中文（触发编码探测）。
_STREAM_ROWS = 20000
_STREAM_PAYLOAD = b"".join(
    "row-{0}\t中文值\tvalue-{0}\n".format(i).encode("utf-8") for i in range(_STREAM_ROWS)
)


def _make_mysql_stream_parse() -> Tuple[Callable[[], Any], Callable[[], None]]:
    """mysql 大结果集流式解析 + 分块写文件（mock 子进程 stdout）。"""
    out = tempfile.TemporaryFile()  # noqa: SIM115 (跨多轮复用，cleanup 中关闭)

    def work() -> None:
        out.seek(0)
        out.truncate(0)
        # 只 mock stdout，_stream_output_to_file 也只读 proc.stdout；
        # 按 Popen 做纯类型收窄，运行时仍是 SimpleNamespace，行为不变。
        proc = cast(
            "subprocess.Popen[bytes]", types.SimpleNamespace(stdout=io.BytesIO(_STREAM_PAYLOAD))
        )
        rows = _stream_output_to_file(proc, out, "|~|", "bench")
        if rows != _STREAM_ROWS:
            raise AssertionError("流式解析行数不符: {} != {}".format(rows, _STREAM_ROWS))

    def cleanup() -> None:
        out.close()

    return work, cleanup


def _make_lazy_module_cached() -> Tuple[Callable[[], Any], Callable[[], None]]:
    """lazy_module 首次导入后的属性访问（应命中 LazyModule 自身缓存）。"""
    work_dir = tempfile.mkdtemp(prefix="xhm_bench_lazy_")
    module_name = "bench_lazy_target"
    module_path = os.path.join(work_dir, module_name + ".py")
    with open(module_path, "w", encoding="utf-8") as handle:
        handle.write("VALUE = 42\n")
    proxy = lazy_module(module_name, base_dir=work_dir)
    calls = {"count": 0}
    original_loader = proxy._loader

    def counting_loader() -> Any:
        calls["count"] += 1
        return original_loader()

    proxy._loader = counting_loader
    if proxy.VALUE != 42:  # 首次访问触发导入
        raise AssertionError("lazy_module 首次加载结果不符")
    if calls["count"] != 1:
        raise AssertionError("lazy_module 首次访问应只加载 1 次，实际 {}".format(calls["count"]))

    def work() -> None:
        for _ in range(1000):
            if proxy.VALUE != 42:
                raise AssertionError("lazy_module 缓存值不符")
        if calls["count"] != 1:
            raise AssertionError(
                "lazy_module 二次加载未命中缓存（loader 被调用 {} 次）".format(calls["count"])
            )

    def cleanup() -> None:
        sys.modules.pop(module_name, None)
        shutil.rmtree(work_dir, ignore_errors=True)

    return work, cleanup


def _make_command_catalog_lookup() -> Tuple[Callable[[], Any], Optional[Callable[[], None]]]:
    """命令目录按命令名/别名查找（1000 次混合查找）。"""
    keys = list(itertools.islice(itertools.cycle(command_catalog.all_command_names()), 1000))

    def work() -> None:
        for key in keys:
            if command_catalog.get_command_spec(key) is None:
                raise AssertionError("命令目录查找失败: {}".format(key))

    return work, None


_DEL_REDIS_NODES = ["1", "2", "3", "4"]
_DEL_REDIS_DELAY_SEC = 0.02


def _make_del_redis_parallel() -> Tuple[Callable[[], Any], Optional[Callable[[], None]]]:
    """redis 多节点并行处理（mock 掉真实 SSH/redis，仅保留并发结构）。"""

    def fake_single(*args: Any, **kwargs: Any) -> bool:
        time.sleep(_DEL_REDIS_DELAY_SEC)
        return True

    def run_once(workers: int) -> None:
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(del_redis, "_process_single_node", fake_single))
            stack.enter_context(
                mock.patch.object(del_redis, "_emit_node_starts", lambda *a, **k: None)
            )
            stack.enter_context(
                mock.patch.object(del_redis, "_parallel_node_workers", lambda _n: workers)
            )
            results = del_redis._process_nodes(_DEL_REDIS_NODES, "k", "rediscli", [], False)
        if not all(results):
            raise AssertionError("并行节点结果含失败: {}".format(results))

    def work() -> None:
        run_once(len(_DEL_REDIS_NODES))

    cleanup = None
    return work, cleanup


#: 批量并行用例的规模：8 个任务、每批 2 个、最多 4 个 worker 并发。
_PARALLEL_BATCH_ITEMS = list(range(8))
_PARALLEL_BATCH_SIZE = 2
_PARALLEL_MAX_WORKERS = 4
#: 每个任务（item）的模拟耗时；8 项串行约 80ms，4 批并行约 20ms。
_PARALLEL_TASK_DELAY_SEC = 0.01


def _parallel_batch_worker(batch: List[Any]) -> List[int]:
    """逐项 sleep 后返回派生值（模拟批量下发/查询中的单任务处理）。"""
    values: List[int] = []
    for item in batch:
        time.sleep(_PARALLEL_TASK_DELAY_SEC)
        values.append(int(item) * 10)
    return values


def _parallel_batch_expected() -> List[int]:
    """worker 对全部 item 的派生值（用于校验结果数量/内容）。"""
    return sorted(item * 10 for item in _PARALLEL_BATCH_ITEMS)


def _run_parallel_batch(max_workers: int) -> Tuple[float, List[int], int]:
    """执行一次批量并行，返回 ``(elapsed_s, 扁平结果, 批次数)``。"""
    start = time.perf_counter()
    results, errors = parallel_batch_execute(
        list(_PARALLEL_BATCH_ITEMS),
        _parallel_batch_worker,
        batch_size=_PARALLEL_BATCH_SIZE,
        max_workers=max_workers,
        cancel_event=threading.Event(),
    )
    elapsed = time.perf_counter() - start
    if errors:
        raise AssertionError("批量并行出现异常: {!r}".format(errors))
    flat = sorted(value for batch in results for value in batch)
    return elapsed, flat, len(results)


def _make_parallel_batch() -> Tuple[Callable[[], Any], Optional[Callable[[], None]]]:
    """批量并行热路径：8 任务 / 每批 2 / 4 worker（每任务 sleep 10ms）。"""
    expected = _parallel_batch_expected()

    def work() -> None:
        _, flat, batches = _run_parallel_batch(_PARALLEL_MAX_WORKERS)
        if batches != len(_PARALLEL_BATCH_ITEMS) // _PARALLEL_BATCH_SIZE:
            raise AssertionError("批次数不符: {} != 4".format(batches))
        if flat != expected:
            raise AssertionError("批量并行结果不符: {!r}".format(flat))

    return work, None


# ------------------------------------------------- gonghao / 报表 / CLI 热路径

#: gonghao 实时日志样本行数（2 万行，接近一次巡检的量级）。
_GONGHAO_ROWS = 20000


def _gonghao_log_line(jiekou: str, gonghao: str, timestamp: str = "20261111120300") -> str:
    """构造一行 12 字段的 mpaasEnd 日志（第 6 列接口、第 10 列工号）。"""
    fields = ["v"] * 12
    fields[5] = jiekou
    fields[9] = gonghao
    fields[11] = timestamp
    return "|".join(fields)


def _build_gonghao_log(rows: int) -> str:
    """构造确定性的 gonghao 日志：接口/工号按固定步长轮转，避免随机源。"""
    return "\n".join(
        _gonghao_log_line("/api/{}/{}".format(index % 50, index % 7), "A{}".format(index % 200))
        for index in range(rows)
    )


_GONGHAO_LOG = _build_gonghao_log(_GONGHAO_ROWS)


def _make_gonghao_analyze() -> Tuple[Callable[[], Any], Optional[Callable[[], None]]]:
    """gonghao 实时热路径：单次扫描同时计数并记录明细行偏移。"""

    def work() -> None:
        results, spans = gonghao_monitor.analyze_realtime_logs(_GONGHAO_LOG, 4)
        if not results or not spans:
            raise AssertionError("gonghao 单次扫描结果为空")

    return work, None


#: 报表样本行数（3 列大类汇总与 4 列地市明细各半）。
_REPORT_ROWS = 5000
_REPORT_CAT_MAP = {"b{}".format(i): "大类{}".format(i % 10) for i in range(100)}
_REPORT_CITY_MAP = {"c{}".format(i): "城市{}".format(i) for i in range(20)}
_REPORT_BIZ_MAP = {"b{}".format(i): "业务{}".format(i) for i in range(100)}
_REPORT_PREFIX_MAP = {"大类{}".format(i): "P{}".format(i) for i in range(10)}
_REPORT_SUFFIX_MAP = {"b{}".format(i): "S{}".format(i % 10) for i in range(100)}


def _build_report_lines(rows: int) -> List[str]:
    """构造确定性的 ``*_result.txt`` 行：3 列大类汇总与 4 列地市明细交替。"""
    lines = []
    for index in range(rows):
        if index % 2 == 0:
            lines.append("B{}|SUCCESS|3".format(index % 100))
        else:
            lines.append("c{}|B{}|FAIL|2".format(index % 20, index % 100))
    return lines


_REPORT_LINES = _build_report_lines(_REPORT_ROWS)


def _make_report_generate() -> Tuple[Callable[[], Any], Callable[[], None]]:
    """报表热路径：解析 5000 行后生成格式一（地市明细）与格式二（指标）。

    落盘到独立临时目录；``write_report_file`` 会打印「已生成…」，基准里
    把共享层 ``safe_print`` 静音，避免每轮输出污染计时。
    """
    work_dir = tempfile.mkdtemp(prefix="xhm_bench_report_")
    # dpzs 通过 import_sibling 加载了独立的 dpzs_common 模块实例，
    # 必须 patch 该实例的 safe_print，而不是包内导入的那份。
    quiet = mock.patch.object(dpzs_report._common, "safe_print", lambda *a, **k: None)
    quiet.start()

    def work() -> None:
        stats_city: Dict[Tuple[str, str], List[int]] = {}
        stats_category: Dict[str, List[int]] = {}
        for line in _REPORT_LINES:
            dpzs_report._parse_line(line, _REPORT_CAT_MAP, stats_city, stats_category)
        output_dir = os.path.join(work_dir, "out")
        files_v1 = dpzs_report._write_format_v1(
            stats_city,
            _REPORT_CITY_MAP,
            _REPORT_CAT_MAP,
            _REPORT_BIZ_MAP,
            "202612111200",
            output_dir=output_dir,
        )
        file_v2 = dpzs_report._write_format_v2(
            stats_category,
            _REPORT_CAT_MAP,
            _REPORT_SUFFIX_MAP,
            _REPORT_PREFIX_MAP,
            "202612111200",
            "20261211120000",
            "bench",
            "127.0.0.1",
            output_dir=output_dir,
        )
        if not files_v1 or not os.path.getsize(file_v2):
            raise AssertionError("报表生成结果为空")

    def cleanup() -> None:
        quiet.stop()
        shutil.rmtree(work_dir, ignore_errors=True)

    return work, cleanup


#: 调度状态文件里的任务数（模拟长期运行后累积的任务表）。
_SCHED_SELECT_TASKS = 200

#: 该用例单 pass 的采样轮数（Case.repeats）。
#:
#: 单次 work() 只有约 0.25~0.8ms（亚毫秒），21 轮采样窗口仅数毫秒，runner 上的
#: 短暂调度/IO 抖动足以把整段 pass 中位数抬高。baseline 键里的 ``x3`` 是固定
#: 基线键不能改，而加大单次 work() 的查询数会把 median 同比放大、撞上不可
#: 修改的基线门禁；因此保持每次 work() 仍为 3 次查询，只把采样轮数
#: 21 -> 201 拉长采样窗口，用更多样本稳定中位数（benchmark 口径不变）。
_SCHED_SELECT_REPEATS = 201

#: ``lazy_module.cached_attr x1000`` 单 pass 的采样轮数（Case.repeats）。
#:
#: 单次 work() 仅约 0.13ms（1000 次缓存属性访问，亚毫秒），21 轮采样窗口太短，
#: runner 上的短时调度/IO 抖动足以抬高单 pass 中位数。baseline 键
#: ``lazy_module.cached_attr x1000`` 与 factor 3.0 均不能改，而加大单次 work()
#: 的访问次数会把 median 同比放大、撞上固定基线门禁；因此保持单次 work() 仍是
#: 1000 次属性访问，仅把采样轮数 21 -> 201 拉长采样窗口，用更多样本稳定中位数。
_LAZY_CACHED_ATTR_REPEATS = 201


def _make_scheduler_select() -> Tuple[Callable[[], Any], Callable[[], None]]:
    """任务调度热路径：200 任务状态下做任务选择/状态推进（3 次查询）。

    覆盖 ``should_run_task`` 的稳态读路径：读取并解析 200 条状态，判断
    刚执行过的任务、未知任务与 ``cron_minutes=0`` 三种分支。
    """
    work_dir = tempfile.mkdtemp(prefix="xhm_bench_sched_select_")
    config_path = os.path.join(work_dir, "tasks.json")
    task_scheduler.mark_tasks_run(
        config_path, ["task-{}".format(index) for index in range(_SCHED_SELECT_TASKS)]
    )
    task_scheduler._load_state(config_path)  # 合并 journal，进入稳态（无 journal）

    def work() -> None:
        for _ in range(3):
            if task_scheduler.should_run_task(config_path, "task-0", 5):
                raise AssertionError("刚执行过的任务不应到期")
            if not task_scheduler.should_run_task(config_path, "unknown", 5):
                raise AssertionError("未知任务应到期")
            if not task_scheduler.should_run_task(config_path, "task-0", 0):
                raise AssertionError("cron_minutes=0 应始终执行")

    def cleanup() -> None:
        shutil.rmtree(work_dir, ignore_errors=True)

    return work, cleanup


def _run_cli(args: List[str]) -> "subprocess.CompletedProcess[bytes]":
    """以子进程方式运行 ``python -m xhm <args>``（测量端到端启动耗时）。"""
    return subprocess.run(
        [sys.executable, "-m", "xhm", *args],
        cwd=_ROOT,
        capture_output=True,
    )


def _make_cli_version() -> Tuple[Callable[[], Any], Optional[Callable[[], None]]]:
    """CLI 最小启动路径：``python -m xhm version``（不导入业务模块）。"""

    def work() -> None:
        proc = _run_cli(["version"])
        if proc.returncode != 0 or not proc.stdout.strip():
            raise AssertionError(
                "CLI version 启动失败: rc={} stderr={!r}".format(proc.returncode, proc.stderr[:200])
            )

    return work, None


def _make_cli_help() -> Tuple[Callable[[], Any], Optional[Callable[[], None]]]:
    """CLI 帮助渲染路径：``python -m xhm help``（命令目录 + 分组表格）。"""

    def work() -> None:
        proc = _run_cli(["help"])
        if proc.returncode != 0 or b"xhm" not in proc.stdout:
            raise AssertionError(
                "CLI help 启动失败: rc={} stderr={!r}".format(proc.returncode, proc.stderr[:200])
            )

    return work, None


#: 全部基准用例（名称即基线键）。
CASES: List[Case] = [
    Case(
        "framework_config.get.scalar x1000",
        "配置缓存热路径：1000 次标量读取",
        _make_config_scalar,
        warmup=10,
        repeats=21,
    ),
    Case(
        "framework_config.get.section x100",
        "配置缓存热路径：100 次整节读取（含嵌套 dict 复制）",
        _make_config_section,
        warmup=5,
        repeats=21,
    ),
    Case(
        "task_scheduler.append",
        "任务调度状态：单次 journal 追加 + flush/fsync",
        _make_scheduler_append,
        warmup=3,
        repeats=15,
        factor=4.0,  # fsync 受文件系统调度影响，放宽一档
    ),
    Case(
        "mysql_stream.parse_20k_rows",
        "MySQL 大结果集：2 万行流式解析并分块写文件",
        _make_mysql_stream_parse,
        warmup=2,
        repeats=11,
    ),
    Case(
        "lazy_module.cached_attr x1000",
        "惰性模块代理：加载后 1000 次属性访问",
        _make_lazy_module_cached,
        warmup=10,
        repeats=_LAZY_CACHED_ATTR_REPEATS,
    ),
    Case(
        "command_catalog.lookup x1000",
        "命令目录：1000 次命令名/别名查找",
        _make_command_catalog_lookup,
        warmup=10,
        repeats=21,
    ),
    Case(
        "del_redis.parallel_nodes",
        "Redis 删除：4 节点并行（mock 每次 20ms）",
        _make_del_redis_parallel,
        warmup=2,
        repeats=7,
    ),
    Case(
        "parallel_batch_execute.8x10ms",
        "批量并行：8 任务 / batch=2 / 4 worker（每任务 10ms）",
        _make_parallel_batch,
        warmup=2,
        repeats=7,
    ),
    Case(
        "gonghao.analyze_realtime_20k",
        "gonghao 实时日志：2 万行单次扫描（计数 + 明细行偏移）",
        _make_gonghao_analyze,
        warmup=2,
        repeats=11,
    ),
    Case(
        "report.dpzs_generate_5k",
        "报表生成：5000 行解析 + 格式一/二写出（临时目录）",
        _make_report_generate,
        warmup=3,
        repeats=15,
    ),
    Case(
        "task_scheduler.should_run_task x3",
        "任务调度状态推进：200 任务下 3 次任务选择",
        _make_scheduler_select,
        warmup=5,
        repeats=_SCHED_SELECT_REPEATS,
        factor=4.0,  # 亚毫秒用例，相对离散度偏高，放宽一档
    ),
    Case(
        "cli.startup.version",
        "CLI 启动：python -m xhm version 端到端",
        _make_cli_version,
        warmup=2,
        repeats=9,
        factor=4.0,  # 子进程启动受调度/页缓存影响，放宽一档
        measure_memory=False,
    ),
    Case(
        "cli.startup.help",
        "CLI 启动：python -m xhm help 端到端（渲染命令目录）",
        _make_cli_help,
        warmup=2,
        repeats=9,
        factor=4.0,
        measure_memory=False,
    ),
]


# ------------------------------------------------------------ 算法性断言


def check_config_hot_cache() -> str:
    """热缓存路径不得重复读盘/重建配置。"""
    saved = framework_config._cache
    try:
        framework_config._cache = None
        with mock.patch.object(
            framework_config,
            "_load_yaml_config",
            wraps=framework_config._load_yaml_config,
        ) as loader:
            framework_config.get("defaults", "ssh_user")
            after_first = loader.call_count
            for _ in range(200):
                framework_config.get("defaults", "ssh_user")
            after_repeat = loader.call_count
    finally:
        framework_config._cache = saved
    if after_repeat != after_first or after_first > 1:
        raise AssertionError(
            "热缓存路径重复读盘: 首次后 {} 次，200 次 get 后 {} 次（期望至多 1 次且不再增长）".format(
                after_first, after_repeat
            )
        )
    return "首次加载后 200 次 get 未再调用 _load_yaml_config（首次 {} 次）".format(after_first)


def check_scheduler_append_only() -> str:
    """mark_task_run 只追加 journal，不读改写 JSON 状态文件。"""
    work_dir = tempfile.mkdtemp(prefix="xhm_check_sched_")
    try:
        config_path = os.path.join(work_dir, "tasks.json")
        state_path = task_scheduler._get_state_path(config_path)
        journal_path = task_scheduler._get_journal_path(config_path)
        for index in range(20):
            task_scheduler.mark_task_run(config_path, "task-{}".format(index))
            if os.path.exists(state_path):
                raise AssertionError("第 {} 次追加就生成了 JSON 状态文件".format(index + 1))
        with open(journal_path, encoding="utf-8") as handle:
            lines = [line for line in handle.read().splitlines() if line.strip()]
        if len(lines) != 20:
            raise AssertionError("journal 行数不符: {} != 20".format(len(lines)))
        keys = [json.loads(line)["task"] for line in lines]
        if keys != ["task-{}".format(index) for index in range(20)]:
            raise AssertionError("journal 顺序/内容被重排: {}".format(keys))
        size_before = os.path.getsize(journal_path)
        task_scheduler.mark_task_run(config_path, "task-20")
        size_after = os.path.getsize(journal_path)
        with open(journal_path, encoding="utf-8") as handle:
            final_lines = [line for line in handle.read().splitlines() if line.strip()]
        if len(final_lines) != 21 or size_after <= size_before:
            raise AssertionError(
                "追加未表现为文件增长（{} -> {} 字节，{} 行）".format(
                    size_before, size_after, len(final_lines)
                )
            )
        if os.path.exists(state_path):
            raise AssertionError("追加过程中生成了 JSON 状态文件（说明发生了全量重写）")
        return (
            "21 次 mark_task_run 仅追加 journal（21 行，{} 字节增长），未生成 JSON 状态文件".format(
                size_after - size_before
            )
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def check_lazy_module_cache() -> str:
    """lazy_module 首次导入后，后续访问命中缓存。"""
    work_dir = tempfile.mkdtemp(prefix="xhm_check_lazy_")
    module_name = "bench_lazy_check_target"
    try:
        with open(os.path.join(work_dir, module_name + ".py"), "w", encoding="utf-8") as handle:
            handle.write("VALUE = 7\n")
        proxy = lazy_module(module_name, base_dir=work_dir)
        calls = {"count": 0}
        original_loader = proxy._loader

        def counting_loader() -> Any:
            calls["count"] += 1
            return original_loader()

        proxy._loader = counting_loader
        first = proxy.VALUE
        loaded = proxy.load()
        second = proxy.VALUE
        if calls["count"] != 1:
            raise AssertionError("loader 被调用 {} 次（期望 1 次）".format(calls["count"]))
        if first != 7 or getattr(loaded, "VALUE", None) != 7 or second != 7:
            raise AssertionError("lazy_module 返回值不符")
        return "首次访问导入 1 次，后续属性访问与 load() 均命中 LazyModule 缓存"
    finally:
        sys.modules.pop(module_name, None)
        shutil.rmtree(work_dir, ignore_errors=True)


def check_mysql_stream_parse() -> str:
    """流式解析的行数与分隔符替换结果正确。"""
    payload = "a\tb\n中文\t值\n".encode("utf-8")
    out = tempfile.TemporaryFile()  # noqa: SIM115 (跨多轮复用，cleanup 中关闭)
    try:
        rows = _stream_output_to_file(
            cast("subprocess.Popen[bytes]", types.SimpleNamespace(stdout=io.BytesIO(payload))),
            out,
            "|~|",
            "check",
        )
        out.seek(0)
        text = out.read().decode("utf-8")
    finally:
        out.close()
    if rows != 2:
        raise AssertionError("行数不符: {}".format(rows))
    if text != "a|~|b\n中文|~|值\n":
        raise AssertionError("分隔符替换/编码结果不符: {!r}".format(text))
    return "2 行样本解析正确，制表符替换为 |~|、中文按 UTF-8 原样输出"


def check_del_redis_parallel() -> str:
    """多节点处理确实并行（加速比不受机器绝对速度影响）。"""
    delay = _DEL_REDIS_DELAY_SEC

    def fake_single(*args: Any, **kwargs: Any) -> bool:
        time.sleep(delay)
        return True

    def measure(workers: int) -> float:
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(del_redis, "_process_single_node", fake_single))
            stack.enter_context(
                mock.patch.object(del_redis, "_emit_node_starts", lambda *a, **k: None)
            )
            stack.enter_context(
                mock.patch.object(del_redis, "_parallel_node_workers", lambda _n: workers)
            )
            start = time.perf_counter()
            results = del_redis._process_nodes(_DEL_REDIS_NODES, "k", "rediscli", [], False)
            elapsed = time.perf_counter() - start
        if not all(results):
            raise AssertionError("节点结果含失败: {}".format(results))
        return elapsed

    serial = measure(1)
    parallel = measure(len(_DEL_REDIS_NODES))
    if parallel >= serial * 0.7:
        raise AssertionError(
            "并行未生效: serial={:.1f}ms parallel={:.1f}ms（期望 parallel < serial*0.7）".format(
                serial * 1000.0, parallel * 1000.0
            )
        )
    return "4 节点：serial={:.1f}ms → parallel={:.1f}ms（加速 {:.1f}x）".format(
        serial * 1000.0, parallel * 1000.0, serial / parallel
    )


def check_parallel_batch_execute() -> str:
    """批量并行确实生效，且结果数量/内容符合现有语义（不假设顺序）。"""
    expected = _parallel_batch_expected()
    expected_batches = len(_PARALLEL_BATCH_ITEMS) // _PARALLEL_BATCH_SIZE
    serial_times: List[float] = []
    parallel_times: List[float] = []
    # 各取 3 次中位数，抵消 sleep 调度与线程池启动抖动。
    for _ in range(3):
        serial_elapsed, serial_flat, serial_batches = _run_parallel_batch(1)
        parallel_elapsed, parallel_flat, parallel_batches = _run_parallel_batch(
            _PARALLEL_MAX_WORKERS
        )
        if serial_flat != expected or parallel_flat != expected:
            raise AssertionError(
                "结果内容不符: serial={!r} parallel={!r}".format(serial_flat, parallel_flat)
            )
        if serial_batches != expected_batches or parallel_batches != expected_batches:
            raise AssertionError(
                "批次数不符: serial={} parallel={}（期望 {}）".format(
                    serial_batches, parallel_batches, expected_batches
                )
            )
        serial_times.append(serial_elapsed)
        parallel_times.append(parallel_elapsed)
    serial = statistics.median(serial_times)
    parallel = statistics.median(parallel_times)
    speedup = serial / parallel if parallel > 0 else 0.0
    if speedup < 2.0 or parallel >= serial * 0.6:
        raise AssertionError(
            "并行加速不足: serial={:.1f}ms parallel={:.1f}ms（加速 {:.2f}x，期望 ≥2x）".format(
                serial * 1000.0, parallel * 1000.0, speedup
            )
        )
    return "8 任务：serial={:.1f}ms → parallel={:.1f}ms（加速 {:.2f}x），4 批结果内容正确".format(
        serial * 1000.0, parallel * 1000.0, speedup
    )


def check_command_catalog_alias() -> str:
    """命令名与别名解析到同一条登记项，未知命令返回 None。"""
    by_alias = command_catalog.get_command_spec("sql")
    by_name = command_catalog.get_command_spec("sql-execute")
    doctor = command_catalog.get_command_spec("doctor")
    unknown = command_catalog.get_command_spec("no-such-command")
    if by_alias is None or by_name is None or by_alias is not by_name:
        raise AssertionError("别名 sql 未解析到 sql-execute")
    if by_alias.name != "sql-execute":
        raise AssertionError("别名解析结果不符: {}".format(by_alias.name))
    if doctor is None or doctor.name != "env":
        raise AssertionError("别名 doctor 未解析到 env")
    if unknown is not None:
        raise AssertionError("未知命令应返回 None")
    return "别名 sql→sql-execute、doctor→env 命中同一条登记项；未知命令返回 None"


def check_gonghao_single_scan() -> str:
    """gonghao 单次扫描的计数与 parse_and_count 一致，明细偏移只留异常工号。"""
    lines: List[str] = []
    lines.extend(_gonghao_log_line("/api/x", "A") for _ in range(5))
    lines.extend(_gonghao_log_line("/api/y", "A") for _ in range(2))
    lines.extend(_gonghao_log_line("/api/x", "B") for _ in range(3))
    lines.extend(_gonghao_log_line("/api/z", "C") for _ in range(4))
    lines.append("too|few|fields")
    lines.append("")
    log = "\n".join(lines)

    results, spans = gonghao_monitor.analyze_realtime_logs(log, 4)
    if results != gonghao_monitor.parse_and_count(log, 4):
        raise AssertionError("单次扫描计数与 parse_and_count 不一致: {!r}".format(results))
    if set(results) != {(5, "/api/x", "A"), (4, "/api/z", "C")}:
        raise AssertionError("计数结果不符: {!r}".format(results))
    if set(spans) != {"A", "C"}:
        raise AssertionError("明细偏移未剪除非异常工号: {!r}".format(sorted(spans)))
    if len(spans["A"]) != 14 or len(spans["C"]) != 8:
        raise AssertionError("明细偏移数量不符: A={} C={}".format(len(spans["A"]), len(spans["C"])))
    for target, offsets in spans.items():
        for pos in range(0, len(offsets), 2):
            line = log[offsets[pos] : offsets[pos + 1]]
            if line.split("|")[9] != target:
                raise AssertionError("偏移回取到错误工号: {!r}".format(line))
    return "计数与 parse_and_count 一致；A 7 行、C 4 行进入明细，未超阈值的 B 被剪除"


def check_report_generation() -> str:
    """报表格式一/二的内容逐字节正确（GBK、成功率与指标行格式）。"""
    work_dir = tempfile.mkdtemp(prefix="xhm_check_report_")
    quiet = mock.patch.object(dpzs_report._common, "safe_print", lambda *a, **k: None)
    quiet.start()
    try:
        stats_city: Dict[Tuple[str, str], List[int]] = {}
        stats_category: Dict[str, List[int]] = {}
        for line in ["B0|SUCCESS|10", "B0|FAIL|5", "c0|B0|SUCCESS|20", "c1|B0|FAIL|4"]:
            dpzs_report._parse_line(line, {"b0": "大类0"}, stats_city, stats_category)
        files = dpzs_report._write_format_v1(
            stats_city,
            {"c0": "城市0", "c1": "城市1"},
            {"b0": "大类0"},
            {"b0": "业务0"},
            "202612111200",
            output_dir=work_dir,
        )
        tok = dpzs_report._write_format_v2(
            stats_category,
            {"b0": "大类0"},
            {"b0": "S0"},
            {"大类0": "P0"},
            "202612111200",
            "20261211120000",
            "bench",
            "127.0.0.1",
            output_dir=work_dir,
        )
        if len(files) != 1:
            raise AssertionError("格式一应只生成 1 个文件: {!r}".format(files))
        with open(files[0], encoding="gbk") as handle:
            detail = handle.read()
        with open(tok, encoding="gbk") as handle:
            metric = handle.read()
    finally:
        quiet.stop()
        shutil.rmtree(work_dir, ignore_errors=True)

    expected_detail = (
        "城市0|大类0|业务0|20|100.0|202612111200\n城市1|大类0|业务0|4|0.0|202612111200\n"
    )
    expected_metric = (
        "YX*HSH*P0*S0|success_rate_table|66.67|20261211120000\n"
        "YX*HSH*P0*S0|process_volume_table|15|20261211120000\n"
    )
    if detail != expected_detail:
        raise AssertionError("格式一内容不符: {!r}".format(detail))
    if metric != expected_metric:
        raise AssertionError("格式二内容不符: {!r}".format(metric))
    return "格式一 2 行地市明细（成功率 100.0/0.0）、格式二 2 行指标（66.67%、15）逐字节正确"


def check_scheduler_task_selection() -> str:
    """should_run_task 的任务选择语义：近期跳过、未知/过期/未来执行、cron=0 执行。"""
    work_dir = tempfile.mkdtemp(prefix="xhm_check_sched_select_")
    try:
        config_path = os.path.join(work_dir, "tasks.json")
        task_scheduler.mark_tasks_run(config_path, ["recent"])
        if task_scheduler.should_run_task(config_path, "recent", 5):
            raise AssertionError("刚执行过的任务被判定为到期")
        if not task_scheduler.should_run_task(config_path, "unknown", 5):
            raise AssertionError("未知任务被判定为未到期")
        if not task_scheduler.should_run_task(config_path, "recent", 0):
            raise AssertionError("cron_minutes=0 应始终执行")
        # 状态推进：把 last_run 改为很久以前，应重新到期。
        task_scheduler._save_state(config_path, {"recent": {"last_run": "2020-01-01 00:00:00"}})
        if not task_scheduler.should_run_task(config_path, "recent", 5):
            raise AssertionError("过期任务被判定为未到期")
        # 未来时间戳（NTP 回拨/跨机拷贝）按到期处理。
        task_scheduler._save_state(config_path, {"recent": {"last_run": "2999-01-01 00:00:00"}})
        if not task_scheduler.should_run_task(config_path, "recent", 5):
            raise AssertionError("未来时间戳应按到期处理")
        return "近期任务跳过；未知/过期/未来时间戳执行；cron_minutes=0 始终执行"
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def check_cli_startup() -> str:
    """CLI 子进程启动成功：version 输出等于包版本，help 渲染出命令目录。"""
    version_proc = _run_cli(["version"])
    if version_proc.returncode != 0:
        raise AssertionError(
            "CLI version 退出码 {}: {!r}".format(version_proc.returncode, version_proc.stderr[:200])
        )
    output = version_proc.stdout.decode("utf-8", "replace").strip()
    expected = xhm_version.__version__
    if output != expected:
        raise AssertionError("CLI version 输出不符: {!r} != {!r}".format(output, expected))

    help_proc = _run_cli(["help"])
    if help_proc.returncode != 0:
        raise AssertionError(
            "CLI help 退出码 {}: {!r}".format(help_proc.returncode, help_proc.stderr[:200])
        )
    if b"version" not in help_proc.stdout or b"xhm" not in help_proc.stdout:
        raise AssertionError("CLI help 输出缺少命令目录: {!r}".format(help_proc.stdout[:200]))
    return "version={}，help 渲染出命令目录且退出码 0".format(output)


def check_cli_lazy_facade() -> str:
    """CLI 冷启动路径不得在 import 期加载门面重依赖（common.utils/yaml）。

    回归检测：``common/__init__.py`` 若回退为顶层 eager
    ``from common.utils import ...``，``import common.command_catalog`` 会连锁
    加载 ``common.utils`` → ``common.inventory_utils`` → ``yaml``，本断言在
    全新解释器中直接失败（不依赖机器速度）。
    """
    probe = (
        "import sys\n"
        "import common.command_catalog\n"
        "loaded = [m for m in ('common.utils', 'common.inventory_utils', 'yaml')"
        " if m in sys.modules]\n"
        "if loaded:\n"
        "    raise SystemExit('unexpected eager imports: %r' % (loaded,))\n"
        "from common import XhmError\n"
        "import common, common.utils\n"
        "if common.XhmError is not common.utils.XhmError:\n"
        "    raise SystemExit('facade identity mismatch')\n"
    )
    proc = subprocess.run([sys.executable, "-c", probe], cwd=_ROOT, capture_output=True)
    if proc.returncode != 0:
        raise AssertionError("CLI 冷启动惰性门面检查失败: {!r}".format(proc.stderr[-200:]))
    return "import common.command_catalog 未加载 common.utils/inventory_utils/yaml；from common import XhmError 与 utils 同一对象"


#: 全部机器无关断言：名称 -> 检查函数（返回详情字符串，失败抛异常）。
CHECKS: List[Tuple[str, Callable[[], str]]] = [
    ("framework_config 热缓存不重复读盘", check_config_hot_cache),
    ("task_scheduler 追加而非全量重写", check_scheduler_append_only),
    ("lazy_module 二次加载命中缓存", check_lazy_module_cache),
    ("mysql 流式解析结果正确", check_mysql_stream_parse),
    ("del_redis 多节点并行生效", check_del_redis_parallel),
    ("parallel_batch_execute 批量并行生效", check_parallel_batch_execute),
    ("command_catalog 别名解析正确", check_command_catalog_alias),
    ("gonghao 单次扫描语义一致", check_gonghao_single_scan),
    ("report 格式一/二内容正确", check_report_generation),
    ("task_scheduler 任务选择语义正确", check_scheduler_task_selection),
    ("CLI 启动与命令目录渲染成功", check_cli_startup),
    ("CLI 冷启动门面惰性导出", check_cli_lazy_facade),
]
