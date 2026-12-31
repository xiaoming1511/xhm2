# -*- coding: utf-8 -*-
"""``common.remote_ops`` 登记表与安全 guard 的分支回归测试。

覆盖现有用例未触达的路径：

* 登记参数校验（空名、空白、空 playbook、非法 min_args、不可调用回调、重名）；
* 内置 builder 的位置参数 → extra vars 映射；
* 目标数量上限的配置读取回退（环境变量缺失、配置层异常、非数字、负数）；
* 清单 token 为空、target 缺失、clean 参数含 shell 元字符等拒绝分支。

所有用例只操作内存登记表与 mock 边界，不连接任何真实主机。
"""

import io
import os
import sys
import unittest
from contextlib import redirect_stderr
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import remote_ops
from common.exceptions import XhmError
from common.remote_ops import (
    DEFAULT_MAX_TARGETS,
    REJECT_REASON_KEY,
    _check_target_guard,
    _configured_max_targets,
    _target_host_count,
    apply_clean_guard,
    available_remote_ops,
    get_remote_op,
    is_broadcast_target,
    register_remote_op,
)


def _builder(positional):
    return {"target": positional[0]}


class RegisterRemoteOpValidationTest(unittest.TestCase):
    """登记时的参数校验：错误必须在启动期暴露，文案要能直接指导修复。"""

    def setUp(self):
        # 每个用例使用空登记表，避免污染模块级内置操作与用例间串扰。
        self._registry = mock.patch.dict(remote_ops._REMOTE_OPS, {}, clear=True)
        self._registry.start()

    def tearDown(self):
        self._registry.stop()

    def test_empty_or_non_string_name_rejected(self):
        for name in ("", "   ", None):
            with self.subTest(name=name):
                with self.assertRaises(ValueError) as ctx:
                    register_remote_op(name, "pb", 1, _builder)
                self.assertIn("远程操作名不能为空", str(ctx.exception))

    def test_whitespace_in_name_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            register_remote_op("re mote", "pb", 1, _builder)
        self.assertIn("不能包含空白字符", str(ctx.exception))

    def test_empty_playbook_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            register_remote_op("op", "  ", 1, _builder)
        self.assertIn("playbook 名不能为空", str(ctx.exception))

    def test_negative_min_args_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            register_remote_op("op", "pb", -1, _builder)
        self.assertIn("min_args 必须是非负整数", str(ctx.exception))

    def test_non_callable_builder_rejected(self):
        with self.assertRaises(TypeError) as ctx:
            register_remote_op("op", "pb", 1, "not-callable")
        self.assertIn("build_extra_vars 必须可调用", str(ctx.exception))

    def test_non_callable_guard_rejected(self):
        with self.assertRaises(TypeError) as ctx:
            register_remote_op("op", "pb", 1, _builder, guard="not-callable")
        self.assertIn("guard 必须可调用", str(ctx.exception))

    def test_duplicate_name_rejected_without_replace(self):
        register_remote_op("op", "pb", 1, _builder)
        with self.assertRaises(ValueError) as ctx:
            register_remote_op("op", "pb2", 1, _builder)
        self.assertIn("已登记", str(ctx.exception))
        self.assertIn("replace=True", str(ctx.exception))

    def test_replace_overwrites_existing_registration(self):
        register_remote_op("op", "pb", 1, _builder)
        replacement = register_remote_op("op", "pb2", 2, _builder, replace=True)
        self.assertIs(get_remote_op("op"), replacement)
        self.assertEqual(replacement.playbook, "pb2")
        self.assertEqual(replacement.min_args, 2)

    def test_allow_kv_extras_requires_explicit_whitelist(self):
        with self.assertRaises(ValueError) as ctx:
            register_remote_op("op", "pb", 1, _builder, allow_kv_extras=True)
        self.assertIn("allowed_kv_keys", str(ctx.exception))

    def test_allow_kv_extras_whitelist_rejects_bad_keys(self):
        for bad in (("",), ("_internal",), ("has space",), ("k=v",), (1,)):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    register_remote_op(
                        "op",
                        "pb",
                        1,
                        _builder,
                        allow_kv_extras=True,
                        allowed_kv_keys=bad,  # type: ignore[arg-type]
                    )

    def test_allow_kv_extras_whitelist_normalized(self):
        op = register_remote_op(
            "op",
            "pb",
            1,
            _builder,
            allow_kv_extras=True,
            allowed_kv_keys=(" clean_dir ", "clean_pattern"),
        )
        self.assertTrue(op.allow_kv_extras)
        self.assertEqual(op.allowed_kv_keys, frozenset({"clean_dir", "clean_pattern"}))
        # allow_kv_extras=False 时即使误传白名单也保持空集合（不接受任何 k=v）。
        plain = register_remote_op("plain", "pb", 1, _builder, allowed_kv_keys=("anything",))
        self.assertFalse(plain.allow_kv_extras)
        self.assertEqual(plain.allowed_kv_keys, frozenset())

    def test_name_is_stripped_and_lookup_tolerates_spaces(self):
        op = register_remote_op("  op  ", " pb ", 0, _builder)
        self.assertEqual(op.name, "op")
        self.assertEqual(op.playbook, "pb")
        self.assertIs(get_remote_op("  op  "), op)
        self.assertIsNone(get_remote_op(None))


