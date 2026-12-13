#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
config_validator.py - 配置验证模块

提供配置文件验证、Schema 定义、验证错误处理等功能。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import yaml


@dataclass
class ValidationError:
    """验证错误"""

    path: str
    message: str
    expected_type: str | None = None
    actual_value: Any = None


class ConfigSchema:
    """配置 Schema 定义"""

    def __init__(
        self,
        required_fields: dict[str, type] | None = None,
        optional_fields: dict[str, type] | None = None,
        nested_schemas: dict[str, "ConfigSchema"] | None = None,
    ):
        """初始化 Schema

        Args:
            required_fields: 必填字段及其类型
            optional_fields: 可选字段及其类型
            nested_schemas: 嵌套 Schema
        """
        self.required_fields = required_fields or {}
        self.optional_fields = optional_fields or {}
        self.nested_schemas = nested_schemas or {}

    def validate(self, config: dict[str, Any], path: str = "") -> list[ValidationError]:
        """验证配置

        Args:
            config: 配置字典
            path: 配置路径（用于错误定位）

        Returns:
            验证错误列表
        """
        # OCR 批次七：根必须是 mapping——YAML 根为标量/列表时，
        # 后面的 `in` 成员检查与下标访问会抛 TypeError 或产出误导性错误。
        if not isinstance(config, dict):
            return [
                ValidationError(
                    path=path,
                    message="配置根节点必须是 mapping（dict）",
                    expected_type="dict",
                    actual_value=type(config).__name__,
                )
            ]

        errors: list[ValidationError] = []
        # 校验顺序固定：必填字段 → 可选字段 → 嵌套 schema，错误消息中的
        # path 拼接保持一致。
        errors.extend(self._validate_required_fields(config, path))
        errors.extend(self._validate_optional_fields(config, path))
        errors.extend(self._validate_nested_schemas(config, path))
        return errors

    @staticmethod
    def _field_path(path: str, field_name: str) -> str:
        """拼接错误定位路径（根路径为空时不加前导点）。"""
        return f"{path}.{field_name}" if path else field_name

    def _validate_required_fields(self, config: dict[str, Any], path: str) -> list[ValidationError]:
        """验证必填字段：缺失与类型错误。"""
        errors: list[ValidationError] = []
        for field_name, expected_type in self.required_fields.items():
            if field_name not in config:
                errors.append(
                    ValidationError(
                        path=self._field_path(path, field_name),
                        message=f"缺少必填字段: {field_name}",
                        expected_type=expected_type.__name__,
                    )
                )
            elif not self._type_matches(config[field_name], expected_type):
                errors.append(
                    ValidationError(
                        path=self._field_path(path, field_name),
                        message=f"字段类型错误: {field_name}",
                        expected_type=expected_type.__name__,
                        actual_value=type(config[field_name]).__name__,
                    )
                )
        return errors

    def _validate_optional_fields(self, config: dict[str, Any], path: str) -> list[ValidationError]:
        """验证可选字段：存在时检查类型。"""
        errors: list[ValidationError] = []
        for field_name, expected_type in self.optional_fields.items():
            if field_name in config and not self._type_matches(config[field_name], expected_type):
                errors.append(
                    ValidationError(
                        path=self._field_path(path, field_name),
                        message=f"字段类型错误: {field_name}",
                        expected_type=expected_type.__name__,
                        actual_value=type(config[field_name]).__name__,
                    )
                )
        return errors

    def _validate_nested_schemas(self, config: dict[str, Any], path: str) -> list[ValidationError]:
        """验证嵌套 Schema：值必须是 mapping，再递归校验。"""
        errors: list[ValidationError] = []
        # OCR 批次七：先确认值确实是 mapping——标量/列表传下去会在
        # schema.validate 内部抛 TypeError 或产出误导性错误。
        for field_name, schema in self.nested_schemas.items():
            if field_name not in config:
                continue
            nested_path = self._field_path(path, field_name)
            nested_value = config[field_name]
            if not isinstance(nested_value, dict):
                errors.append(
                    ValidationError(
                        path=nested_path,
                        message=f"字段类型错误: {field_name} 应为 mapping",
                        expected_type="dict",
                        actual_value=type(nested_value).__name__,
                    )
                )
                continue
            errors.extend(schema.validate(nested_value, nested_path))
        return errors

    @staticmethod
    def _type_matches(value: Any, expected_type: type) -> bool:
        """类型匹配（OCR 批次二十五：bool 是 int 的子类，YAML 布尔值
        会通过 isinstance(value, int) 检查，必须在期望 int/float 时显式拒绝）。"""
        if isinstance(value, bool) and expected_type is not bool:
            return False
        return isinstance(value, expected_type)


