#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""common/config_validator.py 单测：Schema 校验、文件/字典入口、错误格式化。

只使用临时目录与内存字典，不读写生产配置、不访问网络。
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common import config_validator as cv
from common.config_validator import (
    FRAMEWORK_SCHEMA,
    ConfigSchema,
    ValidationError,
    format_validation_errors,
    optional_section_names,
    validate_config_dict,
    validate_config_file,
)


def _minimal_config():
    """能通过 FRAMEWORK_SCHEMA 的最小配置。"""
    return {
        "defaults": {"ssh_user": "wasadmin", "ssh_timeout": 60},
        "network": {"default_subnet": "10.0.0."},
    }


class ConfigSchemaValidateTest(unittest.TestCase):
    def test_root_must_be_mapping(self):
        errors = ConfigSchema(required_fields={"a": str}).validate(["not", "a", "dict"])
        self.assertEqual(len(errors), 1)
        self.assertIn("mapping", errors[0].message)
        self.assertEqual(errors[0].actual_value, "list")

    def test_root_error_keeps_given_path(self):
        errors = ConfigSchema().validate("scalar", path="root.child")
        self.assertEqual(errors[0].path, "root.child")

    def test_missing_required_field(self):
        schema = ConfigSchema(required_fields={"name": str})
        errors = schema.validate({})
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].path, "name")
        self.assertIn("缺少必填字段", errors[0].message)
        self.assertEqual(errors[0].expected_type, "str")

    def test_missing_required_field_under_nested_path(self):
        schema = ConfigSchema(required_fields={"name": str})
        errors = schema.validate({}, path="parent")
        self.assertEqual(errors[0].path, "parent.name")

    def test_required_wrong_type(self):
        schema = ConfigSchema(required_fields={"port": int})
        errors = schema.validate({"port": "8080"})
        self.assertEqual(len(errors), 1)
        self.assertIn("字段类型错误", errors[0].message)
        self.assertEqual(errors[0].actual_value, "str")

    def test_bool_is_not_accepted_as_int(self):
        """bool 是 int 子类，YAML 的 true 不能冒充数字配置。"""
        schema = ConfigSchema(required_fields={"timeout": int})
        errors = schema.validate({"timeout": True})
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].actual_value, "bool")

    def test_bool_accepted_when_expected_is_bool(self):
        schema = ConfigSchema(required_fields={"enabled": bool})
        self.assertEqual(schema.validate({"enabled": True}), [])

    def test_int_accepted_as_float_subclass_case(self):
        schema = ConfigSchema(required_fields={"ratio": float})
        self.assertEqual(schema.validate({"ratio": 0.5}), [])

    def test_optional_field_wrong_type(self):
        schema = ConfigSchema(optional_fields={"batch": int})
        self.assertEqual(schema.validate({}), [])
        errors = schema.validate({"batch": "many"})
        self.assertEqual(len(errors), 1)
        self.assertIn("字段类型错误", errors[0].message)

    def test_nested_schema_recurses(self):
        schema = ConfigSchema(nested_schemas={"child": ConfigSchema(required_fields={"x": int})})
        errors = schema.validate({"child": {"x": "bad"}}, path="root")
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].path, "root.child.x")

    def test_nested_value_not_mapping(self):
        schema = ConfigSchema(nested_schemas={"child": ConfigSchema()})
        errors = schema.validate({"child": ["list"]})
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].expected_type, "dict")
        self.assertIn("应为 mapping", errors[0].message)

    def test_nested_absent_is_ignored(self):
        schema = ConfigSchema(nested_schemas={"child": ConfigSchema(required_fields={"x": int})})
        self.assertEqual(schema.validate({}), [])

    def test_type_matches_static_method(self):
        self.assertFalse(ConfigSchema._type_matches(True, int))
        self.assertTrue(ConfigSchema._type_matches(True, bool))
        self.assertTrue(ConfigSchema._type_matches(1, int))
        self.assertFalse(ConfigSchema._type_matches("x", int))


