#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""``common/command_catalog.py`` 关键路径测试（值语义 / 校验 / 索引）。

与 ``tests/test_command_catalog.py`` 互补：那份测试关注「目录与业务模块一致」，
这里补齐 ``CommandSpec`` 的值语义、登记错误分支的中文报错文案，以及命令名 /
别名 / 分组 / 模块映射的查询行为。

所有会写模块级索引（``_SPECS`` / ``_NAME_INDEX`` / ``_ALIAS_INDEX``）的用例都在
``setUp`` 保存、``tearDown`` 恢复，避免污染同进程内的其他测试。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from common import command_catalog


class _CatalogIsolatedTest(unittest.TestCase):
    """保存/恢复命令目录的三个模块级索引。"""

    def setUp(self):
        self._saved_specs = list(command_catalog._SPECS)
        self._saved_names = dict(command_catalog._NAME_INDEX)
        self._saved_aliases = dict(command_catalog._ALIAS_INDEX)

    def tearDown(self):
        command_catalog._SPECS[:] = self._saved_specs
        command_catalog._NAME_INDEX.clear()
        command_catalog._NAME_INDEX.update(self._saved_names)
        command_catalog._ALIAS_INDEX.clear()
        command_catalog._ALIAS_INDEX.update(self._saved_aliases)


class CommandSpecValueSemanticsTest(unittest.TestCase):
    """``CommandSpec`` 是值对象：repr 稳定、相等/hash 一致。"""

    def test_repr_is_exact(self):
        spec = command_catalog.CommandSpec(
            name="demo",
            group="工具",
            help_text="说明",
            module="mod.demo",
            aliases=["d", "e"],
        )
        self.assertEqual(
            repr(spec),
            "CommandSpec(name='demo', group='工具', module='mod.demo', aliases=('d', 'e'))",
        )

    def test_repr_with_builtin_command(self):
        spec = command_catalog.CommandSpec(name="help", group="内置", help_text="帮助")
        self.assertEqual(
            repr(spec), "CommandSpec(name='help', group='内置', module=None, aliases=())"
        )

    def test_equality_and_hash_agree(self):
        left = command_catalog.CommandSpec("demo", "工具", "说明", "mod.demo", ("d",))
        right = command_catalog.CommandSpec("demo", "工具", "说明", "mod.demo", ["d"])
        self.assertEqual(left, right)
        self.assertEqual(hash(left), hash(right))
        self.assertEqual(len({left, right}), 1)
        self.assertEqual({left: "v"}[right], "v")

    def test_any_field_difference_breaks_equality(self):
        base = command_catalog.CommandSpec("demo", "工具", "说明", "mod.demo", ("d",))
        variants = [
            command_catalog.CommandSpec("demo2", "工具", "说明", "mod.demo", ("d",)),
            command_catalog.CommandSpec("demo", "监控", "说明", "mod.demo", ("d",)),
            command_catalog.CommandSpec("demo", "工具", "别说明", "mod.demo", ("d",)),
            command_catalog.CommandSpec("demo", "工具", "说明", None, ("d",)),
            command_catalog.CommandSpec("demo", "工具", "说明", "mod.demo", ("e",)),
        ]
        for other in variants:
            with self.subTest(other=repr(other)):
                self.assertNotEqual(base, other)

    def test_compare_with_non_command_spec_returns_not_implemented(self):
        spec = command_catalog.CommandSpec("demo", "工具", "说明")
        self.assertIs(spec.__eq__(object()), NotImplemented)
        # Python 的回退：``==`` 为 False、``!=`` 为 True，而不是抛异常
        self.assertFalse(spec == object())
        self.assertTrue(spec != object())

    def test_aliases_are_normalized_to_tuple_of_str(self):
        spec = command_catalog.CommandSpec("demo", "工具", "说明", aliases=[1, "b"])
        self.assertEqual(spec.aliases, ("1", "b"))


