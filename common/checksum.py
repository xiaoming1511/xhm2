#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文件 MD5 计算与差异比较通用工具（评审 P2-8 统一 beifen/update_xhm 双套实现）。

原实现散落于：
- ``modules/deploy/beifen/beifen_checksum.py``：单文件本地/远程 MD5；
- ``tools/update_xhm.py``（已下线）：目录清单 MD5 + 三路差异比较。

收敛后：
- ``compute_md5`` / ``compute_remote_md5``：单文件 MD5（本地分块 / 远程 ssh md5sum）；
- ``compare_file_lists``：本地/远程清单三路差异（更新/删除/新增）。
"""

import hashlib
import re
import shlex
from typing import Dict, List, Optional, Tuple

from common.utils import run_remote_command, safe_print


def compute_md5(file_path: str, chunk_size: int = 65536) -> Optional[str]:
    """分块计算本地文件 MD5（不整读大文件）。

    Args:
        file_path: 本地文件路径
        chunk_size: 分块字节数（默认 64KB）

    Returns:
        MD5 十六进制串；文件不存在或读取失败返回 None
    """
    try:
        if chunk_size <= 0:
            # OCR 批次二十五：read(0) 立即返回空串，循环不执行，
            # 静默返回空文件 MD5（d41d8cd9...）——比对会得出「内容一致」
            # 的错误结论，必须显式拒绝
            raise ValueError("chunk_size 必须为正整数，实际为 {!r}".format(chunk_size))
        hash_md5 = hashlib.md5()
        with open(file_path, "rb") as handle:
            for chunk in iter(lambda: handle.read(chunk_size), b""):
                hash_md5.update(chunk)
        return hash_md5.hexdigest()
    except (OSError, ValueError) as exc:
        # OCR 批次二十五：补捕 ValueError——FIPS 环境 hashlib.md5() 自身
        # 抛 "unsupported"，与「读取失败返回 None」的契约不一致
        safe_print("[!] 计算本地 MD5 失败（不影响主流程）: {}: {}".format(file_path, exc))
        return None


# 远程 MD5 探测三态：把「文件确实不存在」与「SSH/命令失败」分开。
# 旧实现两者都返回 None，调用方一律当 NEW_FILE 直接覆盖，一次网络抖动就会
# 跳过备份（评审 P1-②）。
MD5_OK = "OK"
MD5_MISSING = "MISSING"
MD5_ERROR = "ERROR"

# 远端文件缺失标记：与 md5 十六进制串不会冲突
_NOFILE_MARKER = "@@XHM_NOFILE@@"
_MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def compute_remote_md5_status(host: str, remote_path: str, user: str,
                              timeout: int = 30) -> Tuple[str, Optional[str]]:
    """探测远端文件状态并计算 MD5（一次 SSH 往返完成）。

    远端脚本：文件存在则输出 md5sum 首列，不存在则输出标记串。这样
    「SSH 失败（success=False）」与「文件不存在（标记串）」可以被区分开。

    Args:
        host: 目标主机 IP/别名
        remote_path: 远端文件路径
        user: SSH 用户
        timeout: 命令超时秒数

    Returns:
        (状态, md5)：状态为 ``MD5_OK`` / ``MD5_MISSING`` / ``MD5_ERROR``；
        md5 仅在 ``MD5_OK`` 时非 None。
    """
    cmd = (
        "if [ -f {path} ]; then "
        "md5sum {path} 2>/dev/null | awk '{{print $1}}'; "
        "else printf '%s\\n' {marker}; fi"
    ).format(path=shlex.quote(remote_path), marker=shlex.quote(_NOFILE_MARKER))
    success, output = run_remote_command(host, cmd, user=user, timeout=timeout)
    if not success:
        return MD5_ERROR, None
    text = (output or "").strip()
    if _NOFILE_MARKER in text:
        return MD5_MISSING, None
    for line in text.splitlines():
        # 兼容 ``md5sum`` 原始输出（含文件名）与 ``awk '{print $1}'`` 两种形态
        fields = line.split()
        if fields and _MD5_RE.match(fields[0]):
            return MD5_OK, fields[0].lower()
    # 文件存在但 md5sum 无输出（权限不足/文件被占用）不能当作「不存在」
    return MD5_ERROR, None


def compute_remote_md5(host: str, remote_path: str, user: str,
                       timeout: int = 30) -> Optional[str]:
    """通过 SSH 计算远端文件 MD5（兼容旧接口）。

    评审 P1-② 后内部改用 :func:`compute_remote_md5_status`；本函数只保留
    「拿到 MD5 或 None」的语义，**不要**用它的 None 判断文件是否存在——
    需要区分时请直接调用三态版本。

    Returns:
        MD5 十六进制串；失败或文件不存在返回 None
    """
    status, md5 = compute_remote_md5_status(host, remote_path, user, timeout=timeout)
    return md5 if status == MD5_OK else None


def compare_file_lists(
    local_files: Dict[str, str],
    remote_files: Dict[str, str],
) -> Tuple[List[str], List[str], List[str]]:
    """比较本地与远程文件 MD5 清单，返回三路差异。

    待下线：当前仓库无调用方（原计划的 ``tools/update_xhm.py`` 已不存在），
    仅为兼容保留；若确认无需求，后续版本将移除。

    Args:
        local_files: {相对路径: md5} 本地清单
        remote_files: {相对路径: md5} 远程清单

    Returns:
        (to_update, to_delete, to_create)：需更新/删除/新增的路径列表

    Raises:
        ValueError: 任一 md5 为 None（哈希失败）时显式报错，
            避免把「哈希失败」静默当作「已变更」进入 to_update。
    """
    to_update: List[str] = []
    to_delete: List[str] = []
    to_create: List[str] = []

    for path, local_md5 in local_files.items():
        # OCR 批次二十八：md5 为 None 说明哈希失败，不能与远端值比较后
        # 静默进入 to_update，必须显式报错。
        if local_md5 is None:
            raise ValueError("本地文件 MD5 未知（哈希失败）: {}".format(path))
        if path in remote_files:
            if remote_files[path] is None:
                raise ValueError("远程文件 MD5 未知（哈希失败）: {}".format(path))
            if local_md5 != remote_files[path]:
                to_update.append(path)
        else:
            to_create.append(path)

    for path in remote_files:
        if path not in local_files:
            to_delete.append(path)

    return to_update, to_delete, to_create