class FrameworkSchemaTest(unittest.TestCase):
    def test_optional_section_names_excludes_required(self):
        names = optional_section_names()
        self.assertIn("monitor", names)
        self.assertNotIn("defaults", names)
        self.assertNotIn("network", names)
        self.assertEqual(names, sorted(names))

    def test_optional_section_names_falls_back_when_defaults_unavailable(self):
        with mock.patch(
            "common.framework_config.default_section_names", side_effect=RuntimeError("boom")
        ):
            names = optional_section_names()
        self.assertIn("inventory", names)
        self.assertIn("beifen", names)
        self.assertNotIn("defaults", names)

    def test_minimal_config_passes(self):
        ok, errors = validate_config_dict(_minimal_config())
        self.assertTrue(ok)
        self.assertEqual(errors, [])

    def test_repository_framework_yaml_passes(self):
        ok, errors = validate_config_file(os.path.join(REPO_ROOT, "framework.yaml"))
        self.assertTrue(ok, format_validation_errors(errors))

    def test_missing_required_sections(self):
        ok, errors = validate_config_dict({})
        self.assertFalse(ok)
        paths = {error.path for error in errors}
        self.assertIn("defaults", paths)
        self.assertIn("network", paths)

    def test_bad_nested_types(self):
        config = _minimal_config()
        config["defaults"]["ssh_timeout"] = "60"
        config["network"]["default_subnet"] = 10
        ok, errors = validate_config_dict(config)
        self.assertFalse(ok)
        paths = {error.path for error in errors}
        self.assertIn("defaults.ssh_timeout", paths)
        self.assertIn("network.default_subnet", paths)

    def test_optional_section_must_be_mapping(self):
        config = _minimal_config()
        config["monitor"] = "not-a-dict"
        ok, errors = validate_config_dict(config)
        self.assertFalse(ok)
        self.assertTrue(any(error.path == "monitor" for error in errors))

    def test_unknown_section_is_allowed(self):
        """未知顶层节不报错（前向兼容由下游自行忽略）。"""
        config = _minimal_config()
        config["unknown_future_section"] = {"x": 1}
        ok, _ = validate_config_dict(config)
        self.assertTrue(ok)


class ValidateConfigFileTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="xhm_cv_")

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write(self, name, text):
        path = os.path.join(self.tmpdir, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_missing_file(self):
        ok, errors = validate_config_file(os.path.join(self.tmpdir, "nope.yaml"))
        self.assertFalse(ok)
        self.assertEqual(len(errors), 1)
        self.assertIn("配置文件不存在", errors[0].message)

    def test_invalid_yaml(self):
        path = self._write("bad.yaml", "a: [unclosed\n  b: :\n")
        ok, errors = validate_config_file(path)
        self.assertFalse(ok)
        self.assertIn("配置文件解析失败", errors[0].message)
        self.assertEqual(errors[0].path, path)

    def test_empty_file_treated_as_empty_mapping(self):
        path = self._write("empty.yaml", "")
        ok, errors = validate_config_file(path)
        self.assertFalse(ok)
        self.assertTrue(any("defaults" in error.path for error in errors))

    def test_valid_file_default_schema(self):
        path = self._write(
            "ok.yaml",
            'defaults:\n  ssh_user: u\n  ssh_timeout: 5\nnetwork:\n  default_subnet: "10."\n',
        )
        ok, errors = validate_config_file(path)
        self.assertTrue(ok)
        self.assertEqual(errors, [])

    def test_custom_schema(self):
        path = self._write("custom.yaml", "name: x\n")
        schema = ConfigSchema(required_fields={"name": str, "id": int})
        ok, errors = validate_config_file(path, schema)
        self.assertFalse(ok)
        self.assertEqual([error.path for error in errors], ["id"])

    def test_root_list_rejected(self):
        path = self._write("list.yaml", "- a\n- b\n")
        ok, errors = validate_config_file(path)
        self.assertFalse(ok)
        self.assertIn("mapping", errors[0].message)


class ValidateConfigDictTest(unittest.TestCase):
    def test_custom_schema(self):
        schema = ConfigSchema(required_fields={"x": int})
        ok, errors = validate_config_dict({"x": 1}, schema)
        self.assertTrue(ok)
        self.assertEqual(errors, [])

    def test_default_schema_used_when_none(self):
        ok, errors = validate_config_dict(_minimal_config(), None)
        self.assertTrue(ok)
        self.assertEqual(errors, [])


class FormatValidationErrorsTest(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(format_validation_errors([]), "验证通过")

    def test_full_error_details(self):
        errors = [
            ValidationError(
                path="a.b",
                message="字段类型错误: b",
                expected_type="int",
                actual_value="str",
            ),
            ValidationError(path="c", message="缺少必填字段: c"),
        ]
        text = format_validation_errors(errors)
        self.assertIn("配置验证失败:", text)
        self.assertIn("a.b: 字段类型错误: b", text)
        self.assertIn("期望类型: int", text)
        self.assertIn("实际类型: str", text)
        self.assertIn("c: 缺少必填字段: c", text)
        self.assertNotIn("期望类型: None", text)

    def test_actual_value_none_not_rendered(self):
        text = format_validation_errors([ValidationError(path="p", message="m", expected_type="")])
        self.assertNotIn("实际类型", text)
        self.assertNotIn("期望类型", text)


class ModuleSurfaceTest(unittest.TestCase):
    def test_framework_schema_has_required_and_nested(self):
        self.assertIsInstance(FRAMEWORK_SCHEMA, ConfigSchema)
        self.assertIn("defaults", FRAMEWORK_SCHEMA.nested_schemas)
        self.assertIn("network", FRAMEWORK_SCHEMA.nested_schemas)

    def test_fallback_section_list_is_tuple(self):
        self.assertIsInstance(cv._FALLBACK_SECTIONS, tuple)
        self.assertGreater(len(cv._FALLBACK_SECTIONS), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
