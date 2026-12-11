#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对代表性基准用例做一次 cProfile 剖析。

用法（仓库根目录）::

    # 剖析默认的 4 条代表性用例
    python3 -m benchmarks.profile

    # 指定输出目录 / 展示条数
    python3 -m benchmarks.profile --output-dir benchmarks/profiles --top 25

    # 追加 Markdown 到 GitHub Actions job summary
    python3 -m benchmarks.profile --summary "$GITHUB_STEP_SUMMARY"

本模块不参与默认单测与 PR 门禁，由 ``.github/workflows/perf-scheduled.yml``
定期执行：先跑 ``benchmarks.run`` 对比基线，再对代表性用例做一次剖析，把
``*.prof`` / ``*.txt`` 与 Markdown 摘要上传为 artifact。CLI 启动类用例通过
子进程执行，cProfile 捕获不到子进程内部，故不在默认剖析集合内。
"""

from __future__ import annotations

import argparse
import cProfile
import io
import os
import pstats
import re
import sys
from typing import Any, Dict, List, Optional, cast

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from benchmarks.cases import CASES, Case  # noqa: E402

#: 默认剖析的代表性用例：配置缓存、任务调度、报表生成、gonghao 扫描。
DEFAULT_CASES: List[str] = [
    "framework_config.get.scalar x1000",
    "task_scheduler.should_run_task x3",
    "report.dpzs_generate_5k",
    "gonghao.analyze_realtime_20k",
]

# pstats 统计元组下标：0=cc, 1=nc, 2=tt, 3=ct, 4=callers
_CUMTIME_INDEX = 3


def _slug(name: str) -> str:
    """把用例名转成文件名安全的短横线/下划线形式。"""
    return re.sub(r"[^0-9A-Za-z]+", "_", name).strip("_").lower()


def _find_case(name: str) -> Case:
    """按名称查找用例；未知名称直接退出（避免静默剖析错对象）。"""
    for case in CASES:
        if case.name == name:
            return case
    raise SystemExit(
        "未知用例: {}（可用: {}）".format(name, ", ".join(case.name for case in CASES))
    )


def _profile(case: Case) -> pstats.Stats:
    """预热一次后，用 cProfile 记录一次完整执行。"""
    profiler = cProfile.Profile()
    work, cleanup = case.make()
    try:
        work()  # 预热：排除首次导入/建目录等一次性开销
        profiler.runcall(work)
    finally:
        if cleanup is not None:
            cleanup()
    return pstats.Stats(profiler)


def _top_rows(stats: pstats.Stats, top: int) -> List[Dict[str, str]]:
    """按累计耗时取前 ``top`` 个函数，返回可直接格式化/序列化的行。"""
    # pstats 在 typeshed 中未暴露 stats/stream 属性，运行时存在，按 Any 访问。
    items = sorted(
        cast(Any, stats).stats.items(),
        key=lambda item: item[1][_CUMTIME_INDEX],
        reverse=True,
    )
    rows: List[Dict[str, str]] = []
    for (filename, lineno, func), (_cc, nc, tt, ct, _callers) in items[:top]:
        rows.append(
            {
                "func": func,
                "file": os.path.basename(filename),
                "line": str(lineno),
                "calls": str(nc),
                "tottime_ms": "{:.3f}".format(tt * 1000.0),
                "cumtime_ms": "{:.3f}".format(ct * 1000.0),
            }
        )
    return rows


def _write_text(path: str, stats: pstats.Stats, top: int) -> None:
    """写出人类可读的 pstats 文本（累计/自身耗时两张榜）。"""
    stream = io.StringIO()
    mutable = cast(Any, stats)
    mutable.stream = stream
    stream.write("== top {} by cumulative time ==\n".format(top))
    mutable.sort_stats("cumulative").print_stats(top)
    stream.write("\n== top {} by tottime ==\n".format(top))
    mutable.sort_stats("tottime").print_stats(top)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(stream.getvalue())


def _summary_markdown(entries: List[Dict[str, Any]], top: int) -> str:
    """生成 GitHub Actions job summary 用的 Markdown。"""
    lines = ["## Scheduled performance profile", ""]
    lines.append(
        "cProfile on representative benchmark cases; full output is uploaded as an artifact."
    )
    lines.append("")
    for entry in entries:
        lines.append("### {}".format(entry["case"]))
        lines.append("")
        lines.append("| Function | File | Calls | tottime (ms) | cumtime (ms) |")
        lines.append("| --- | --- | ---: | ---: | ---: |")
        for row in entry["rows"]:
            lines.append(
                "| `{func}` | `{file}:{line}` | {calls} | {tottime_ms} | {cumtime_ms} |".format(
                    **row
                )
            )
        lines.append("")
    lines.append("Showing top {} functions by cumulative time per case.".format(top))
    lines.append("")
    return "\n".join(lines)


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """解析命令行参数。"""
    parser = argparse.ArgumentParser(description="对代表性基准用例做 cProfile 剖析")
    parser.add_argument(
        "--output-dir",
        default=os.path.join(_ROOT, "benchmarks", "profiles"),
        help="剖析产物输出目录（默认 benchmarks/profiles）",
    )
    parser.add_argument("--top", type=int, default=20, help="每个用例展示的函数条数（默认 20）")
    parser.add_argument(
        "--case",
        action="append",
        default=None,
        help="只剖析指定用例（可重复；默认使用内置的 4 条代表性用例）",
    )
    parser.add_argument("--summary", default="", help="把 Markdown 报告追加到该文件")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    """执行剖析并写出产物，返回进程退出码。"""
    args = _parse_args(argv)
    os.makedirs(args.output_dir, exist_ok=True)

    selected: List[str] = args.case or DEFAULT_CASES
    entries: List[Dict[str, Any]] = []
    for name in selected:
        case = _find_case(name)
        stats = _profile(case)
        slug = _slug(name)
        prof_path = os.path.join(args.output_dir, slug + ".prof")
        txt_path = os.path.join(args.output_dir, slug + ".txt")
        stats.dump_stats(prof_path)
        _write_text(txt_path, stats, args.top)
        rows = _top_rows(stats, args.top)
        entries.append(
            {"case": name, "slug": slug, "prof": prof_path, "txt": txt_path, "rows": rows}
        )
        print("profiled {} -> {}".format(name, txt_path))
        for row in rows[:3]:
            print(
                "  {cumtime_ms:>10}ms cum  {tottime_ms:>10}ms tot  {calls:>8} calls  "
                "{func} ({file}:{line})".format(**row)
            )

    markdown = _summary_markdown(entries, args.top)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as handle:
            handle.write(markdown)
    return 0


if __name__ == "__main__":
    sys.exit(main())
