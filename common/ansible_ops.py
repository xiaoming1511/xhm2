#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ansible_ops.py - Ansible 远程操作封装

通过 Ansible 模块实现远程主机操作，所有操作在 132 控制机执行，
审计记录为 Ansible 模块操作（非直接 SSH/rm/scp/tar 命令）。

支持的场景：
  1. 远程命令执行（command）
  2. 配置文件修改（config）
  3. 文件拉取到本地（fetch）
  4. 跨主机文件传输（copy，通过控制机中转）
  5. 远程文件清理（clean，使用 file 模块）
  6. 远程文件压缩（archive，使用 archive 模块）
"""

import fnmatch
import json
import os
import posixpath
import shutil
from typing import Any, Dict, List, Optional, Tuple

from common.framework_config import get as get_config
from common.paths import get_playbook_path
from common.utils import run_command_rc, safe_print

# ansible 可执行文件名：多版本共存时由 framework.yaml ansible.*_bin 固定版本
_BIN_KEYS = {
    "playbook": ("playbook_bin", "ansible-playbook"),
    "inventory": ("inventory_bin", "ansible-inventory"),
}


# ============ Playbook 操作注册表（扩展点） ============
#
# 操作名 -> playbook 文件名。**新增一种远程操作时只在这里登记一行**
# （或调用 register_playbook），不需要改本模块的调用链、也不需要改
# xhm/remote_cmd.py —— 后者直接复用这里的登记表。
#
# 注：``fetch`` 与 ``copy`` 复用同一个 ``remote_copy.yml``，只是 extra_vars 不同，
# 因此登记的是「操作名」而不是「playbook 名」。
PLAYBOOK_FILES: Dict[str, str] = {
    "command": "remote_command.yml",
    "config": "remote_config.yml",
    "fetch": "remote_copy.yml",
    "copy": "remote_copy.yml",
    "clean": "remote_clean.yml",
    "archive": "remote_archive.yml",
}


def register_playbook(op: str, filename: str, *, replace: bool = False) -> None:
    """登记（或替换）一种远程操作对应的 playbook 文件名。

    Args:
        op: 操作名（``_run_playbook`` 的第一个参数）
        filename: ``ansible/`` 下的 playbook 文件名，如 ``remote_command.yml``
        replace: 已存在同名操作时是否覆盖

    Raises:
        ValueError: 操作名/文件名为空，或重名且 ``replace=False``
    """
    name = str(op or "").strip()
    target = str(filename or "").strip()
    if not name or not target:
        raise ValueError("register_playbook: 操作名与文件名都不能为空")
    if name in PLAYBOOK_FILES and not replace:
        raise ValueError(
            "register_playbook: 操作 {} 已登记为 {}（如需覆盖请传 replace=True）".format(
                name, PLAYBOOK_FILES[name]))
    PLAYBOOK_FILES[name] = target


def available_playbook_ops() -> List[str]:
    """返回已登记的远程操作名（排序后，便于提示与自检）。"""
    return sorted(PLAYBOOK_FILES)


def get_playbook_op_path(op: str) -> str:
    """返回某个操作对应的 playbook 绝对路径。

    **每次调用实时解析**（不缓存）：playbook 路径由仓库根派生，配置热加载
    （``refresh_runtime_config``）后无需额外失效逻辑，也就不存在「缓存忘了刷
    新导致读到旧项目 playbook」的可能。

    Args:
        op: 已登记的操作名

    Returns:
        绝对路径；操作未登记时返回空字符串
    """
    filename = PLAYBOOK_FILES.get(op)
    if not filename:
        return ""
    return get_playbook_path(filename)


def refresh_runtime_config() -> None:
    """配置热加载钩子（保持向后兼容）。

    历史实现缓存了 ``_PLAYBOOKS`` 字典，热加载后需要重建；现在
    :func:`get_playbook_op_path` 每次实时解析，这里已无缓存可刷，
    仅保留函数以兼容 ``common/framework_config.py`` 的统一刷新清单。
    """


def is_executable(name: str) -> bool:
    """判断 ansible 可执行文件是否可用。

    含路径分隔符时按文件判断（软链入口 /projects/venvs/ansible-current/bin/...），
    裸命令名则查 PATH。
    """
    if not name:
        return False
    if "/" in name or "\\" in name:
        return os.path.isfile(name) and os.access(name, os.X_OK)
    return shutil.which(name) is not None


# 兼容内部旧引用
_is_executable = is_executable


def get_ansible_bin(kind: str = "playbook") -> str:
    """返回 ansible 可执行文件（``playbook`` 或 ``inventory``）。

    生产控制机常有多套 ansible 并存（``/projects/venvs/ansible221`` 与系统自带
    旧版）。这里只认 framework.yaml 里配置的**版本目录软链入口**
    （默认 ``/projects/venvs/ansible-current/bin/ansible-playbook``），
    切换版本时改软链目标即可，配置与代码都不动；配置的名字若不存在，
    回退到 PATH 默认名，保证换机器部署不会整条链路不可用。
    """
    key, fallback = _BIN_KEYS.get(kind, _BIN_KEYS["playbook"])
    try:
        configured = str(get_config("ansible", key, "") or "").strip()
    except (TypeError, ValueError):
        configured = ""
    for candidate in (configured, fallback):
        if is_executable(candidate):
            return candidate
    return configured or fallback


def _is_utf8_locale(value: str) -> bool:
    """判断 locale 字符串是否为 UTF-8。"""
    text = (value or "").lower()
    return "utf-8" in text or "utf8" in text


def get_ansible_env(base: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """构造 ansible 子进程的环境变量。

    走版本目录软链后不再经过 ``/home/wasadmin/bin/ansible-playbook221`` 那类
    wrapper，wrapper 原先负责的两件事必须在这里补回，否则会直接跑不起来：

    - ``LC_ALL``：ansible-core 2.21 启动即校验 ``locale.getpreferredencoding()``，
      非 UTF-8 会报 ``Ansible requires the locale encoding to be UTF-8``。
      生产终端是 GBK，所以这里**检测到非 UTF-8 就强制改成 C.UTF-8**（不是
      setdefault —— LC_ALL 若已被设成 gbk，setdefault 不会覆盖，仍然起不来）。
      只影响本子进程，不污染父进程的 GBK 终端。
    - ``ANSIBLE_CONFIG``：指向**当前项目**的 ``ansible/ansible.cfg``，
      由仓库根派生，切项目不会串到旧项目（旧 wrapper 里硬编码了 xhm2）。
    """
    from common.paths import get_repo_root

    env = dict(base if base is not None else os.environ)

    # LC_ALL 优先级高于 LANG/LC_CTYPE，设它即可覆盖全部类别
    effective = env.get("LC_ALL") or env.get("LC_CTYPE") or env.get("LANG") or ""
    if not _is_utf8_locale(effective):
        env["LC_ALL"] = "C.UTF-8"
        env["LANG"] = "C.UTF-8"

    cfg_file = os.path.join(get_repo_root(), "ansible", "ansible.cfg")
    if os.path.isfile(cfg_file):
        # OCR 批次二十五：显式覆盖——setdefault 会保留父进程从其他项目
        # 继承的 ANSIBLE_CONFIG，本仓库加载的仍是别的项目的 cfg，
        # 「切项目串配置」的问题并未解决
        env["ANSIBLE_CONFIG"] = cfg_file
    return env


def get_inventory_file() -> str:
    """返回本次运行应使用的清单文件（``hosts.yml``；hosts.ini 已废除）。

    显式传 ``-i`` 的原因：``ansible.cfg`` 只在「当前工作目录」被 Ansible 自动加载，
    而框架的调用方 cwd 是项目根或模块目录，``ansible/ansible.cfg`` 不会生效，
    最终会退到 ``/etc/ansible/hosts`` 并报 ``no hosts matched``。清单路径统一由
    framework.yaml ``inventory.base_path`` 派生，保证新旧项目各自读自己的清单。
    """
    from common.inventory_parser import resolve_inventory_file
    from common.paths import get_inventory_base

    return resolve_inventory_file(get_inventory_base())


# 兼容旧名（内部既有调用）
_inventory_path = get_inventory_file


def _allow_missing_inventory() -> bool:
    """清单文件缺失时是否允许继续执行（默认 False = 失败关闭）。

    默认拒绝：清单缺失时 Ansible 会回退到 ``/etc/ansible/hosts``（或直接
    ``no hosts matched``），实际目标主机与调用方意图不一致，远程操作有
    误操作风险。仅当清单确实由仓库外来源（``ansible.cfg`` /
    ``ANSIBLE_INVENTORY``）提供时，才显式配置
    ``framework.yaml`` ``inventory.allow_missing: true``（或环境变量
    ``XHM_INVENTORY_ALLOW_MISSING=true``）放行。
    """
    try:
        value = get_config("inventory", "allow_missing", False)
    except (TypeError, ValueError):
        return False
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "y", "t")
    return bool(value)


def _build_playbook_cmd(pb_path: str, extra_vars: Dict[str, Any],
                        check: bool, diff: bool,
                        limit: Optional[str],
                        quiet: bool) -> Tuple[Optional[List[str]], str]:
    """拼装 ``ansible-playbook`` 命令行；前置条件不满足时返回 (None, 原因)。

    清单文件缺失默认 fail closed：返回 (None, 原因)，由调用方拒绝执行，
    除非显式开启 ``inventory.allow_missing``（见 :func:`_allow_missing_inventory`）。

    Args:
        pb_path: playbook 绝对路径
        extra_vars: extra vars 字典（整体走 JSON，见下方注释）
        check: 是否 ``--check``
        diff: 是否 ``--diff``
        limit: ``-l`` 主机限制
        quiet: 不打印告警（JSON 输出模式用）

    Returns:
        (命令行列表, 错误描述)；成功时错误描述为空串，失败时命令行为 None
    """
    exe = get_ansible_bin("playbook")
    if not is_executable(exe):
        message = ("未找到 ansible 可执行文件: {}（检查 framework.yaml "
                   "ansible.playbook_bin 与 /projects/venvs/ansible-current 软链）").format(exe)
        if not quiet:
            safe_print("[!] " + message)
        return None, message

    cmd = [exe, pb_path]

    inventory = get_inventory_file()
    if inventory and os.path.exists(inventory):
        cmd.extend(["-i", inventory])
    else:
        message = ("未找到 Ansible 清单: {}（检查 framework.yaml inventory.base_path；"
                   "已拒绝执行，避免回退到 /etc/ansible/hosts 误操作）").format(inventory)
        if not _allow_missing_inventory():
            if not quiet:
                safe_print("[!] " + message)
            return None, message
        # 显式覆盖：清单由 ansible.cfg / ANSIBLE_INVENTORY 等仓库外来源提供
        if not quiet:
            safe_print("[!] {}；inventory.allow_missing=true，"
                       "继续使用 Ansible 默认清单".format(message))

    # 支持 -l 参数指定主机限制（优先级高于 extra_vars 中的 target）
    if limit:
        cmd.extend(["-l", limit])

    # extra vars 必须整体以 JSON 传入。
    # 用 `-e key=value` 时 Ansible 会走 parse_kv（内部 shlex 再分词），
    # 含空格/引号/分号的值会被截断：`-e "cmd=echo 'a'; if ..."` 最终只剩
    # cmd="echo"，远程命令跑了个 echo 就返回 0，表现为「拿不到任何输出」。
    if extra_vars:
        cmd.extend(["-e", json.dumps(extra_vars, ensure_ascii=False)])

    if check:
        cmd.append("--check")
    if diff:
        cmd.append("--diff")
    return cmd, ""


def _playbook_timeout(timeout: Optional[int]) -> int:
    """超时秒数：显式传入优先，否则取 ``defaults.playbook_timeout``（默认 600）。"""
    if timeout is not None:
        return timeout
    try:
        return int(get_config("defaults", "playbook_timeout", 600) or 600)
    except (TypeError, ValueError):
        return 600


def _display_cmd(cmd: List[str], extra_vars: Dict[str, Any]) -> str:
    """生成可打印的命令行：extra vars 的敏感键先脱敏。

    评审：``XHM_VERBOSE=1`` 时原实现整条命令原样回显，``config_block`` 等
    可能含口令/密钥的内容会被打到终端并镜像进日志文件。
    """
    masked = list(cmd)
    try:
        from common.framework_config import redact_config
        # 配置内容本身可能含口令（如 datasource.password=xxx），键名又不像
        # 敏感键，因此回显时整体打码（仅影响展示，不影响真正传给 ansible 的值）
        _extra_for_display = {
            k: ("***" if k in ("config_line", "config_block") else v)
            for k, v in extra_vars.items()
        }
        masked_json = json.dumps(
            redact_config(_extra_for_display), ensure_ascii=False)
        for idx, token in enumerate(masked[:-1]):
            if token == "-e":
                masked[idx + 1] = masked_json
                break
    except Exception:
        # 兜底必须保持脱敏：脱敏本身失败时若回落原始 cmd，extra_vars 里的
        # 口令/密钥会被 safe_print 打到终端并镜像进日志——正是本函数要防的。
        for idx, token in enumerate(masked[:-1]):
            if token == "-e":
                masked[idx + 1] = "***"
                break
    return " ".join(masked)


def _run_playbook(playbook: str, extra_vars: Dict[str, Any],
                  check: bool = False, diff: bool = False,
                  limit: Optional[str] = None,
                  timeout: Optional[int] = None,
                  quiet: bool = False) -> Tuple[int, str, str]:
    """执行 Ansible Playbook 并返回结果。

    Args:
        playbook: playbook 键名
        extra_vars: extra vars 字典
        check: --check 模式
        diff: --diff 模式
        limit: -l 主机限制
        timeout: 超时秒数（缺省取配置 defaults.playbook_timeout，默认 600）
        quiet: 不打印告警（JSON 输出模式下用，避免污染标准输出）

    命令行本身默认不打印，需要时用环境变量 ``XHM_VERBOSE=1`` 打开。

    Returns:
        (退出码, stdout, stderr)
    """
    pb_path = get_playbook_op_path(playbook)
    if not pb_path or not os.path.exists(pb_path):
        # OCR 批次二十五：quiet=True（JSON 输出模式）时告警只进 stderr
        # 返回值，不再污染 stdout 导致调用方 JSON 解析失败
        if not quiet:
            safe_print("[!] Playbook 不存在: {}（已登记的操作: {}）".format(
                playbook, ", ".join(available_playbook_ops())))
        return -1, "", "playbook not found: {}".format(playbook)

    cmd, error = _build_playbook_cmd(pb_path, extra_vars, check, diff, limit, quiet)
    if cmd is None:
        # 失败关闭：清单缺失/可执行文件缺失时由 _build_playbook_cmd 给出原因，
        # 不再把两类失败混成同一句 "executable not found"
        return -1, "", error

    # 命令行默认不打印（extra vars 是整串 JSON，会把正常输出刷得很长）；
    # 排障时 XHM_VERBOSE=1 可临时打开
    if not quiet and os.environ.get("XHM_VERBOSE") == "1":
        # 评审：extra_vars 里可能带 config_line/config_block 等敏感内容，
        # 原实现直接 `" ".join(cmd)` 会把它打进终端和 XHM_LOG_FILE。
        safe_print("[执行] {}".format(_display_cmd(cmd, extra_vars)))
    rc, out, err = run_command_rc(cmd, timeout=_playbook_timeout(timeout),
                                  env=get_ansible_env())
    # 透传真实退出码（评审 P3-10）：原实现 `0 if ok else 1` 把 ansible 的
    # 2(主机任务失败) / 3(主机不可达) / 4(剧本解析错误) 压成同一个 1，
    # 运维无法判断该查代码还是查网络。
    return rc, out, err


def run_playbook_checked(playbook: str, extra_vars: Dict[str, Any],
                         *, check: bool = False, diff: bool = False,
                         limit: Optional[str] = None,
                         timeout: Optional[int] = None,
                         quiet: bool = False) -> Tuple[bool, str]:
    """执行 playbook 并返回 ``(是否成功, 输出)``，失败时用 stderr 兜底输出。

    这是**所有对外操作函数共用的唯一出口**：退出码 → 布尔的转换、以及
    「失败时 stdout 常为空（例如可执行文件不存在），把 stderr 带给调用方」
    这条兜底规则原先在 6 个函数里各写一遍，容易漏改。

    Args:
        playbook: 已登记的操作名（见 :func:`register_playbook`）
        extra_vars: extra vars 字典
        check: ``--check``
        diff: ``--diff``
        limit: ``-l`` 主机限制
        timeout: 超时秒数（缺省取配置）
        quiet: 不打印告警（JSON 输出模式）

    Returns:
        (是否成功, 输出文本)
    """
    rc, out, err = _run_playbook(playbook, extra_vars, check=check, diff=diff,
                                 limit=limit, timeout=timeout, quiet=quiet)
    if rc != 0 and not out:
        out = err
    return rc == 0, out


def run_command_on(target: str, cmd: str, workdir: str = "/",
                   quiet: bool = False) -> Tuple[bool, str]:
    """在远程主机执行命令。

    Args:
        target: 清单中的主机别名或组名（推荐别名，IP 只在清单内存在同名主机时可用）
        cmd: 远程命令
        workdir: 远程工作目录
        quiet: 不打印命令行（JSON 输出模式用）
    """
    return run_playbook_checked("command", {
        "target": target,
        "cmd": cmd,
        "workdir": workdir,
    }, quiet=quiet)


def modify_config(target: str, config_path: str,
                  line: Optional[str] = None,
                  block: Optional[str] = None,
                  regexp: Optional[str] = None,
                  mode: str = "replace",
                  backup: bool = True) -> Tuple[bool, str]:
    """修改远程主机配置文件。"""
    extra_vars = {
        "target": target,
        "config_path": config_path,
        "config_mode": mode,
        "config_backup": "yes" if backup else "no",
    }
    if line:
        extra_vars["config_line"] = line
    if block:
        extra_vars["config_block"] = block
    if regexp:
        extra_vars["config_regexp"] = regexp

    return run_playbook_checked("config", extra_vars)


def fetch_file(target: str, remote_path: str, local_dir: str) -> Tuple[bool, str]:
    """从远程主机拉取文件到本地控制机。"""
    os.makedirs(local_dir, exist_ok=True)
    return run_playbook_checked("fetch", {
        "src_host": target,
        "src_path": remote_path,
        "dest": "local",
        "dest_path": local_dir,
    })


def transfer_file(src_host: str, src_path: str,
                  dest_host: str, dest_path: str,
                  cleanup: bool = True) -> Tuple[bool, str]:
    """在远程主机之间传输文件。"""
    return run_playbook_checked("copy", {
        "src_host": src_host,
        "src_path": src_path,
        "dest_host": dest_host,
        "dest_path": dest_path,
        "cleanup": "yes" if cleanup else "no",
    })


_LOG_KEYWORD = "log"

# 通配符模式可能展开成日志名，用 fnmatch 反推（评审 P3-12）
_GLOB_CHARS = ("*", "?", "[")
_LOG_SAMPLE_NAMES = ("log", "logs", "x.log", "x.log.gz")


def _could_expand_to_log(value: str) -> bool:
    """判断通配符模式是否可能展开出 log 文件/目录（如 ``lo*``、``*.lo?``）。

    Args:
        value: 路径或模式

    Returns:
        True 表示可能命中日志名
    """
    text = str(value).replace("\\", "/").rstrip("/")
    name = posixpath.basename(text).lower()
    # OCR：只看 basename 会漏掉父目录通配——/data/lo*/app、/var/lo?/tmp 的
    # basename（app/tmp）不含通配符且不含 log 子串，被放行，而模式实际可能
    # 展开出日志目录。父目录含通配符时保守拒绝。
    if any(ch in posixpath.dirname(text) for ch in _GLOB_CHARS):
        return True
    if not any(ch in name for ch in _GLOB_CHARS):
        return False
    return any(fnmatch.fnmatch(sample, name) for sample in _LOG_SAMPLE_NAMES)


# shell 命令分隔/替换/重定向类字符：clean 类操作只接受路径与通配符，
# 出现这些字符一律拒绝（评审 P1-③ 的 Python 侧纵深防御）
_SHELL_METACHARS = set(";|&$`<>")


def _reject_shell_metachars(*values: Optional[str]) -> Optional[str]:
    """拒绝含 shell 元字符或控制字符的清理参数。

    playbook 侧已改为 argv 传参（模式不进代码），此处是第二道闸：即便
    playbook 被回退成 ``shell`` 写法，也不会有可执行输入到达远端。

    Args:
        *values: 待校验的路径/目录/模式

    Returns:
        命中时返回错误描述，否则 None
    """
    for value in values:
        if not value:
            continue
        text = str(value)
        bad = sorted({ch for ch in text if ch in _SHELL_METACHARS})
        if bad or any(ord(ch) < 0x20 for ch in text):
            safe_print("[!] 安全拦截: 清理参数含 shell 元字符 {}: {}".format(
                "".join(bad) or "控制字符", text))
            return "安全拦截: 参数含 shell 元字符"
    return None


def _reject_log_path(path: Optional[str], pattern: Optional[str],
                     directory: Optional[str] = None) -> Optional[str]:
    """安全拦截：路径/目录/模式含 'log' 或可展开成 log 时返回错误描述。

    评审 P1-4：directory 参数此前不参与过滤，`remote clean --directory /logs/*`
    可绕过 AGENTS.md 承诺的「路径含 log 框架自动拦截」；现对齐统一校验。

    评审 P3-12：补两项
      1. 先 ``normpath`` 归一化（``/data/app/../logs`` 也能命中）；
      2. 通配符模式反推：``lo*`` / ``*.lo?`` 不含 "log" 却能展开成日志名，
         用 fnmatch 对样本名反推，命中即拒。

    收紧方向保持"宁可误伤"：``catalog`` 这类含 log 字样的普通目录仍会被拦截，
    这是删除类操作可接受的代价。

    Args:
        path: 待清理路径
        pattern: 匹配模式
        directory: 按目录清理时的目录

    Returns:
        命中时返回错误描述，否则 None
    """
    for name, value in (("路径", path), ("目录", directory), ("模式", pattern)):
        if not value:
            continue
        normalized = posixpath.normpath(str(value).replace("\\", "/"))
        if _LOG_KEYWORD in normalized.lower() or _could_expand_to_log(value):
            safe_print("[!] 安全拦截: 禁止删除含 'log' 的{}: {}".format(name, value))
            return "安全拦截: {}含 log".format(name)
    return None


def _build_clean_vars(path: Optional[str], directory: Optional[str],
                      pattern: Optional[str],
                      older_than_days: Optional[int]) -> Dict[str, Any]:
    """构造 clean playbook extra_vars（clean_files 辅助）。"""
    extra_vars: Dict[str, Any] = {}
    if path:
        extra_vars["clean_path"] = path
    if directory:
        extra_vars["clean_dir"] = directory
    if pattern:
        extra_vars["clean_pattern"] = pattern
    if older_than_days:
        extra_vars["clean_age_days"] = str(older_than_days)
    return extra_vars


def validate_clean_args(path: Optional[str] = None,
                        directory: Optional[str] = None,
                        pattern: Optional[str] = None) -> Optional[str]:
    """清理参数的统一安全校验（CLI 与 :func:`clean_files` 共用）。

    两道闸：先拒 shell 元字符（防注入），再拒含 log / 可展开成 log 的目标。

    Returns:
        不通过时返回错误描述，通过返回 None
    """
    return (_reject_shell_metachars(path, directory, pattern)
            or _reject_log_path(path, pattern, directory=directory))


def clean_files(target: str,
                path: Optional[str] = None,
                directory: Optional[str] = None,
                pattern: Optional[str] = None,
                older_than_days: Optional[int] = None,
                limit: Optional[str] = None,
                confirm: bool = False) -> Tuple[bool, str]:
    """清理远程主机文件（安全限制：禁止删除含 log 的文件）。

    Args:
        target: 目标主机/组
        path: 待清理路径（与 directory 二选一）
        directory: 清理目录（配合 pattern/older_than_days）
        pattern: 匹配模式
        older_than_days: 仅清理 N 天前的文件
        limit: ansible -l 主机限制
        confirm: True 表示跳过交互确认（评审 P2-④）。默认 False 让 playbook
            逐台 ``pause`` 确认；非交互场景（cron/CI）必须显式传 True，
            否则 playbook 会卡在等待输入。

    Returns:
        (是否通过安全校验并执行, 消息)
    """
    rejection = validate_clean_args(path, directory, pattern)
    if rejection:
        return False, rejection
    extra_vars = {"target": target}
    extra_vars.update(_build_clean_vars(
        path, directory, pattern, older_than_days))
    # 评审 P2-④：此前从不传 confirm，playbook 的 pause 在自动化场景必然阻塞
    extra_vars["confirm"] = "true" if confirm else "false"
    return run_playbook_checked("clean", extra_vars, limit=limit)


def archive_files(target: str, src: str, dest: str,
                  format: str = "gz",
                  remove_source: bool = False,
                  transfer_to: Optional[str] = None,
                  transfer_dest: str = "/tmp/") -> Tuple[bool, str]:
    """压缩远程主机文件。"""
    extra_vars = {
        "target": target,
        "src": src,
        "dest": dest,
        "format": format,
        "remove_source": "yes" if remove_source else "no",
    }
    if transfer_to:
        extra_vars["transfer_to"] = transfer_to
        extra_vars["transfer_dest"] = transfer_dest

    return run_playbook_checked("archive", extra_vars)


# Re-export from log_search for backward compatibility
from common.log_search import (  # noqa: E402,F401  再导出，勿删
    search_logs,
    search_logs_parallel,
)

# 配置热更新钩子登记（见 common/runtime_refresh.py）：reload_config() 只遍历
# 登记表，不再由 framework_config 写死模块名——新增带快照的模块在自己的文件
# 里加这一行即可，底层文件无需再改。
from common.runtime_refresh import register_refresh_hook  # noqa: E402

register_refresh_hook("common.ansible_ops", refresh_runtime_config)