# 预定义的配置 Schema
#
# [EXTENSION] 业务节白名单不再手工维护：从 common.framework_config._DEFAULTS 的
# 顶层键派生（default_section_names()）。新增业务配置节时只改默认值表一处，
# 校验器自动认得该节；下面的 _FALLBACK_SECTIONS 只在默认值表不可导入时兜底
# （例如依赖缺失的极端情况），正常路径不会用到。

#: 必填顶层节（校验器要求存在）
_REQUIRED_SECTIONS: dict[str, type] = {
    "defaults": dict,
    "network": dict,
}

#: 兜底：默认值表不可导入时使用的业务节名单（历史全量）
_FALLBACK_SECTIONS: tuple[str, ...] = (
    "inventory",
    "ansible",
    "logging",
    "temp",
    "monitor",
    "deploy",
    "alert",
    "sql",
    "clickhouse",
    "redis",
    "gonghao",
    "hint_analyzer",
    "ansible_playbook",
    "query_and_update",
    "beifen",
    "dispatch_monitor",
    "dpzs",
    "check_files",
    "check_nacos",
    "sendsms",
    "ch_query",
)


def optional_section_names() -> list[str]:
    """返回配置校验器认的「可选业务节」名（排序）。"""
    try:
        from common.framework_config import default_section_names

        names = [name for name in default_section_names() if name not in _REQUIRED_SECTIONS]
    except ImportError:  # pragma: no cover - 仅在默认值表不可导入时走到
        names = list(_FALLBACK_SECTIONS)
    return names


def _optional_section_types() -> dict[str, type]:
    """可选业务节 -> 期望类型（目前统一为 dict）。"""
    return dict.fromkeys(optional_section_names(), dict)