class RegistryHelpersTest(unittest.TestCase):
    """登记表派生视图（用法表/数量/映射）反映真实内置操作。"""

    def test_available_remote_ops_sorted_and_contains_builtins(self):
        names = available_remote_ops()
        self.assertEqual(names, sorted(names))
        self.assertLessEqual({"archive", "clean", "cmd", "cfg", "copy", "fetch"}, set(names))

    def test_remote_ops_table_maps_name_to_playbook(self):
        table = remote_ops.remote_ops_table()
        self.assertEqual(table["clean"], "clean")
        self.assertEqual(table["archive"], "archive")


class BuiltinExtraVarsBuilderTest(unittest.TestCase):
    """内置 builder 把位置参数映射为 playbook 需要的 extra vars。"""

    @staticmethod
    def _build(name, positional):
        return get_remote_op(name).build_extra_vars(positional)

    def test_cmd_builder_joins_remaining_words(self):
        self.assertEqual(
            self._build("cmd", ["host1", "echo", "hello", "world"]),
            {"target": "host1", "cmd": "echo hello world"},
        )

    def test_cfg_builder(self):
        self.assertEqual(
            self._build("cfg", ["host1", "/etc/app.conf"]),
            {"target": "host1", "config_path": "/etc/app.conf"},
        )

    def test_copy_builder(self):
        """模式三（远端→远端）：没有 local 写法，形状保持不变。"""
        self.assertEqual(
            self._build("copy", ["src_host", "/src", "dest_host", "/dest"]),
            {
                "src_host": "src_host",
                "src_path": "/src",
                "dest_host": "dest_host",
                "dest_path": "/dest",
            },
        )

    def test_copy_builder_translates_literal_local_to_marker_and_localhost(self):
        """模式一：``local`` 必须同时写成 ``src`` 标记与 ``localhost`` 主机名。

        ``remote_copy.yml`` 的 ``_is_src_local`` 读的是 ``src``（不是
        ``src_host``），而 ``hosts:``/``delegate_to:`` 只认真实主机名。
        只给 ``src_host=local`` 会让模式一匹配不到主机、exit 0 且零文件。
        """
        for token in ("local", "LOCAL", " Local "):
            with self.subTest(token=token):
                self.assertEqual(
                    self._build("copy", [token, "/tmp/app.jar", "jar_a", "/projects/"]),
                    {
                        "src_host": "localhost",
                        "src": "local",
                        "src_path": "/tmp/app.jar",
                        "dest_host": "jar_a",
                        "dest_path": "/projects/",
                    },
                )

    def test_copy_builder_translates_local_destination(self):
        """模式二：``dest=local`` 同理，否则会去 ssh 一个叫 ``local`` 的主机。"""
        self.assertEqual(
            self._build("copy", ["jar_a", "/logs/app.log", "local", "/tmp/logs/"]),
            {
                "src_host": "jar_a",
                "src_path": "/logs/app.log",
                "dest_host": "localhost",
                "dest": "local",
                "dest_path": "/tmp/logs/",
            },
        )

    def test_copy_builder_does_not_translate_localhost_or_group(self):
        """``localhost`` 是真实主机名，组名也原样保留：两者都不是 ``local``。"""
        self.assertEqual(
            self._build("copy", ["localhost", "/tmp/a", "jar_a", "/projects/"]),
            {
                "src_host": "localhost",
                "src_path": "/tmp/a",
                "dest_host": "jar_a",
                "dest_path": "/projects/",
            },
        )
        self.assertNotIn("src", self._build("copy", ["localhost", "/tmp/a", "jar_a", "/projects/"]))
        self.assertEqual(
            self._build("copy", ["jar_b", "/tmp/a", "localhost", "/projects/"]),
            {
                "src_host": "jar_b",
                "src_path": "/tmp/a",
                "dest_host": "localhost",
                "dest_path": "/projects/",
            },
        )

    def test_fetch_builder_marks_destination_as_local(self):
        """fetch 固定模式二：``dest=local``，并补上 ``delegate_to`` 需要的 dest_host。

        ``delegate_to: "{{ dest_host }}"`` 在 ``when:`` 之前渲染，旧实现缺这个键
        时 fetch 直接 ``'dest_host' is undefined``（连拉取分支都到不了）。
        """
        self.assertEqual(
            self._build("fetch", ["src_host", "/src", "/dest"]),
            {
                "src_host": "src_host",
                "src_path": "/src",
                "dest": "local",
                "dest_host": "localhost",
                "dest_path": "/dest",
            },
        )

    def test_fetch_builder_translates_literal_local_source_host(self):
        """``fetch local`` 的源主机名同样不能原样交给 Ansible 当主机匹配。"""
        for token in ("local", "LOCAL"):
            with self.subTest(token=token):
                built = self._build("fetch", [token, "/src", "/dest"])
                self.assertEqual(built["src_host"], "localhost")
                # 不写 src 标记：fetch 始终是模式二，写 src=local 会额外触发模式一。
                self.assertNotIn("src", built)
                self.assertEqual(built["dest"], "local")
                self.assertEqual(built["dest_host"], "localhost")

    def test_fetch_builder_does_not_translate_localhost_or_group(self):
        for src_host in ("localhost", "log"):
            with self.subTest(src_host=src_host):
                built = self._build("fetch", [src_host, "/src", "/dest"])
                self.assertEqual(built["src_host"], src_host)
                self.assertNotIn("src", built)


