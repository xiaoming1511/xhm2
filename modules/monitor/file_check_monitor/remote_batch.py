#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文件巡检的远程批量执行（check_files 的远程部分）。

同一台主机上的多条规则拼成**一条 shell 命令**，一次 ``ansible-playbook`` 跑完，
避免 N 条规则拉起 N 次 Ansible（每次 2~5 秒，规则一多就是分钟级）。

命令用 ``@@XHM_RULE_n@@`` / ``@@XHM_FILE@@`` / ``@@XHM_NODIR@@`` 三个 ASCII 标记
分段。选 ASCII 而不是中文，是为了不受终端 GBK 与 ANSI 回调修饰影响：
``debug`` 模块会把 stdout 的换行转义成字面 ``\\n``，解析前统一还原。

本模块被 check_files 以**函数内导入**方式引用（模块级 ``from modules.*`` 在
crontab 脚本模式下不可靠，见 common/code_quality.py 的 P2-14 规则）。
"""

import re
import shlex
from typing import Any, Dict, List, Optional, Tuple

from common.ansible_ops import run_command_on

_RULE_MARK = "@@XHM_RULE_{}@@"
_FILE_MARK = "@@XHM_FILE@@"
_NODIR_MARK = "@@XHM_NODIR@@"
_RULE_RE = re.compile(r"^@@XHM_RULE_(\d+)@@$")


def remote_rule_cmd(index: int, check_dir: str, pattern: str) -> str:
    """构造单条规则的远程命令片段。

    用 find 的 ``-name`` 自己展开通配，因此目录/模式都可以安全 quote，
    不依赖登录 shell 的 glob 展开 —— 原来的 ``ls -1d '<pattern>'`` 被单引号
    包住后通配符不会展开，含 ``*`` 的规则永远返回 0 个文件。

    Args:
        index: 规则下标（结果按它归位）
        check_dir: 被检查目录
        pattern: 文件名模式（已替换过 {date}）

    Returns:
        一段可直接拼接的 shell 命令
    """
    return (
        "echo '{rule}';"
        " if [ -d {dir} ]; then"
        " find {dir} -maxdepth 1 -name {pat} -print 2>/dev/null | sed 's|^|{file}|';"
        " else echo '{nodir}'; fi"
    ).format(
        rule=_RULE_MARK.format(index),
        dir=shlex.quote(check_dir),
        pat=shlex.quote(pattern),
        file=_FILE_MARK,
        nodir=_NODIR_MARK,
    )


def build_batch_cmd(entries: List[Tuple[int, str, str]]) -> str:
    """把多条 (下标, 目录, 模式) 拼成一条远程命令。"""
    return " ; ".join(remote_rule_cmd(*entry) for entry in entries)


def _clean_output_line(raw_line: str) -> str:
    """去掉 Ansible 回调给输出行加的 YAML/JSON 修饰（缩进、引号、逗号）。"""
    line = raw_line.strip()
    if line.startswith("- "):
        line = line[2:].strip()
    return line.strip('"').rstrip(",").strip()


def parse_batch_output(out: str) -> Dict[int, Dict[str, Any]]:
    """解析批量远程输出，返回 ``{规则下标: {"files": [...], "nodir": bool}}``。

    Args:
        out: ansible-playbook 的 stdout

    Returns:
        按规则下标归类的结果；未出现的下标不在返回值中
    """
    text = out.replace("\\n", "\n").replace('\\"', '"')
    sections: Dict[int, Dict[str, Any]] = {}
    current: Optional[int] = None

    for raw_line in text.splitlines():
        line = _clean_output_line(raw_line)
        match = _RULE_RE.match(line)
        if match:
            current = int(match.group(1))
            sections.setdefault(current, {"files": [], "nodir": False})
            continue
        if current is None:
            continue
        if line == _NODIR_MARK:
            sections[current]["nodir"] = True
        elif line.startswith(_FILE_MARK):
            path = line[len(_FILE_MARK):].strip()
            if path:
                sections[current]["files"].append(path)
    return sections


def check_remote_batch(target: str, items: List[Tuple[int, Dict[str, Any]]],
                       quiet: bool = False) -> Dict[int, Tuple[List[str], Optional[str]]]:
    """一次 Ansible 调用检查同一主机上的多条规则。

    Args:
        target: 清单主机名（经 resolve_host_target 解析过）
        items: [(规则下标, 上下文)]，上下文需含 check_dir / pattern
        quiet: 不打印命令行（JSON 输出模式）

    Returns:
        ``{规则下标: (文件列表, 错误信息)}``；错误信息为 None 表示检查成功
    """
    entries = [(index, context["check_dir"], context["pattern"])
               for index, context in items]
    ok, out = run_command_on(target, build_batch_cmd(entries), quiet=quiet)
    if not ok:
        detail = out.strip()[:200] or "无输出（检查 ansible-playbook 是否可用、目标机是否可达）"
        err = "Ansible 执行失败: {}".format(detail)
        return {index: ([], err) for index, _ in items}

    sections = parse_batch_output(out)
    if not sections:
        # 命令跑通但一个标记都没有：多半是 playbook 的 debug 结果被回调隐藏
        # （ansible.cfg display_ok_hosts=no，需要 remote_command.yml 里的
        # changed_when: true），或 extra vars 没有完整送达。
        detail = " ".join(out.split())[:200] or "(stdout 为空)"
        err = ("ansible 输出中未出现分段标记（核对 remote_command.yml 的 "
               "changed_when 与 ansible.cfg display_ok_hosts）；原始输出: {}".format(detail))
        return {index: ([], err) for index, _ in items}

    results: Dict[int, Tuple[List[str], Optional[str]]] = {}
    for index, _context in items:
        section = sections.get(index)
        if section is None:
            results[index] = ([], "该规则未获取到远程输出（命令拼接或分段标记异常）")
        elif section["nodir"]:
            results[index] = ([], "目录不可达")
        else:
            results[index] = (section["files"], None)
    return results
