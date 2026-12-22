#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""性能基准回归套件入口。

用法（仓库根目录）::

    # 仅报告（不比对基线）
    python3 -m benchmarks.run

    # 与基线比对，超出阈值则退出码 1
    python3 -m benchmarks.run --baseline benchmarks/baseline.json

    # 输出 JSON / 写入 GitHub Actions job summary
    python3 -m benchmarks.run --json benchmarks/results.json --summary "$GITHUB_STEP_SUMMARY"

    # 从当前运行结果生成基线文件（应在 ubuntu runner 上执行，见 docs/BENCHMARKS.md）
    python3 -m benchmarks.run --write-baseline benchmarks/baseline.json

判定规则（抗抖动）：

- 每项做两次独立 pass，每次 warmup 后多轮重复取中位数，判定/报告值取
  两次中位数中的较小者（min-of-two），压低单次整段抖动造成的误报；
- 只有 ``median > baseline * factor`` **且** 绝对增量 ``> min-delta-ms``
  （默认 1ms）才判为回归——微基准噪声不足以让 job 变红；
- ``factor`` 默认 3，基线可为单个用例覆盖（fsync 类纯噪声项用 4）；
- 机器无关的算法性断言（缓存命中、追加式写入、并行加速比）始终参与判定，
  不受上述绝对阈值保护。

本模块只用标准库，不新增运行时依赖。
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import platform
import sys
from typing import Any, Dict, List, Optional, cast

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from benchmarks.cases import CASES, CHECKS  # noqa: E402

#: 绝对增量门槛（毫秒）：低于它即使超过倍数阈值也不判失败。
DEFAULT_MIN_DELTA_MS = 1.0
#: 默认倍数阈值。
DEFAULT_FACTOR = 3.0


def _environment() -> Dict[str, str]:
    """采集运行环境信息（写入报告与基线元数据）。"""
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor() or "unknown",
    }


def _run_checks() -> List[Dict[str, Any]]:
    """执行机器无关断言，返回结果列表。"""
    results: List[Dict[str, Any]] = []
    for name, check in CHECKS:
        try:
            detail = check()
        # 断言失败/环境异常都视为检查失败，但不能中断后续检查。
        except Exception as exc:
            results.append({"name": name, "passed": False, "detail": str(exc)})
        else:
            results.append({"name": name, "passed": True, "detail": detail})
    return results


def _run_cases() -> List[Dict[str, Any]]:
    """执行全部基准用例，返回统计结果列表。"""
    return [case.run() for case in CASES]


def _load_baseline(path: str) -> Optional[Dict[str, Any]]:
    """读取基线文件；显式传入但不可读时抛错（避免把门禁静默关掉）。"""
    if not path:
        return None
    with open(path, encoding="utf-8") as handle:
        return cast(Dict[str, Any], json.load(handle))


def _compare(
    results: List[Dict[str, Any]],
    baseline: Dict[str, Any],
    factor_default: float,
    min_delta_ms: float,
) -> List[Dict[str, Any]]:
    """逐项与基线比较，返回带状态的行。

    状态：
        ok         未超过阈值
        REGRESSED  超过倍数阈值且绝对增量超过门槛（job 失败）
        new        基线中没有该用例
    """
    baseline_cases = baseline.get("cases", {}) or {}
    rows: List[Dict[str, Any]] = []
    for result in results:
        name = result["name"]
        base = baseline_cases.get(name)
        if not isinstance(base, dict) or "median_ms" not in base:
            rows.append({"name": name, "status": "new", "baseline_ms": None, "ratio": None})
            continue
        baseline_ms = float(base["median_ms"])
        factor = float(base.get("factor", factor_default))
        median_ms = float(result["median_ms"])
        delta_ms = median_ms - baseline_ms
        ratio = (median_ms / baseline_ms) if baseline_ms > 0 else None
        regressed = median_ms > baseline_ms * factor and delta_ms > min_delta_ms
        rows.append(
            {
                "name": name,
                "status": "REGRESSED" if regressed else "ok",
                "baseline_ms": baseline_ms,
                "ratio": ratio,
                "delta_ms": delta_ms,
                "factor": factor,
            }
        )
    return rows


def _format_ms(value: Optional[float]) -> str:
    """格式化毫秒值（None 显示为 '-'）。"""
    if value is None:
        return "-"
    return "{:.6f}".format(value)


def _format_kib(value: Optional[float]) -> str:
    """格式化内存峰值（KiB；None 显示为 '-'，仅报告不参与门禁）。"""
    if value is None:
        return "-"
    return "{:.1f}".format(value)


