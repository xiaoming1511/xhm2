#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运行环境自检（``xhm env``）。

替代已删除的 ``bin/setup.sh``：**只读检查、不写任何文件**。原来 setup.sh 会把
7 个 ansible 转接脚本写进 ``bin/ansible-bin`` 并前置 PATH，这与
``framework.yaml ansible.*_bin`` + ``/projects/venvs/ansible-current`` 软链叠加成
三套并行机制，PATH 顺序一变就静默跑错版本，因此统一收敛到「配置 + 软链」一条路。

自检覆盖 setup.sh 里仍有价值的部分：

1. 仓库根与 framework.yaml 是否存在（决定所有路径派生）
2. 解释器版本与 PyYAML（inventory 解析依赖）
3. UTF-8 locale 是否可用（ansible-core 2.x 硬性要求，GBK 终端下必查）
4. ``ansible-playbook`` / ``ansible-inventory`` 是否可执行、版本是否 ≥ 2.9
5. 清单能否解析、组数与主机数
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import unicodedata
from typing import Optional, Tuple

from common.ansible_ops import get_ansible_bin, get_ansible_env, get_inventory_file
from common.exceptions import XhmError

# 结果三元组：(是否通过, 标签, 说明)；通过为 None 表示「警告但不算失败」
_Result = Tuple[Optional[bool], str, str]


def _pad(text: str, width: int) -> str:
    """按终端显示宽度右补空格（中文/全角记 2 列）。"""
    shown = sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)
    return text + " " * max(0, width - shown)


def _check_repo() -> _Result:
    """检查仓库根与 framework.yaml。"""
    from common.paths import get_repo_root

    root = get_repo_root()
    if not os.path.isfile(os.path.join(root, "framework.yaml")):
        return False, "仓库根", "{}（缺少 framework.yaml）".format(root)
    return True, "仓库根", root


def _check_python() -> _Result:
    """检查解释器版本与 PyYAML 可用性。"""
    version = "{}.{}.{}".format(*sys.version_info[:3])
    if sys.version_info < (3, 13, 17):
        return False, "解释器", "{}（需要 3.13.17+）".format(version)
    try:
        # 真的导入一次，才能发现「装了 PyYAML 但 C 扩展损坏」这类半坏环境；
        # importlib.util.find_spec 只查得到元数据，查不出加载失败。
        import yaml  # noqa: F401
    except ImportError:
        return False, "解释器", "{}（缺少 PyYAML，清单无法解析）".format(version)
    return True, "解释器", "{} ({})".format(version, sys.executable)