FRAMEWORK_SCHEMA = ConfigSchema(
    required_fields=dict(_REQUIRED_SECTIONS),
    optional_fields=_optional_section_types(),
    nested_schemas={
        "defaults": ConfigSchema(
            required_fields={
                "ssh_user": str,
                "ssh_timeout": int,
            },
            optional_fields={
                "connect_timeout": int,
                "command_timeout": int,
                "scp_timeout": int,
                "rsync_timeout": int,
                "parallel_workers": int,
                "batch_size": int,
                "max_workers": int,
                "max_parallel_count": int,
            },
        ),
        "network": ConfigSchema(
            required_fields={
                "default_subnet": str,
            },
        ),
        "monitor": ConfigSchema(
            optional_fields={
                "services": dict,
            },
        ),
        "sql": ConfigSchema(
            required_fields={
                "mysql_paths": list,
                "mysqldump_paths": list,
                "allowed_output_dirs": list,
                "max_db_connections": int,
                "max_tasks": int,
                "disallow_functions": list,
            },
            optional_fields={
                "default_login_path": str,
                "default_database": str,
                "default_character_set": str,
                "default_timeout": int,
            },
        ),
        "clickhouse": ConfigSchema(
            required_fields={
                "client_paths": list,
                "default_host": str,
                "default_port": int,
                "default_user": str,
                "default_password": str,
                "default_database": str,
                "default_timeout": int,
                "disallow_functions": list,
            },
            optional_fields={
                "decrypt_tool": str,
                "encrypted_password": str,
                "decrypt_stdin": bool,
            },
        ),
        "redis": ConfigSchema(
            optional_fields={
                "decrypt_tool": str,
                "key_prefix": str,
                "ip_map": dict,
                "ip_labels": dict,
                "default_port": int,
                "default_cli_path": str,
                "reload_wait_sec": int,
                "reload_max_retries": int,
                "default_ip_num": str,
            },
        ),
        "gonghao": ConfigSchema(
            optional_fields={
                "base_dir": str,
                "remote_log_path": str,
                "log_base_path": str,
                "log_file_prefix": str,
                "threshold": int,
                "log_backup_group": str,
                "log_backup_mpaasend_pattern": str,
                "log_backup_user": str,
                "special_rules": list,
                "batch_size": int,
                "find_timeout": int,
                "read_batch_timeout": int,
            },
        ),
        "hint_analyzer": ConfigSchema(
            optional_fields={
                "large_table_threshold": int,
                "small_driver_threshold": int,
                "hash_join_threshold": int,
                "large_resultset_threshold": int,
                "join_multiplier": int,
            },
        ),
        "ansible_playbook": ConfigSchema(
            optional_fields={
                "jar": str,
                "service": str,
            },
        ),
        "ansible": ConfigSchema(
            optional_fields={
                "playbook_dir": str,
                "playbook_bin": str,
                "inventory_bin": str,
            },
        ),
        "query_and_update": ConfigSchema(
            optional_fields={
                "sep": str,
                "table": str,
                "login_path": str,
                "mysql_host": str,
                "mysql_port": int,
                "mysql_user": str,
                "mysql_password": str,
            },
        ),
        "beifen": ConfigSchema(
            optional_fields={
                "default_deploy_base": str,
                "parallel_max_workers": int,
            },
        ),
        "dispatch_monitor": ConfigSchema(
            optional_fields={
                "monitor_script": str,
            },
        ),
        "dpzs": ConfigSchema(
            optional_fields={
                "default_src_dir": str,
                # [EXTENSION] 通用字段采集模式配置块（file/separator/prefix/key_field/time_field/fields）
                "collect": dict,
            },
        ),
        "check_files": ConfigSchema(
            optional_fields={
                "output_dir": str,
                "config_json": str,
                "output_retention_days": int,
            },
        ),
        "check_nacos": ConfigSchema(
            optional_fields={
                "nacos_group": str,
            },
        ),
        "sendsms": ConfigSchema(
            optional_fields={
                "remote_cmd_prefix": str,
            },
        ),
        "ch_query": ConfigSchema(
            optional_fields={
                "timeout": int,
                "max_display_rows": int,
                "max_cell_width": int,
                "default_limit": int,
                "max_range_hours": int,
                "sql_time_format": str,
                "default_database": str,
            },
        ),
    },
)


def validate_config_file(
    config_path: str,
    schema: ConfigSchema | None = None,
) -> tuple[bool, list[ValidationError]]:
    """验证配置文件

    Args:
        config_path: 配置文件路径
        schema: 配置 Schema

    Returns:
        (是否验证通过, 错误列表)
    """
    if not os.path.exists(config_path):
        return False, [
            ValidationError(
                path=config_path,
                message=f"配置文件不存在: {config_path}",
            )
        ]

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
        return False, [
            ValidationError(
                path=config_path,
                message=f"配置文件解析失败: {e!s}",
            )
        ]

    if schema is None:
        schema = FRAMEWORK_SCHEMA

    errors = schema.validate(config)
    return len(errors) == 0, errors


def validate_config_dict(
    config: dict[str, Any],
    schema: ConfigSchema | None = None,
) -> tuple[bool, list[ValidationError]]:
    """验证配置字典

    Args:
        config: 配置字典
        schema: 配置 Schema

    Returns:
        (是否验证通过, 错误列表)
    """
    if schema is None:
        schema = FRAMEWORK_SCHEMA

    errors = schema.validate(config)
    return len(errors) == 0, errors


def format_validation_errors(errors: list[ValidationError]) -> str:
    """格式化验证错误

    Args:
        errors: 错误列表

    Returns:
        格式化的错误信息
    """
    if not errors:
        return "验证通过"

    lines = ["配置验证失败:"]
    for error in errors:
        lines.append(f"  - {error.path}: {error.message}")
        if error.expected_type:
            lines.append(f"    期望类型: {error.expected_type}")
        if error.actual_value is not None:
            lines.append(f"    实际类型: {error.actual_value}")

    return "\n".join(lines)