def _print_checks(checks: List[Dict[str, Any]]) -> None:
    """在终端打印算法性断言结果。"""
    print("\n== 算法性断言（机器无关） ==")
    for check in checks:
        status = "PASS" if check["passed"] else "FAIL"
        print("  [{}] {}: {}".format(status, check["name"], check["detail"]))


def _print_table(results: List[Dict[str, Any]], comparison: List[Dict[str, Any]]) -> None:
    """在终端打印耗时表（peak 仅为报告值）。"""
    compare_by_name = {row["name"]: row for row in comparison}
    header = "{:<38} {:>12} {:>10} {:>10} {:>10} {:>12} {:>10} {:>8}  {}".format(
        "case", "median(ms)", "min", "max", "stdev", "peak(KiB)", "baseline", "ratio", "status"
    )
    print("\n== 基准耗时 ==")
    print(header)
    print("-" * len(header))
    for result in results:
        row = compare_by_name.get(result["name"], {})
        ratio = row.get("ratio")
        print(
            "{:<38} {:>12} {:>10} {:>10} {:>10} {:>12} {:>10} {:>8}  {}".format(
                result["name"],
                _format_ms(result["median_ms"]),
                _format_ms(result["min_ms"]),
                _format_ms(result["max_ms"]),
                _format_ms(result["stdev_ms"]),
                _format_kib(result.get("peak_kib")),
                _format_ms(row.get("baseline_ms")),
                "{:.2f}x".format(ratio) if ratio is not None else "-",
                row.get("status", "-"),
            )
        )


def _summary_markdown(
    env: Dict[str, str],
    checks: List[Dict[str, Any]],
    results: List[Dict[str, Any]],
    comparison: List[Dict[str, Any]],
    baseline_path: str,
    min_delta_ms: float,
) -> str:
    """生成 GitHub Actions job summary 用的 Markdown。"""
    lines = ["## Performance benchmark", ""]
    lines.append(
        "Environment: Python {python}, {platform}".format(
            python=env["python"], platform=env["platform"]
        )
    )
    lines.append("")
    lines.append("### Algorithmic checks")
    lines.append("")
    lines.append("| Check | Result | Detail |")
    lines.append("| --- | --- | --- |")
    for check in checks:
        lines.append(
            "| {} | {} | {} |".format(
                check["name"],
                "PASS" if check["passed"] else "**FAIL**",
                str(check["detail"]).replace("|", "\\|"),
            )
        )
    lines.append("")
    lines.append("### Timings")
    lines.append("")
    compare_by_name = {row["name"]: row for row in comparison}
    lines.append(
        "| Case | median (ms) | min | max | stdev | peak (KiB) | baseline (ms) | ratio | status |"
    )
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |")
    for result in results:
        row = compare_by_name.get(result["name"], {})
        ratio = row.get("ratio")
        lines.append(
            "| {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
                result["name"],
                _format_ms(result["median_ms"]),
                _format_ms(result["min_ms"]),
                _format_ms(result["max_ms"]),
                _format_ms(result["stdev_ms"]),
                _format_kib(result.get("peak_kib")),
                _format_ms(row.get("baseline_ms")),
                "{:.2f}x".format(ratio) if ratio is not None else "-",
                row.get("status", "-"),
            )
        )
    lines.append("")
    lines.append(
        "`median (ms)` 为两次独立 pass 中位数中的较小者（min-of-two，各自 warmup 后多轮"
        "重复取中位数）；两次中位数见 `results.json` 的 `pass_medians` 字段。"
    )
    lines.append("")
    lines.append(
        "`peak (KiB)` 由 tracemalloc 在计时样本之外单独测量，仅统计 Python 分配，"
        "**不参与回归判定**；子进程用例（CLI 启动）记为 `-`。"
    )
    lines.append("")
    if baseline_path:
        lines.append(
            "Baseline: `{}`; gate: median > baseline × factor **and** delta > {:.3g}ms.".format(
                baseline_path, min_delta_ms
            )
        )
    else:
        lines.append("Report-only run: no baseline comparison.")
    lines.append("")
    return "\n".join(lines)


