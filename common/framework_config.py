#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
framework_config.py - 框架配置加载器

从 framework.yaml 加载全局配置，支持环境变量覆盖。
配置项优先级：环境变量 > framework.yaml > 内置默认值
"""

from __future__ import annotations

import copy
import functools
import json
import os
import re
import sys
from typing import Any, Dict, Sequence, cast

from common.exceptions import ConfigParseError
from common.runtime_refresh import refresh_runtime_snapshots

# 配置文件路径：xhm/framework.yaml
_CONFIG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CONFIG_FILE = os.path.join(_CONFIG_DIR, "framework.yaml")

# 环境变量占位符模式：${VAR_NAME}
_ENV_PLACEHOLDER_PATTERN = re.compile(r"\$\{(\w+)\}")

# 敏感字段名（日志输出时自动遮蔽）
# 评审 P3-12：原来的子串匹配既会误判（``tokenizer`` 命中了 ``token``），
# 也会漏判（``pwd`` / ``pass`` / ``credential`` 根本不在集合里）。
_SENSITIVE_KEYS = {
    "password",
    "passwd",
    "pwd",
    "pass",
    "secret",
    "token",
    "api_key",
    "apikey",
    "private_key",
    "access_key",
    "secret_key",
    "credential",
    "credentials",
}

# 复合词（无分隔符，如 mysqlpassword / apikey）按后缀识别；
# 只对长度 >= 5 的键启用，避免 "bypass"/"compass" 被当成口令。
_SENSITIVE_SUFFIX_KEYS = tuple(k for k in _SENSITIVE_KEYS if len(k) >= 5)

# OCR 批次二十五：dbpwd / mysqlpwd / syspwd / mysqlpass 这类复合词
# （pwd/pass 只有 3-4 字符被上面的长度门槛排除）也不该漏判——
# 用「已知服务前缀 + pwd/pass 后缀」的组合判定，附小黑名单避免
# bypass / compass / surpass 误报。
_SENSITIVE_COMPOUND_PREFIXES = (
    "db",
    "mysql",
    "redis",
    "sys",
    "app",
    "root",
    "admin",
    "user",
    "ora",
    "pg",
    "clickhouse",
    "ch",
    "kafka",
    "es",
    "mongo",
)
_SENSITIVE_COMPOUND_DENYLIST = {"bypass", "compass", "surpass", "passenger"}

# 全局缓存
_cache: dict[str, Any] | None = None

# 内置默认值（当 framework.yaml 不存在时使用）
_DEFAULTS: dict[str, Any] = {
    "defaults": {
        "ssh_user": "wasadmin",
        "ssh_timeout": 60,
        "connect_timeout": 10,
        "command_timeout": 30,
        "scp_timeout": 60,
        "rsync_timeout": 600,
        "parallel_workers": 4,
        "batch_size": 6,
        "max_workers": 30,
        "max_parallel_count": 10,
    },
    "inventory": {
        # 空串 = 由 common.paths 按仓库根派生（framework.yaml 缺该项时同样生效）
        "base_path": "",
        # 清单缺失时是否允许继续执行；false = 失败关闭（详见 framework.yaml 注释）
        "allow_missing": False,
    },
    "network": {
        "default_subnet": "10.108.232.",
    },
    "logging": {
        "default_encoding": "utf-8",
        "fallback_encodings": ["utf-8", "gbk", "gb18030", "latin-1"],
    },
    "temp": {
        "sync_prefix": "/app/sync_tmp_",
    },
    "monitor": {
        "services": {
            "jar": {"prefix": "jar", "strategy": "service_port_map", "description": "JAR 应用"},
            "public": {
                "prefix": "public",
                "strategy": "service_port_map",
                "description": "独立应用主机（非 A/B 集群）",
            },
            "nginx": {"prefix": "nginx", "strategy": "layered_config", "description": "Nginx 服务"},
            "redis": {"prefix": "redis", "strategy": "layered_config", "description": "Redis 服务"},
            "nacos": {"prefix": "nacos", "strategy": "layered_config", "description": "Nacos 服务"},
        },
    },
    "deploy": {
        "update_base": "/app/update",
    },
    "alert": {
        "sendsms_command": "sendsms",
        "default_content_valid_sec": 600,
        "default_active_interval": 300,
    },
    "sql": {
        "mysql_command": "mysql",
        "mysql_paths": ["/usr/local/mysql/bin/mysql", "/usr/bin/mysql", "mysql"],
        "mysqldump_paths": ["/usr/local/mysql/bin/mysqldump", "/usr/bin/mysqldump", "mysqldump"],
        "default_character_set": "utf8mb4",
        "default_timeout": 7200,
        "default_login_path": "",
        "default_database": "",
        "allowed_output_dirs": [],
        "max_db_connections": 8,
        "max_tasks": 100,
        "disallow_functions": [
            "load_file",
            "sleep",
            "benchmark",
            "get_lock",
            "release_lock",
            "is_free_lock",
            "is_used_lock",
            "master_pos_wait",
            "source_pos_wait",
            "information_schema",
            "mysql.user",
        ],
    },
    "clickhouse": {
        "client_paths": ["/usr/bin/clickhouse-client", "clickhouse-client"],
        "default_host": "localhost",
        "default_port": 9000,
        "default_user": "default",
        "default_password": "",
        "default_database": "",
        "default_timeout": 7200,
        # 口令密文方案（与 redis 段同源）：encrypted_password 优先于
        # default_password；decrypt_stdin=true 时密文经 stdin 传给解密工具
        "decrypt_tool": "/home/wasadmin/tools/DesEncryptOrDesDecrypt",
        "encrypted_password": "",
        "decrypt_stdin": False,
        "disallow_functions": [
            "url",
            "file",
            "remote",
            "remoteSecure",
            "cluster",
            "clusterAllReplicas",
        ],
    },
    "redis": {
        "decrypt_tool": "/home/wasadmin/tools/DesEncryptOrDesDecrypt",
        "key_prefix": "HSH:SYSTEMPARAM:",
        "ip_map": {"1": "redisa1", "2": "redisb1"},
        "ip_labels": {"1": "Redis节点1(redisa1)", "2": "Redis节点2(redisb1)"},
        "default_port": 7006,
        "default_cli_path": "/app/redis-6.2.7/bin/redis-cli",
        "reload_wait_sec": 3,
        "reload_max_retries": 10,
        "default_ip_num": "1",
    },
    "gonghao": {
        "base_dir": "",
        "remote_log_path": "/logs/hsh/common/hsh-mini-common-service-mpaasEnd.log",
        "log_base_path": "/hsh/mpass/common",
        "log_file_prefix": "hsh-mini-common-service-mpaasEnd",
        "threshold": 300,
        "log_backup_group": "log",
        "log_backup_mpaasend_pattern": (
            "/hsh/mpass/common/10.108.232.*/hsh-mini-common-service-mpaasEnd*{date}_{hour:02d}*"
        ),
        "log_backup_user": "wasadmin",
        "special_rules": [
            {"pattern": "/carry/reApply", "min_count": 600},
        ],
        "batch_size": 100,
        "find_timeout": 180,
        "read_batch_timeout": 300,
    },
    "hint_analyzer": {
        "large_table_threshold": 100000,
        "small_driver_threshold": 50000,
        "hash_join_threshold": 200000,
        "large_resultset_threshold": 500000,
        "join_multiplier": 5,
    },
    "ansible": {
        # 空串 = 由 common.paths 按仓库根派生（<项目根>/ansible/playbook）
        "playbook_dir": "",
        # 空串 = 用 PATH 上的 ansible-playbook / ansible-inventory；
        # 多版本共存时在此固定命令名（如 ansible-playbook221）
        "playbook_bin": "",
        "inventory_bin": "",
    },
    "ansible_playbook": {
        # 空串 = 由 modules/deploy/config.py 按仓库根派生
        "jar": "",
        "service": "",
    },
    "query_and_update": {
        "sep": "|~|",
        "table": "HSH.MCI_SA_SYSTEMPARAM",
        "login_path": "hsh",
        "mysql_host": "10.108.228.233",
        "mysql_port": 8882,
        "mysql_user": "hsh",
        "mysql_password": "",
    },
    "beifen": {
        "default_deploy_base": "/projects/mpass/",
        "parallel_max_workers": 8,
    },
    "dispatch_monitor": {
        # 空串 = 由 modules/monitor/dispatch_monitor/config.py 按仓库根派生
        "monitor_script": "",
    },
    "dpzs": {
        # 空串 = 由 modules/report/dpzs_data/config.py 按仓库根派生
        "default_src_dir": "",
        # [EXTENSION] 通用字段采集模式：采集任务配置文件名（任务内容见该文件）
        "collect": {
            "config_ini": "collect.ini",
        },
    },
    "check_files": {
        # 空串 = 由 modules/monitor/file_check_monitor/config.py 按模块目录派生
        "output_dir": "",
        "config_json": "",
        # 历史结果文件保留天数（alert 会 glob output/file_check_*.txt）；<=0 不清理
        "output_retention_days": 7,
    },
    "check_nacos": {
        "nacos_group": "hsh",
    },
    "sendsms": {
        "remote_cmd_prefix": ". ~/.profile; perl /projects/tools/execute/sendsms",
    },
    "ch_query": {
        "timeout": 60,
        "max_display_rows": 200,
        # 0 = 不截断单元格（完整展示）；>0 按宽度截断
        "max_cell_width": 0,
        "default_limit": 200,
        "max_range_hours": 24,
        # 写进 SQL 的时间格式（strftime），默认与日志表时间列同形
        "sql_time_format": "%Y-%m-%d %H:%M:%S",
        "default_database": "",
    },
}


def default_section_names() -> list[str]:
    """返回默认值表里登记的全部顶层配置节名（排序）。

    [EXTENSION] 新增业务配置节只需在 ``_DEFAULTS`` 加一段：配置校验器的
    可选节白名单、文档生成等下游都从这里派生，不用再逐处补名单。
    """
    return sorted(_DEFAULTS)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """递归合并两个字典，override 优先。"""
    result = copy.deepcopy(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value) if isinstance(value, (dict, list)) else value
    return result


def _warn_env_value(env_name: str, raw: str) -> None:
    """输出环境变量解析失败警告。"""
    print("[!] 环境变量 {} 值无法解析（{}），已忽略".format(env_name, raw), file=sys.stderr)


def _coerce_bool(raw: str, env_name: str, original: Any) -> Any:
    """环境变量布尔转换（OCR 批次二十五：无法识别时保留原值并告警，
    与 _coerce_int/_coerce_float 同口径——typo 静默映射 False 等于
    无声关闭一个功能开关）。"""
    normalized = raw.strip().lower()
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off", ""):
        return False
    _warn_env_value(env_name, raw)
    return original


def _coerce_int(raw: str, env_name: str, original: Any) -> Any:
    """环境变量整数转换（失败保留原值并告警）。"""
    try:
        return int(raw)
    except ValueError:
        _warn_env_value(env_name, raw)
        return original


def _coerce_float(raw: str, env_name: str, original: Any) -> Any:
    """环境变量浮点转换（失败保留原值并告警）。"""
    try:
        return float(raw)
    except ValueError:
        _warn_env_value(env_name, raw)
        return original


def _coerce_list(raw: str, env_name: str, original: Any) -> list[str]:
    """环境变量列表转换（逗号分隔）。

    OCR：空串产生 ['']、`a,,b` 产生 ['a', '', 'b']——空字符串条目会被
    当成真实（相对）路径，静默放宽 allowed_output_dirs/mysql_paths
    白名单。剔除空白项，空值返回 []。
    """
    if not raw or not raw.strip():
        return []
    return [x.strip() for x in raw.split(",") if x.strip()]


def _coerce_dict(raw: str, env_name: str, original: Any) -> Any:
    """环境变量嵌套字典转换（需 JSON 字面量，失败保留原值并告警）。"""
    try:
        parsed = json.loads(raw)
    except ValueError:
        _warn_env_value(env_name, raw)
        return original
    if isinstance(parsed, dict):
        return parsed
    _warn_env_value(env_name, raw)
    return original


_ENV_COERCERS = {
    bool: _coerce_bool,
    int: _coerce_int,
    float: _coerce_float,
    list: _coerce_list,
    dict: _coerce_dict,
}


def _env_override(config: dict[str, Any]) -> dict[str, Any]:
    """用环境变量覆盖配置。格式：XHM_<SECTION>_<KEY>=value

    评审 P2-*：原实现仅处理 int/float/list，布尔被字符串化、嵌套 dict 被忽略、
    转换失败静默丢弃。现按原始类型分发转换（bool/dict 补齐），失败可见告警。
    """
    for section, values in config.items():
        if not isinstance(values, dict):
            continue
        for key, original in values.items():
            env_name = "XHM_{}_{}".format(section.upper(), key.upper())
            env_val = os.environ.get(env_name)
            if env_val is None:
                continue
            coerce = _ENV_COERCERS.get(type(original))
            values[key] = coerce(env_val, env_name, original) if coerce else env_val
    return config


def _load_yaml_config(filepath: str) -> tuple[dict[str, Any] | None, str | None]:
    """从 YAML 文件加载配置，返回 (config_dict, error_msg)。"""
    import yaml

    try:
        with open(filepath, "r", encoding="utf-8") as f:
            file_config = yaml.safe_load(f) or {}
        if isinstance(file_config, dict):
            return file_config, None
        return None, "framework.yaml 内容不是有效的字典格式"
    except yaml.YAMLError as e:
        return None, "YAML 解析失败: {}".format(str(e))
    except (OSError, UnicodeDecodeError) as e:
        # OCR：exists() 检查与 open() 之间的竞态、权限不足/目录占位/
        # 非 UTF-8 文件——异常冲出会让导入配置模块直接中止，内置默认
        # 兜底永不生效。统一走 error_msg 通道。
        return None, "framework.yaml 读取失败: {}".format(str(e))


def _resolve_config_placeholders(config: dict[str, Any]) -> dict[str, Any]:
    """递归解析配置中所有字符串值的环境变量占位符（load 阶段宽松模式）。

    load 阶段对**所有**键占位符未解析保留原文（含 ${} 标记），
    保证普通工具/导入不因未设敏感变量而阻塞；
    敏感键（password/token/secret）的严格拦截延后到 ``get()`` 实际读取该键时
    （评审 #11，防密钥静默缺失同时保可用性）。

    Args:
        config: 解析后的配置字典

    Returns:
        占位符解析后的配置字典（未定义变量保留原文）
    """
    _resolve_config_placeholders_inner(config, "config")
    return config


def _resolve_config_placeholders_inner(config: dict[str, Any], path: str) -> None:
    """递归解析占位符（原地修改），load 阶段一律宽松不抛错。"""
    for key, value in config.items():
        key_path = "{}.{}".format(path, key)
        if isinstance(value, dict):
            _resolve_config_placeholders_inner(value, key_path)
        elif isinstance(value, list):
            # OCR：list 里的 "${MYSQL_BIN}/mysql" 此前保持字面量——
            # docstring 承诺"递归解析所有字符串值"，补列表（含嵌套列表）
            config[key] = [_resolve_config_placeholders_value(item, key_path) for item in value]
        elif isinstance(value, str):
            config[key] = _resolve_env_placeholder(value, key_path, strict=False)


def _resolve_config_placeholders_value(value: Any, key_path: str) -> Any:
    """对单个值递归解析占位符（str/嵌套 list/dict）。"""
    if isinstance(value, str):
        return _resolve_env_placeholder(value, key_path, strict=False)
    if isinstance(value, list):
        return [_resolve_config_placeholders_value(v, key_path) for v in value]
    if isinstance(value, dict):
        return {k: _resolve_config_placeholders_value(v, key_path) for k, v in value.items()}
    return value


def _resolve_env_placeholder(value: str, key_path: str = "config", strict: bool = True) -> str:
    """解析 ${VAR_NAME} 占位符为环境变量值。

    敏感键（strict=True，默认）在环境变量未定义时抛出 ConfigParseError，
    防止口令/密钥因遗漏定义而静默丢失；普通配置项（strict=False）未定义时
    保留原样（含 ${} 标记），保证可用性。

    Args:
        value: 原文
        key_path: 配置路径（错误信息定位用）
        strict: 是否对未定义环境变量严格抛错

    Returns:
        占位符解析后的字符串

    Raises:
        ConfigParseError: strict 且存在未定义环境变量的占位符
    """
    unresolved: list[str] = []
    seen: list[str] = []  # 同一变量只报一次

    def _replace(match: re.Match[str]) -> str:
        """Replace one environment placeholder."""
        var = match.group(1)
        env_val = os.environ.get(var)
        if env_val is None:
            unresolved.append(var)
            if var not in seen:
                seen.append(var)
            return match.group(0)
        return env_val

    resolved = _ENV_PLACEHOLDER_PATTERN.sub(_replace, value)
    if strict and unresolved:
        raise ConfigParseError(
            "配置 {} 含未定义环境变量 {}，请先设置后重试（如 export {}）。".format(
                key_path, ", ".join(sorted(seen)), seen[0]
            )
        )
    return resolved


def resolve_env_placeholder(value: str, key_path: str = "config") -> str:
    """严格解析 ``${VAR}`` 占位符的公开入口（未定义变量抛 ConfigParseError）。

    用于「任务配置里引用环境变量」的场景：任务级口令必须写成
    ``"${XHM_CLICKHOUSE_PASSWORD}"``，由这里解析，缺变量时明确报错而不是
    拿字面量去连库（那样只会得到一条看不懂的认证失败）。

    Args:
        value: 含占位符的原文
        key_path: 配置路径（错误信息定位用）

    Returns:
        解析后的字符串

    Raises:
        ConfigParseError: 存在未定义的环境变量
    """
    return _resolve_env_placeholder(value, key_path, strict=True)


def _has_sensitive_token(lower: str) -> bool:
    """按非字母数字分词后，是否有完整词命中敏感键集合。"""
    tokens = [t for t in re.split(r"[^a-z0-9]+", lower) if t]
    return any(t in _SENSITIVE_KEYS for t in tokens)


def _has_sensitive_suffix(lower: str) -> bool:
    """无分隔符复合词是否以某个足够长的敏感键结尾（如 mysqlpassword）。"""
    return any(lower.endswith(suffix) for suffix in _SENSITIVE_SUFFIX_KEYS)


def _has_sensitive_compound_prefix(lower: str) -> bool:
    """``<服务前缀>pwd/pass`` 形态的复合词是否应视为敏感键。"""
    if not lower.endswith(("pwd", "pass")):
        return False
    stem = lower[:-3] if lower.endswith("pwd") else lower[:-4]
    return bool(stem) and any(
        stem.startswith(prefix) or stem == prefix for prefix in _SENSITIVE_COMPOUND_PREFIXES
    )


@functools.lru_cache(maxsize=1024)
def _is_sensitive_key_lower(lower: str) -> bool:
    """``is_sensitive_key`` 的主体，按已小写键名缓存结果。

    ``get()`` 每次读取字符串配置都会走这里；分词用的 ``re.split`` 约占
    单次读取的一半开销，而进程内键名集合很小且稳定，缓存后收益明显。
    """
    # 判断顺序（精确 → 分词 → 后缀 → 复合词黑名单 → 复合前缀）决定
    # 打码边界，不可调整。
    if lower in _SENSITIVE_KEYS:
        return True
    if _has_sensitive_token(lower):
        return True
    if _has_sensitive_suffix(lower):
        return True
    # OCR 批次二十五：dbpwd/mysqlpwd/syspwd 等无分隔符复合词
    if lower in _SENSITIVE_COMPOUND_DENYLIST:
        return False
    return _has_sensitive_compound_prefix(lower)


def is_sensitive_key(key: str) -> bool:
    """判断配置键名是否指向敏感值（口令/密钥/令牌）。

    评审 P3-12：按「分词 + 后缀」判断，不再用裸子串：

    - 分词命中：``db_password`` / ``refresh_token`` / ``api-key``（按非字母数字切分）
    - 后缀命中：``mysqlpassword`` / ``apikey``（复合词没有分隔符）
    - 明确不命中：``tokenizer``（只是以 token 开头）、``bypass``（pass 不足 5 字符）

    结果按小写键名缓存（见 :func:`_is_sensitive_key_lower`），纯函数语义不变。

    Args:
        key: 配置键名

    Returns:
        True 表示该键的值需要遮蔽 / 必须严格解析
    """
    return _is_sensitive_key_lower(key.lower())


def redact_config(value: Any, key: str = "") -> Any:
    """Return a deep copy with sensitive configuration values masked.

    Args:
        value: Configuration value or nested container.
        key: Parent key used to identify sensitive values.

    Returns:
        A redacted copy safe for terminal and task output.
    """
    if key and is_sensitive_key(key):
        return "***"
    if isinstance(value, dict):
        return {
            item_key: redact_config(item_value, str(item_key))
            for item_key, item_value in value.items()
        }
    if isinstance(value, list):
        return [redact_config(item) for item in value]
    return copy.deepcopy(value)


def _load_config_cached() -> dict[str, Any]:
    """惰性加载配置并返回模块级缓存对象（**不拷贝**，仅限内部只读使用）。

    调用方只能读取，不得修改返回值或其中的嵌套容器；对外公开的
    :func:`load_config` / :func:`get` 负责在边界处拷贝。
    """
    global _cache
    if _cache is not None:
        return _cache

    config = copy.deepcopy(_DEFAULTS)
    load_error = None

    if os.path.exists(_CONFIG_FILE):
        file_config, load_error = _load_yaml_config(_CONFIG_FILE)
        if file_config is not None:
            config = _deep_merge(config, file_config)
    else:
        load_error = "配置文件不存在: {}".format(_CONFIG_FILE)

    if load_error:
        print("[!] 框架配置加载警告: {}".format(load_error), file=sys.stderr)

    config = _env_override(config)
    config = _resolve_config_placeholders(config)
    _cache = config
    return _cache


def load_config() -> dict[str, Any]:
    """加载并缓存框架配置，返回整份深拷贝。"""
    # OCR：交出深拷贝而非缓存对象——任何调用方修改返回值（含嵌套节）
    # 都会永久污染共享缓存，reload_config 也无法恢复。缓存本身保持
    # 模块私有不可变语义。
    return copy.deepcopy(_load_config_cached())


# 配置缓存里的不可变标量：返回共享对象与 deepcopy 语义等价（deepcopy
# 对 str/int/float/bool/None 同样返回原对象），可安全跳过拷贝。
_IMMUTABLE_CONFIG_TYPES = (str, bytes, bool, int, float)


def _copy_config_value(value: Any) -> Any:
    """返回配置缓存值的独立副本（隔离调用方修改，不污染全局缓存）。

    缓存内容来自 YAML/JSON 解析与内置默认值，只有 dict/list/标量三类。
    显式遍历它们比通用 ``copy.deepcopy`` 快数倍（deepcopy 每次都要做类型
    分派、memo 记录与 reduce 协议判断）；遇到其他对象类型仍回退 deepcopy，
    保持原有语义不变。

    Args:
        value: 缓存中的配置值（调用方不得修改缓存本身）

    Returns:
        等值且不与缓存共享可变容器的新对象
    """
    if value is None or isinstance(value, _IMMUTABLE_CONFIG_TYPES):
        return value
    if isinstance(value, dict):
        return {key: _copy_config_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_config_value(item) for item in value]
    return copy.deepcopy(value)


def _resolve_sensitive_subtree(data: Any, path: str) -> Any:
    """对子树中的敏感键严格解析环境变量占位符（OCR 批次二十五）。

    ``get(section)``（key=None）原先直接返回活字典，嵌套一层以上的
    ``{"password": "${X}"}`` 原样带出——下游直接下标访问就会把
    占位符字面量当成真凭证用。整棵子树按敏感键严格解析。

    递归过程中已为 dict/list 新建容器，因此结果天然与缓存隔离，
    不再需要在外层重复 ``deepcopy``。
    """
    if isinstance(data, dict):
        return {k: _resolve_sensitive_subtree(v, "{}.{}".format(path, k)) for k, v in data.items()}
    if isinstance(data, list):
        return [_resolve_sensitive_subtree(v, path) for v in data]
    if isinstance(data, str) and is_sensitive_key(path.rsplit(".", 1)[-1]):
        return _resolve_env_placeholder(data, path, strict=True)
    return _copy_config_value(data)


def get(section: str, key: str | None = None, default: Any = None) -> Any:
    """获取配置项。

    用法::

        get("defaults", "ssh_user")           # 返回 "wasadmin"
        get("monitor", "services")            # 返回服务类型字典
        get("defaults")                        # 返回整个 defaults 字典

    安全说明（评审 #11）：load 时对**非敏感键**占位符保留原文不报错；
    敏感键（password/token/secret）占位符在**实际读取该键**时若环境变量
    未定义则抛 ``ConfigParseError``，防密钥静默缺失。

    拷贝语义：返回值始终与全局缓存隔离——dict/list 返回独立副本，
    不可变标量按原对象返回（与 deepcopy 等价）。标量读取因此不再调用
    ``copy.deepcopy``，嵌套容器走 :func:`_copy_config_value` 的专用浅遍历，
    避免每次读取都对整份配置做通用深拷贝。
    """
    cfg = _load_config_cached()
    section_data = cfg.get(section, {})
    if not isinstance(section_data, dict):
        return default
    if key is None:
        # OCR 批次二十五：整节返回也不能绕过敏感键严格解析。
        # _resolve_sensitive_subtree 已新建所有 dict/list，无需再叠加一次
        # deepcopy（原实现会把整节拷贝两遍）。
        return _resolve_sensitive_subtree(section_data, str(section))
    value = section_data.get(key, default)
    if isinstance(value, str) and is_sensitive_key(str(key)):
        return _resolve_env_placeholder(value, "{}.{}".format(section, key), strict=True)
    # 调用方修改返回的嵌套容器不得污染缓存；标量直接返回（不可变）。
    return _copy_config_value(value)


def get_services() -> dict[str, dict[str, str]]:
    """获取监控服务类型注册表。"""
    return cast(Dict[str, Dict[str, str]], get("monitor", "services", {}))


def get_ssh_user() -> str:
    """获取默认 SSH 用户。"""
    return cast(str, get("defaults", "ssh_user", "wasadmin"))


def get_encodings() -> Sequence[str]:
    """获取编码回退列表。"""
    return cast(
        Sequence[str],
        get("logging", "fallback_encodings", ["utf-8", "gbk", "gb18030", "latin-1"]),
    )


def reload_config() -> None:
    """强制重新加载配置（用于测试或配置热更新）。

    模块级 config 常量已收敛为惰性读取（common.settings / common.config），
    访问时实时读取最新配置；其余在 import 时把配置快照成常量的模块，各自在
    自己的文件里向 :mod:`common.runtime_refresh` 登记刷新钩子，这里统一回调。

    这样本模块不再 ``import`` 具体工具模块（依赖方向不再倒置），新增带快照
    的模块也无需回来改这个文件。
    """
    global _cache
    _cache = None
    load_config()
    refresh_runtime_snapshots()
