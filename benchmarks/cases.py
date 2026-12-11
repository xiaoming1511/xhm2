# -*- coding: utf-8 -*-
"""基准用例与机器无关的算法性断言。

设计约束（详见 ``docs/BENCHMARKS.md``）：

- 只用 :func:`time.perf_counter`；每项 warmup 后多轮重复，取中位数；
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
import time
import types
from typing import Any, Callable, Dict, List, Optional, Tuple, cast

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from unittest import mock  # noqa: E402

from common import command_catalog, framework_config  # noqa: E402
from common.importer import lazy_module  # noqa: E402
from common.mysql_client import _stream_output_to_file  # noqa: E402
from modules.sql.execute_sql import task_scheduler  # noqa: E402
from modules.tools import del_redis  # noqa: E402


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


class Case:
    """一条基准用例。

    Attributes:
        name: 用例名（也是基线文件的键，改名等同新增用例）。
        description: 人可读说明。
        make: 返回 ``(work, cleanup)`` 的工厂；cleanup 可为 None。
        warmup: 预热轮数。
        repeats: 计时轮数。
        factor: 该用例的阈值倍数（默认 3；纯噪声项可放到 4）。
    """

    def __init__(
        self,
        name: str,
        description: str,
        make: Callable[[], Tuple[Callable[[], Any], Optional[Callable[[], None]]]],
        *,
        warmup: int = 5,
        repeats: int = 21,
        factor: float = 3.0,
    ) -> None:
        self.name = name
        self.description = description
        self.make = make
        self.warmup = warmup
        self.repeats = repeats
        self.factor = factor

    def run(self) -> Dict[str, Any]:
        """执行用例，返回统计结果。"""
        work, cleanup = self.make()
        try:
            samples = _sample(work, self.warmup, self.repeats)
        finally:
            if cleanup is not None:
                cleanup()
        return {
            "name": self.name,
            "description": self.description,
            "factor": self.factor,
            "repeats": self.repeats,
            "median_ms": statistics.median(samples),
            "mean_ms": statistics.fmean(samples),
            "min_ms": min(samples),
            "max_ms": max(samples),
            "stdev_ms": statistics.pstdev(samples) if len(samples) > 1 else 0.0,
            "samples_ms": samples,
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
        repeats=21,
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


#: 全部机器无关断言：名称 -> 检查函数（返回详情字符串，失败抛异常）。
CHECKS: List[Tuple[str, Callable[[], str]]] = [
    ("framework_config 热缓存不重复读盘", check_config_hot_cache),
    ("task_scheduler 追加而非全量重写", check_scheduler_append_only),
    ("lazy_module 二次加载命中缓存", check_lazy_module_cache),
    ("mysql 流式解析结果正确", check_mysql_stream_parse),
    ("del_redis 多节点并行生效", check_del_redis_parallel),
    ("command_catalog 别名解析正确", check_command_catalog_alias),
]