def _check_locale() -> _Result:
    """检查生效 locale 是否为 UTF-8（ansible-core 2.x 启动即校验）。

    OCR 批次三十：探测环境改由 ``get_ansible_env()`` 构造，与本框架实际
    交给 ansible 的环境完全一致——它「仅在生效 locale 非 UTF-8 时才注入
    C.UTF-8」。原实现无条件强制 LC_ALL/LANG=C.UTF-8，在当前 locale 已是
    UTF-8（如 en_US.UTF-8）但系统未装 C.UTF-8 的主机上会误报 FAIL，
    而 ansible 实际运行完全正常；且原先并没有验证 ansible 真正拿到的环境。
    """
    probe = "import locale;print(locale.getpreferredencoding(False))"
    env = get_ansible_env()
    effective = env.get("LC_ALL") or env.get("LC_CTYPE") or env.get("LANG") or "(未设置)"
    try:
        proc = subprocess.run(
            [sys.executable, "-c", probe], env=env, capture_output=True, timeout=15, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "UTF-8 locale", "探测失败: {}".format(exc)
    text = (proc.stdout or b"").decode("utf-8", "replace").strip()
    if "UTF-8" in text.upper():
        return (
            True,
            "UTF-8 locale",
            "生效 locale {} -> {}（与 ansible 子进程一致）".format(
                effective, text.strip() or "UTF-8"
            ),
        )
    return (
        False,
        "UTF-8 locale",
        "生效 locale {} 的编码为 {}（非 UTF-8）".format(effective, text or "(空)"),
    )


def _ansible_version(binary: str) -> tuple[bool, str]:
    """取 ansible 可执行文件 ``--version`` 首行。

    Returns:
        (成功与否, 版本首行或错误描述)。评审：失败不能把错误文本当版本行
        返回——错误串里常带版本形路径（如 Permission denied:
        '/opt/ansible-2.21.5/bin/...'），无锚点的版本正则会从路径里提出
        "2.21" 当有效版本，把不可执行的二进制报成 OK。
    """
    try:
        proc = subprocess.run(
            [binary, "--version"],
            env=get_ansible_env(),
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "调用失败: {}".format(exc)
    if proc.returncode != 0:
        err_first = (
            (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines() or ["(无 stderr)"]
        )[0]
        return False, "退出码 {}，{}".format(proc.returncode, err_first)
    out = (proc.stdout or b"").decode("utf-8", "replace").strip()
    return True, (out.splitlines()[0] if out else "(无输出)")


def _parse_version(text: str) -> tuple[int, int] | None:
    """从版本行里提取 (主版本, 次版本)；解析不到返回 None。"""
    match = re.search(r"(\d+)\.(\d+)\.\d+", text or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _check_ansible(kind: str) -> _Result:
    """检查单个 ansible 可执行文件是否存在且版本可用。"""
    name = "ansible-{}".format(kind)
    binary = get_ansible_bin(kind)
    if not os.path.isfile(binary) and "/" in binary:
        return False, name, "{}（文件不存在，检查 ansible-current 软链）".format(binary)
    if "/" in binary and not os.access(binary, os.X_OK):
        return False, name, "{}（无执行权限）".format(binary)

    ok_version, headline = _ansible_version(binary)
    if not ok_version:
        return False, name, "{}（{}）".format(binary, headline)
    parsed = _parse_version(headline)
    if parsed is None:
        return False, name, "{}（无法识别版本：{}）".format(binary, headline)
    if parsed < (2, 9):
        return False, name, "{}（{}，低于 2.9，不认 ansible.builtin.*）".format(binary, headline)

    # OCR 批次三十：binary 可能是 get_ansible_bin 的 PATH 回退裸名——
    # 直接 realpath 会按 cwd 解析出 /cwd/<name> 的假路径。先用 shutil.which
    # 按 PATH 解析出绝对路径再取真实目标；显式路径（含 /）原样处理。
    resolved = binary if "/" in binary else (shutil.which(binary) or binary)
    real = os.path.realpath(resolved)
    detail = binary if real == binary else "{} -> {}".format(binary, real)
    return True, name, "{}（{}）".format(detail, headline)


def _check_inventory() -> _Result:
    """检查清单文件存在且能被框架解析。"""
    path = get_inventory_file()
    if not os.path.isfile(path):
        return False, "清单", "{}（不存在；框架只认 hosts.yml）".format(path)
    try:
        from common.inventory_utils import get_raw_inventory

        raw = get_raw_inventory()
        groups = len(raw.get("hosts_by_group") or {})
        hosts = len(raw.get("hosts") or {})
    except (ImportError, XhmError, OSError, ValueError, TypeError, KeyError) as exc:
        return False, "清单", "{}（解析失败: {}）".format(path, exc)
    if hosts == 0:
        return False, "清单", "{}（解析出 0 台主机）".format(path)
    return True, "清单", "{}（{} 组 / {} 主机）".format(os.path.basename(path), groups, hosts)


def collect() -> list[_Result]:
    """依次执行全部自检项。"""
    return [
        _check_repo(),
        _check_python(),
        _check_locale(),
        _check_ansible("playbook"),
        _check_ansible("inventory"),
        _check_inventory(),
    ]


def run(argv: list[str] | None = None) -> int:
    """``xhm env`` 入口：打印自检表，全部通过返回 0，否则 1。

    Args:
        argv: 预留参数（当前忽略，``-h`` 也直接跑检查）

    Returns:
        进程退出码
    """
    del argv
    results = collect()
    print("[*] 运行环境自检")
    for ok, name, detail in results:
        tag = "OK" if ok else ("!!" if ok is None else "FAIL")
        print("  {:<7}{}: {}".format("[{}]".format(tag), _pad(name, 18), detail))

    failed = [name for ok, name, _ in results if ok is False]
    if failed:
        print("[!] 未通过: {}".format(", ".join(failed)))
        return 1
    print("[+] 环境检查通过")
    return 0