class RegistrationValidationTest(_CatalogIsolatedTest):
    """``register_command_spec`` 的校验分支：断言用户可见的中文报错。"""

    def test_non_command_spec_rejected(self):
        with self.assertRaises(TypeError) as ctx:
            command_catalog.register_command_spec("not-a-spec")  # type: ignore[arg-type]
        self.assertIn("register_command_spec 需要 CommandSpec", str(ctx.exception))

    def test_empty_command_name_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            command_catalog.register_command_spec(
                command_catalog.CommandSpec(name="   ", group="工具", help_text="x")
            )
        self.assertEqual(str(ctx.exception), "命令名不能为空")

    def test_unknown_group_rejected_with_available_groups(self):
        with self.assertRaises(ValueError) as ctx:
            command_catalog.register_command_spec(
                command_catalog.CommandSpec(name="zz-bad-group", group="不存在的组", help_text="x")
            )
        message = str(ctx.exception)
        self.assertIn("分组 '不存在的组' 未登记", message)
        self.assertIn("如需新分组", message)
        for group in command_catalog.group_order():
            self.assertIn(group, message)

    def test_duplicate_name_rejected_unless_replace(self):
        spec = command_catalog.CommandSpec("zz-keypaths-dup", "工具", "dup")
        command_catalog.register_command_spec(spec)
        with self.assertRaises(ValueError) as ctx:
            command_catalog.register_command_spec(spec)
        self.assertEqual(str(ctx.exception), "命令已登记: zz-keypaths-dup")
        # replace=True 允许覆盖
        command_catalog.register_command_spec(spec, replace=True)
        self.assertIs(command_catalog.get_command_spec("zz-keypaths-dup"), spec)

    def test_empty_alias_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            command_catalog.register_command_spec(
                command_catalog.CommandSpec("zz-empty-alias", "工具", "", aliases=("   ",))
            )
        self.assertEqual(str(ctx.exception), "命令 zz-empty-alias 的别名为空")

    def test_alias_equal_to_own_name_is_ignored(self):
        spec = command_catalog.CommandSpec("zz-self", "工具", "", aliases=("zz-self",))
        command_catalog.register_command_spec(spec)
        # 别名与命令名相同不进入别名索引，但命令本身仍可解析
        self.assertNotIn("zz-self", command_catalog.alias_map())
        self.assertIs(command_catalog.get_command_spec("zz-self"), spec)

    def test_alias_owned_by_another_command_rejected(self):
        command_catalog.register_command_spec(
            command_catalog.CommandSpec("zz-owner", "工具", "", aliases=("zz-shared",))
        )
        with self.assertRaises(ValueError) as ctx:
            command_catalog.register_command_spec(
                command_catalog.CommandSpec("zz-other", "工具", "", aliases=("zz-shared",))
            )
        message = str(ctx.exception)
        self.assertIn("别名 'zz-shared' 已被命令 zz-owner 占用", message)
        self.assertIn("登记 zz-other 时", message)

    def test_alias_matching_existing_command_name_rejected(self):
        command_catalog.register_command_spec(command_catalog.CommandSpec("zz-real", "工具", ""))
        with self.assertRaises(ValueError) as ctx:
            command_catalog.register_command_spec(
                command_catalog.CommandSpec("zz-new", "工具", "", aliases=("zz-real",))
            )
        self.assertIn("别名 'zz-real' 已被命令 zz-real 占用", str(ctx.exception))

    def test_alias_name_conflict_guard(self):
        # 正常登记路径会在别名索引处先报错；这里构造一个历史遗留的别名
        # （别名指向的命令名已被移除），覆盖 _validate_alias 的第二道防线。
        command_catalog.register_command_spec(
            command_catalog.CommandSpec("zz-name-holder", "工具", "")
        )
        command_catalog._ALIAS_INDEX["zz-name-holder"] = "zz-stale-owner"
        with self.assertRaises(ValueError) as ctx:
            command_catalog.register_command_spec(
                command_catalog.CommandSpec(
                    "zz-stale-owner", "工具", "", aliases=("zz-name-holder",)
                )
            )
        message = str(ctx.exception)
        self.assertIn("别名 'zz-name-holder' 与已有命令名冲突", message)
        self.assertIn("登记 zz-stale-owner 时", message)

    def test_replace_removes_old_aliases(self):
        before = len(command_catalog.iter_commands())
        command_catalog.register_command_spec(
            command_catalog.CommandSpec("zz-repl", "工具", "旧", aliases=("zz-old",))
        )
        command_catalog.register_command_spec(
            command_catalog.CommandSpec("zz-repl", "工具", "新", aliases=("zz-new",)),
            replace=True,
        )
        self.assertEqual(len(command_catalog.iter_commands()), before + 1)
        self.assertNotIn("zz-old", command_catalog.alias_map())
        self.assertIsNone(command_catalog.get_command_spec("zz-old"))
        self.assertEqual(command_catalog.get_command_spec("zz-new").help_text, "新")

    def test_replace_without_aliases_drops_all_old_aliases(self):
        command_catalog.register_command_spec(
            command_catalog.CommandSpec("zz-repl2", "工具", "旧", aliases=("zz-old2",))
        )
        command_catalog.register_command_spec(
            command_catalog.CommandSpec("zz-repl2", "工具", "新"), replace=True
        )
        self.assertNotIn("zz-old2", command_catalog.alias_map())
        self.assertEqual(command_catalog.get_command_spec("zz-repl2").aliases, ())