def _write_json(
    path: str,
    env: Dict[str, str],
    checks: List[Dict[str, Any]],
    results: List[Dict[str, Any]],
    comparison: List[Dict[str, Any]],
) -> None:
    """写出完整结果 JSON。"""
    payload = {
        "schema_version": 1,
        "metadata": {
            "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "environment": env,
        },
        "checks": checks,
        "cases": results,
        "comparison": comparison,
    }
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _write_baseline(path: str, env: Dict[str, str], results: List[Dict[str, Any]]) -> None:
    """把当前运行结果写成基线文件。

    注意：基线必须来自目标 CI runner（ubuntu-22.04 / Python 3.13.17）的实测值，
    不要在开发机上生成后直接提交，否则阈值会按本地机器速度漂移。

    ``peak_kib`` 可选写入（仅作参考，不参与门禁）；测量失败的用例不写该字段。
    """
    cases: Dict[str, Dict[str, Any]] = {}
    for result in results:
        entry: Dict[str, Any] = {
            "median_ms": round(float(result["median_ms"]), 9),
            "factor": result["factor"],
        }
        peak_kib = result.get("peak_kib")
        if peak_kib is not None:
            entry["peak_kib"] = round(float(peak_kib), 3)
        cases[result["name"]] = entry
    payload = {
        "schema_version": 1,
        "metadata": {
            "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "environment": env,
            "method": (
                "min of two independent passes; each pass is the median of repeated runs "
                "after warmup; generated from a GitHub Actions "
                "ubuntu-22.04 / Python 3.13.17 benchmark job"
            ),
        },
        "cases": cases,
    }
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """解析命令行参数。"""
    parser = argparse.ArgumentParser(description="xhm 性能基准回归套件")
    parser.add_argument("--baseline", default="", help="基线 JSON 路径；提供时启用阈值门禁")
    parser.add_argument("--json", default="", help="把完整结果写到该 JSON 文件")
    parser.add_argument(
        "--summary", default="", help="把 Markdown 报告追加到该文件（GITHUB_STEP_SUMMARY）"
    )
    parser.add_argument(
        "--write-baseline",
        default="",
        help="把当前结果写成基线文件（应在 ubuntu runner 上执行）",
    )
    parser.add_argument(
        "--factor", type=float, default=DEFAULT_FACTOR, help="默认倍数阈值（默认 3.0）"
    )
    parser.add_argument(
        "--min-delta-ms",
        type=float,
        default=DEFAULT_MIN_DELTA_MS,
        help="绝对增量门槛（毫秒，默认 1.0）",
    )
    parser.add_argument("--list", action="store_true", help="只列出用例，不执行")
    return parser.parse_args(argv)


def _list_cases() -> int:
    """``--list``：只打印用例名与说明，不执行任何基准。"""
    for case in CASES:
        print("{}: {}".format(case.name, case.description))
    return 0


def _print_environment(env: Dict[str, str]) -> None:
    """打印运行环境与规模，作为报告开头。"""
    print("== 环境 ==")
    print("  Python {} / {}".format(env["python"], env["platform"]))
    print("  用例数 {}，断言数 {}".format(len(CASES), len(CHECKS)))


def _print_failures(
    regressions: List[Dict[str, Any]], failed_checks: List[Dict[str, Any]], min_delta_ms: float
) -> None:
    """打印性能回归与算法性断言失败；都为空时不输出任何内容。"""
    if regressions:
        print("\n[!] 性能回归（median > baseline × factor 且增量 > {}ms）:".format(min_delta_ms))
        for row in regressions:
            print(
                "  - {name}: {median:.6f}ms > baseline {base:.6f}ms × {factor:g}".format(
                    name=row["name"],
                    median=row["baseline_ms"] * (row["ratio"] or 1.0),
                    base=row["baseline_ms"],
                    factor=row["factor"],
                )
            )
    if failed_checks:
        print("\n[!] 算法性断言失败: {}".format("; ".join(c["name"] for c in failed_checks)))


def _write_reports(
    args: argparse.Namespace,
    env: Dict[str, str],
    checks: List[Dict[str, Any]],
    results: List[Dict[str, Any]],
    comparison: List[Dict[str, Any]],
) -> None:
    """按开关分别落盘 JSON / 基线 / Markdown summary。"""
    if args.json:
        _write_json(args.json, env, checks, results, comparison)
    if args.write_baseline:
        _write_baseline(args.write_baseline, env, results)
    if args.summary:
        markdown = _summary_markdown(
            env, checks, results, comparison, args.baseline, args.min_delta_ms
        )
        with open(args.summary, "a", encoding="utf-8") as handle:
            handle.write(markdown)


def main(argv: Optional[List[str]] = None) -> int:
    """执行基准/断言/比对，返回进程退出码。"""
    args = _parse_args(argv)
    if args.list:
        return _list_cases()

    env = _environment()
    _print_environment(env)

    checks = _run_checks()
    results = _run_cases()
    baseline = _load_baseline(args.baseline)
    comparison = _compare(results, baseline, args.factor, args.min_delta_ms) if baseline else []

    _print_checks(checks)
    _print_table(results, comparison)

    failed_checks = [check for check in checks if not check["passed"]]
    regressions = [row for row in comparison if row["status"] == "REGRESSED"]
    _print_failures(regressions, failed_checks, args.min_delta_ms)

    _write_reports(args, env, checks, results, comparison)

    return 1 if (failed_checks or regressions) else 0


if __name__ == "__main__":
    sys.exit(main())
