#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""命令目录 / 扩展点注册表的回归测试。

覆盖 ``common/command_catalog.py``（命令表单一来源）与本次新增的几处注册表
（``common/runtime_refresh.py``、进程匹配策略、告警行格式、报表模式）：

- 登记表本身不允许命令名与别名互相冲突（否则 ``xhm xx`` 路由到哪条全靠运气）；
- 目录里登记的业务模块必须真的存在且真的自注册同名命令，否则 ``xhm help``
  会显示一条点不动的命令；
- 注册函数的重名/非法参数必须在导入期报错，未知名字必须告警或抛错而不是静默。
"""

import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from common import command_catalog
from common.runtime_refresh import (
    available_refresh_hooks,
    refresh_runtime_snapshots,
    register_refresh_hook,
    unregister_refresh_hook,
)


class CommandCatalogTest(unittest.TestCase):
    """命令目录：唯一来源 + 一致性。"""

    def test_names_unique_and_aliases_do_not_collide(self):
        specs = command_catalog.iter_commands()
        names = [s.name for s in specs]
        self.assertEqual(len(names), len(set(names)), "命令名重复: {}".format(names))

        seen = {}
        for spec in specs:
            for alias in spec.aliases:
                self.assertNotIn(alias, names, "别名 {} 与命令名冲突".format(alias))
                self.assertNotIn(
                    alias,
                    seen,
                    "别名 {} 被 {} 和 {} 同时占用".format(alias, seen.get(alias), spec.name),
                )
                seen[alias] = spec.name

    def test_every_group_is_declared(self):
        for spec in command_catalog.iter_commands():
            self.assertIn(
                spec.group,
                command_catalog.group_order(),
                "{} 用了未登记的分组 {}".format(spec.name, spec.group),
            )

    def test_get_command_spec_resolves_alias_and_unknown(self):
        self.assertIsNotNone(command_catalog.get_command_spec("help"))
        alias_map = command_catalog.alias_map()
        if alias_map:
            alias, target = next(iter(alias_map.items()))
            self.assertEqual(command_catalog.get_command_spec(alias).name, target)
        self.assertIsNone(command_catalog.get_command_spec("no-such-command-xyz"))

    def test_business_modules_exist(self):
        for spec in command_catalog.iter_commands():
            if spec.module is None:
                continue
            try:
                __import__(spec.module)
            except Exception as exc:
                self.fail("命令 {} 指向的模块 {} 导入失败: {}".format(spec.name, spec.module, exc))

    def test_modules_self_register_same_command(self):
        """模块 import 期自注册的命令必须与目录中的命令名一致。"""
        from common import cli

        for spec in command_catalog.iter_commands():
            if spec.module is None:
                continue
            handler = cli.get_command(spec.name)
            self.assertIsNotNone(handler, "命令 {} 没有模块自注册".format(spec.name))

    def test_duplicate_registration_rejected(self):
        spec = command_catalog.CommandSpec(
            name="zz-dup", group=command_catalog.group_order()[0], help_text="dup"
        )
        command_catalog.register_command_spec(spec)
        with self.assertRaises(ValueError):
            command_catalog.register_command_spec(spec)
        command_catalog.register_command_spec(spec, replace=True)

    def test_unknown_group_rejected(self):
        with self.assertRaises(ValueError):
            command_catalog.register_command_spec(
                command_catalog.CommandSpec(name="zz-bad-group", group="不存在的组", help_text="x")
            )


class CliRegistrySourceOfTruthTest(unittest.TestCase):
    """``common.cli`` 只保存 handler，别名/帮助统一来自命令目录。"""

    def test_alias_resolution_comes_from_catalog(self):
        import modules.monitor.check_nacos.check_nacos  # noqa: F401  (触发自注册)
        from common import cli

        self.assertEqual(cli.resolve_command("nacos"), "check-nacos")
        self.assertIsNotNone(cli.get_command("nacos"))
        self.assertIs(cli.get_command("nacos"), cli.get_command("check-nacos"))

    def test_unknown_command_is_not_resolved(self):
        from common import cli

        self.assertEqual(cli.resolve_command("zz-no-such-command"), "zz-no-such-command")
        self.assertIsNone(cli.get_command("zz-no-such-command"))

    def test_list_commands_help_text_comes_from_catalog(self):
        import modules.monitor.check_nacos.check_nacos  # noqa: F401
        from common import cli

        registered = cli.list_commands()
        for spec in command_catalog.iter_commands():
            if spec.module and cli.get_command(spec.name) is not None:
                self.assertEqual(
                    registered.get(spec.name),
                    spec.help_text,
                    "命令 {} 的帮助文本未取自 command_catalog".format(spec.name),
                )

    def test_register_command_does_not_keep_alias_or_help(self):
        from common import cli

        @cli.register_command("zz-direct-handler", aliases=["zz-direct-alias"], help_text="忽略")
        def _handler(argv):
            """测试用 handler。"""
            return 0

        try:
            self.assertIs(cli.get_command("zz-direct-handler"), _handler)
            # 未在目录登记的别名不再由 register_command 生效
            self.assertIsNone(cli.get_command("zz-direct-alias"))
            self.assertEqual(cli.resolve_command("zz-direct-alias"), "zz-direct-alias")
            self.assertEqual(cli.list_commands().get("zz-direct-handler"), "")
        finally:
            cli._COMMANDS.pop("zz-direct-handler", None)

    def test_alias_conflicts_rejected_by_catalog(self):
        group = command_catalog.group_order()[0]
        # 别名已被别的命令占用
        with self.assertRaises(ValueError):
            command_catalog.register_command_spec(
                command_catalog.CommandSpec(
                    name="zz-alias-conflict", group=group, help_text="", aliases=("nacos",)
                )
            )
        # 别名与已有命令名冲突
        with self.assertRaises(ValueError):
            command_catalog.register_command_spec(
                command_catalog.CommandSpec(
                    name="zz-name-conflict", group=group, help_text="", aliases=("monitor",)
                )
            )

    def test_module_entry_rejects_alias_owned_by_other_command(self):
        from common.entrypoint import register_module_entry

        with self.assertRaises(ValueError):
            register_module_entry("monitor", aliases=["nacos"])


class RuntimeRefreshHooksTest(unittest.TestCase):
    """配置热更新钩子：登记、覆盖、注销、异常隔离。"""

    def test_register_and_available(self):
        register_refresh_hook("zz-test-hook", lambda: None, replace=True)
        self.assertIn("zz-test-hook", available_refresh_hooks())

    def test_duplicate_rejected_without_replace(self):
        register_refresh_hook("zz-test-dup", lambda: None, replace=True)
        with self.assertRaises(ValueError):
            register_refresh_hook("zz-test-dup", lambda: None)

    def test_bad_arguments_rejected(self):
        with self.assertRaises(TypeError):
            register_refresh_hook("zz-test-bad", "not callable")
        with self.assertRaises(ValueError):
            register_refresh_hook("   ", lambda: None)

    def test_failure_is_isolated(self):
        register_refresh_hook("zz-test-bad-hook", _boom, replace=True)
        failures = refresh_runtime_snapshots()
        self.assertTrue(any(f.startswith("zz-test-bad-hook") for f in failures))
        self.assertTrue(available_refresh_hooks(), "坏钩子不应清空登记表")

    def test_raise_errors_mode(self):
        register_refresh_hook("zz-test-bad-hook2", _boom, replace=True)
        with self.assertRaises(RuntimeError):
            refresh_runtime_snapshots(raise_errors=True)

    def test_unregister(self):
        register_refresh_hook("zz-test-unreg", lambda: None, replace=True)
        self.assertTrue(unregister_refresh_hook("zz-test-unreg"))
        self.assertNotIn("zz-test-unreg", available_refresh_hooks())


def _boom():
    raise RuntimeError("boom")


class ProcessMatchTest(unittest.TestCase):
    """进程匹配策略注册表。"""

    def test_default_and_unknown_fallback(self):
        from common.inventory_monitoring import (
            DEFAULT_PROCESS_MATCH,
            available_process_matches,
            get_process_match,
        )

        self.assertEqual(get_process_match(""), DEFAULT_PROCESS_MATCH)
        self.assertIn(get_process_match("exact"), available_process_matches())
        self.assertEqual(get_process_match("no-such-match"), DEFAULT_PROCESS_MATCH)

    def test_register_and_duplicate(self):
        from common.inventory_monitoring import register_process_match

        register_process_match("zz-match", ("-a",), replace=True)
        with self.assertRaises(ValueError):
            register_process_match("zz-match", ("-b",))
        with self.assertRaises(ValueError):
            register_process_match("zz-match-empty", ())


class PortProbeChainTest(unittest.TestCase):
    """端口探测命令链：登记、排序、拼装。"""

    def test_builtin_chain(self):
        from common.inventory_monitoring import _port_probe_chain, available_port_probe_commands

        self.assertEqual(available_port_probe_commands()[:2], ["ss", "netstat"])
        chain = _port_probe_chain()
        self.assertIn("ss -lnt", chain)
        self.assertIn("netstat -lnt", chain)
        self.assertIn("||", chain)
        grep_chain = _port_probe_chain("grep ':80 '")
        # 管道必须跟着每条命令一起失败，否则 ss 无匹配时不会回退 netstat
        self.assertIn("(ss -lnt 2>/dev/null | grep ':80 ')", grep_chain)

    def test_register_prepend_and_replace(self):
        from common.inventory_monitoring import (
            _port_probe_chain,
            available_port_probe_commands,
            register_port_probe_command,
        )

        register_port_probe_command("zz-probe", "zz-listen", prepend=True, replace=True)
        self.assertEqual(available_port_probe_commands()[0], "zz-probe")
        self.assertTrue(_port_probe_chain().startswith("(zz-listen"))
        with self.assertRaises(ValueError):
            register_port_probe_command("zz-probe", "zz-listen")
        register_port_probe_command("zz-probe", "zz-listen2", replace=True)
        self.assertIn("zz-listen2", _port_probe_chain())

    def test_bad_arguments_rejected(self):
        from common.inventory_monitoring import register_port_probe_command

        for name, command in (("", "x"), ("ok", "   "), ("has space", "x")):
            with self.assertRaises(ValueError):
                register_port_probe_command(name, command, replace=True)


class AlertLineFormatTest(unittest.TestCase):
    """告警行格式注册表。"""

    def test_builtin_formats(self):
        from modules.alert.sendsms.alert import available_line_formats

        self.assertEqual(available_line_formats(), ["delim", "json", "tok"])

    def test_unknown_format_falls_back_to_auto(self):
        from modules.alert.sendsms.alert import _parse_line

        parsed = _parse_line("a=b", {"fields": ["k"]}, {"format": "no-such"})
        self.assertIn("raw_line", parsed)
        self.assertEqual(parsed.get("k"), "a=b", "未知格式应回退 auto（按 fields 切分）")
        self.assertEqual(
            _parse_line("42", {}, {"format": "no-such"}), {"value": 42, "raw_line": "42"}
        )

    def test_register_and_replace(self):
        from modules.alert.sendsms.alert import register_line_format

        register_line_format("zz-fmt", lambda line, cfg, rule: {"v": line}, replace=True)
        with self.assertRaises(ValueError):
            register_line_format("zz-fmt", lambda line, cfg, rule: {})
        with self.assertRaises(TypeError):
            register_line_format("zz-fmt-bad", "nope", replace=True)


class ReportModeTest(unittest.TestCase):
    """报表模式与采集字段类型注册表。"""

    def test_builtin_modes_and_value_types(self):
        from modules.report.dpzs_data.dpzs import available_report_modes
        from modules.report.dpzs_data.dpzs_collect import available_collect_value_types

        self.assertEqual(available_report_modes(), ["category", "collect", "csv"])
        self.assertEqual(available_collect_value_types(), ["float2", "int", "raw"])

    def test_unknown_mode_raises(self):
        from common.exceptions import XhmError
        from modules.report.dpzs_data.dpzs import run_report_mode

        with self.assertRaises(XhmError):
            run_report_mode("no-such-mode", None, None)

    def test_collect_value_type_falls_back(self):
        from modules.report.dpzs_data.dpzs_collect import _format_field_value, _parse_field_spec

        with self.assertWarns(UserWarning):
            idx, name, vtype = _parse_field_spec("2:col:no-such-type")
        self.assertEqual((idx, name, vtype), (2, "col", "raw"))
        self.assertEqual(_parse_field_spec("6:ok:float2"), (6, "ok", "float2"))
        self.assertIsNone(_parse_field_spec("0:bad"))
        self.assertEqual(_format_field_value("abc", "raw"), "abc")
        self.assertEqual(_format_field_value("12", "int"), "12")
        self.assertEqual(_format_field_value("9.9", "float2"), "9.90")

    def test_register_duplicate_type_rejected(self):
        from modules.report.dpzs_data.dpzs_collect import register_collect_value_type

        register_collect_value_type("zz-type", lambda raw: raw, replace=True)
        with self.assertRaises(ValueError):
            register_collect_value_type("zz-type", lambda raw: raw)


class PushRouteTest(unittest.TestCase):
    """dpzs 报表推送路由登记表（按扩展名选渠道）。"""

    class _Mgr:
        def __init__(self, channels=("local", "scp")):
            self._channels = set(channels)
            self.calls = []

        def get_channel(self, name):
            return object() if name in self._channels else None

        def push_to(self, name, path):
            self.calls.append(("push_to", name, path))

        def push_all(self, path):
            self.calls.append(("push_all", path))

    def test_default_routes(self):
        from modules.report.dpzs_data import dpzs_common

        self.assertEqual(dpzs_common.available_push_routes(), ["*", ".tok", ".txt"])
        mgr = self._Mgr()
        dpzs_common.push_report_files(mgr, ["a.tok", "b.TXT", "c.csv", ""])
        self.assertIn(("push_to", "local", "a.tok"), mgr.calls)
        self.assertIn(("push_to", "scp", "b.TXT"), mgr.calls)
        self.assertIn(("push_all", "c.csv"), mgr.calls)
        self.assertEqual(len(mgr.calls), 3)

    def test_missing_channel_is_skipped(self):
        from modules.report.dpzs_data import dpzs_common

        mgr = self._Mgr(channels=("scp",))
        buf = io.StringIO()
        with redirect_stdout(buf):
            dpzs_common.push_report_files(mgr, ["x.tok"])
        self.assertEqual(mgr.calls, [])
        self.assertIn("未配置 local 渠道", buf.getvalue())

    def test_new_extension_needs_no_code_change(self):
        from modules.report.dpzs_data import dpzs_common

        seen = []
        dpzs_common.register_push_route(".zzjson", lambda m, p: seen.append(p), replace=True)
        mgr = self._Mgr()
        dpzs_common.push_report_files(mgr, ["r.zzjson"])
        self.assertEqual(seen, ["r.zzjson"])
        self.assertEqual(mgr.calls, [])

    def test_register_validation(self):
        from modules.report.dpzs_data import dpzs_common

        with self.assertRaises(ValueError):
            dpzs_common.register_push_route("", lambda m, p: None)
        with self.assertRaises(TypeError):
            dpzs_common.register_push_route(".zzbad", "nope")
        dpzs_common.register_push_route(".zzdup", lambda m, p: None, replace=True)
        with self.assertRaises(ValueError):
            dpzs_common.register_push_route(".zzdup", lambda m, p: None)


class ChCommandParserTest(unittest.TestCase):
    """ch_query 命令解析器登记表。"""

    def test_builtin_commands(self):
        from menus.ch_query import ch_commands as cc

        self.assertEqual(cc.available_commands(), ["nycx", "nyshowerror"])
        self.assertIsNotNone(cc.get_command_parser("NYCX"))
        self.assertIsNone(cc.get_command_parser("nope"))

    def test_recent_minutes_is_data_driven(self):
        from menus.ch_query import ch_commands as cc

        self.assertEqual(cc.VARIANTS_BY_ID["nycx_5min"].recent_minutes, cc.RECENT_MINUTES)
        self.assertIsNone(cc.VARIANTS_BY_ID["nycx_range"].recent_minutes)
        request = cc.parse_command(["nycx", "5min"], now=datetime(2026, 11, 23, 15, 0, 0))
        self.assertIn("最近 {} 分钟".format(cc.RECENT_MINUTES), request.describe())

    def test_custom_command_needs_no_code_change(self):
        from menus.ch_query import ch_commands as cc

        cc.register_command_parser("zzcmd", lambda rest, now: cc._build_recent(now), replace=True)
        self.assertEqual(cc.parse_command(["ZZCMD"]).vid, "nycx_5min")

    def test_register_validation(self):
        from menus.ch_query import ch_commands as cc

        with self.assertRaises(ValueError):
            cc.register_command_parser("", lambda rest, now: None)
        with self.assertRaises(TypeError):
            cc.register_command_parser("zzbad", "nope")
        with self.assertRaises(ValueError):
            cc.register_command_parser("nycx", lambda rest, now: None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