class LookupAndIndexTest(_CatalogIsolatedTest):
    """查询 / 映射：别名解析、空输入、副本语义与稳定顺序。"""

    def test_lookup_by_name_alias_and_whitespace(self):
        self.assertEqual(command_catalog.get_command_spec("monitor").name, "monitor")
        self.assertEqual(command_catalog.get_command_spec("nacos").name, "check-nacos")
        self.assertEqual(command_catalog.get_command_spec("  monitor  ").name, "monitor")
        self.assertIs(
            command_catalog.get_command_spec("monitor"),
            command_catalog.get_command_spec("  monitor  "),
        )

    def test_unknown_and_blank_input_returns_none(self):
        for value in ("no-such-command-xyz", "", "   ", None):
            with self.subTest(value=value):
                self.assertIsNone(command_catalog.get_command_spec(value))

    def test_alias_map_is_a_copy(self):
        alias_map = command_catalog.alias_map()
        self.assertEqual(alias_map.get("nacos"), "check-nacos")
        alias_map["zz-injected"] = "monitor"
        self.assertNotIn("zz-injected", command_catalog.alias_map())

    def test_module_map_contains_only_business_commands(self):
        module_map = command_catalog.module_map()
        self.assertEqual(module_map["monitor"], "modules.monitor.process_monitor.monitor")
        self.assertEqual(module_map["alert"], "modules.alert.sendsms.alert")
        for builtin in ("help", "version", "remote", "search", "config"):
            self.assertNotIn(builtin, module_map)
        # 别名不是映射键；每个值的模块路径都与登记项一致
        self.assertNotIn("nacos", module_map)
        for name, module_path in module_map.items():
            self.assertTrue(module_path)
            self.assertEqual(command_catalog.get_command_spec(name).module, module_path)

    def test_group_order_is_stable(self):
        self.assertEqual(
            command_catalog.group_order(),
            ("监控", "数据", "部署", "告警", "工具", "菜单", "内置"),
        )

    def test_commands_in_group_keeps_declaration_order(self):
        names = [spec.name for spec in command_catalog.commands_in_group("监控")]
        # 其他测试可能追加 zz- 前缀的临时登记（追加在末尾），只校验内置顺序。
        names = [name for name in names if not name.startswith("zz-")]
        self.assertEqual(
            names, ["monitor", "check-nacos", "check-nginx", "check-files", "dispatch"]
        )
        self.assertEqual(command_catalog.commands_in_group("不存在的组"), [])

    def test_iter_commands_order_and_type(self):
        specs = command_catalog.iter_commands()
        self.assertIsInstance(specs, tuple)
        canonical = [spec.name for spec in specs if not spec.name.startswith("zz-")]
        self.assertEqual(canonical[0], "monitor")
        self.assertEqual(canonical[-1], "version")

    def test_all_command_names_includes_aliases_without_duplicates(self):
        names = command_catalog.all_command_names()
        self.assertEqual(names[0], "monitor")
        self.assertIn("nacos", names)
        self.assertEqual(len(names), len(set(names)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