class BroadcastTargetEmptyTokenTest(unittest.TestCase):
    def test_separator_only_targets_are_broadcast(self):
        """纯分隔符/空白切不出任何 token，会被 Ansible 当广播主机模式。"""
        for target in (
            ",",
            ":",
            ",,",
            " , ",
            "&&",
            "!",
            "::,,",
            ",:&!,",
            # 非空 token 全是 `!`/`&` 前缀段：Ansible 视为全集基础上的排除/交集，
            # 与 all:!jara1 同为广播口径，必须 --yes。
            "!jara1",
            "!jara1:!jara2",
            "&jara1",
        ):
            self.assertTrue(is_broadcast_target(target), target)
        # 带实际选中主机名的列表仍按普通目标处理（不被误判广播）。
        for target in ("jar_a", "jar_a,,all", "jar_a,jar_b", "jar_a, ,jar_b", "jara1,!jara2"):
            if target == "jar_a,,all":
                self.assertTrue(is_broadcast_target(target), target)
            else:
                self.assertFalse(is_broadcast_target(target), target)
        # 空串 / 纯空白属于「未传 target」，由缺失 target 校验单独处理。
        for target in ("", "   ", None):
            self.assertFalse(is_broadcast_target(target), repr(target))


class ConfiguredMaxTargetsTest(unittest.TestCase):
    """目标数量上限读取：环境变量优先，配置层异常/非法值必须回退默认值。"""

    def test_env_var_wins(self):
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "7"}, clear=True):
            self.assertEqual(_configured_max_targets(), 7)

    def test_negative_env_var_clamped_to_zero(self):
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "-3"}, clear=True):
            self.assertEqual(_configured_max_targets(), 0)

    def test_non_numeric_env_var_falls_back_to_default(self):
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "not-a-number"}, clear=True):
            self.assertEqual(_configured_max_targets(), DEFAULT_MAX_TARGETS)

    def test_config_value_used_when_env_absent(self):
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("common.framework_config.get", return_value=42),
        ):
            self.assertEqual(_configured_max_targets(), 42)

    def test_config_layer_failure_falls_back_to_default(self):
        """配置层异常不能把 guard 变成 traceback（应回退默认上限）。"""
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("common.framework_config.get", side_effect=XhmError("配置损坏")),
        ):
            self.assertEqual(_configured_max_targets(), DEFAULT_MAX_TARGETS)


class TargetHostCountEmptyTokenTest(unittest.TestCase):
    _INVENTORY = {
        "hosts": ["h1"],
        "hosts_by_group": {"g1": [{"name": "h1"}]},
        "hosts_addr_map": {},
    }

    def test_empty_tokens_do_not_become_unknown_targets(self):
        with mock.patch("common.inventory_utils.get_raw_inventory", return_value=self._INVENTORY):
            self.assertEqual(_target_host_count(" , , h1"), (1, ""))
            self.assertEqual(_target_host_count("h1,"), (1, ""))


class TargetGuardRejectionTest(unittest.TestCase):
    """guard 拒绝路径：缺少 target / clean 参数非法时写入中文原因并返回 2。"""

    @staticmethod
    def _call_guard(extra, argv):
        stderr = io.StringIO()
        with mock.patch("sys.stdin.isatty", return_value=False), redirect_stderr(stderr):
            rc = apply_clean_guard(extra, argv)
        return rc, stderr.getvalue()

    def test_missing_target_rejected(self):
        extra = {"clean_path": "/tmp/*.tmp"}
        rc, stderr = self._call_guard(extra, ["clean"])
        self.assertEqual(rc, 2)
        self.assertIn("必须显式指定 target", stderr)
        self.assertIn("禁止隐式作用于全部主机", stderr)
        self.assertEqual(extra[REJECT_REASON_KEY], "必须显式指定 target（禁止隐式作用于全部主机）")

    def test_shell_metachar_in_clean_path_rejected(self):
        extra = {"target": "jar_a", "clean_path": "/tmp/x;rm -rf /"}
        rc, stderr = self._call_guard(extra, ["clean", "jar_a", "x;rm", "--yes"])
        self.assertEqual(rc, 2)
        self.assertIn("安全拦截", stderr)
        self.assertIn("shell 元字符", stderr)
        self.assertEqual(extra[REJECT_REASON_KEY], "安全拦截: 参数含 shell 元字符")

    def test_check_target_guard_directly_rejects_empty_target(self):
        extra = {"target": ""}
        with mock.patch("sys.stderr", io.StringIO()) as stderr:
            rc = _check_target_guard(extra, ["clean"], destructive=True)
        self.assertEqual(rc, 2)
        self.assertIn("必须显式指定 target", stderr.getvalue())
        self.assertEqual(extra[REJECT_REASON_KEY], "必须显式指定 target（禁止隐式作用于全部主机）")


if __name__ == "__main__":
    unittest.main()
