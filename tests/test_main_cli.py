#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""xhm/__main__.py 单测：内置命令、目录自检、路由分发与参数解析。

入口层所有业务副作用（SSH/配置读写/日志检索）都在用例中 patch 掉，
只验证分支、输出与退出码，不执行任何远程操作。
"""

import contextlib
import io
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from xhm import __main__ as m
from xhm.version import __version__ as real_version


def _run(func, argv):
    """调用 func(argv)，返回 (退出码, stdout, stderr)。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = func(argv)
    return code, out.getvalue(), err.getvalue()


def _spec(name, aliases=(), module=None):
    return SimpleNamespace(name=name, aliases=tuple(aliases), module=module)


class VersionTest(unittest.TestCase):
    def test_reads_package_version(self):
        self.assertEqual(m._version(), real_version)

    def test_import_failure_returns_unknown(self):
        with mock.patch.dict(sys.modules, {"xhm.version": None}):
            self.assertEqual(m._version(), "unknown")

    def test_cmd_version_prints(self):
        code, out, _ = _run(m._cmd_version, [])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), real_version)


class HelpTest(unittest.TestCase):
    def test_commands_flag(self):
        code, out, _ = _run(m._cmd_help, ["--commands"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), " ".join(m.all_command_names()))

    def test_names_flag_is_alias(self):
        code, out, _ = _run(m._cmd_help, ["--names"])
        self.assertEqual(code, 0)
        self.assertIn("help", out)

    def test_check_flag_delegates(self):
        with mock.patch.object(m, "_check_catalog", return_value=9) as check:
            code, _, _ = _run(m._cmd_help, ["--check"])
        self.assertEqual(code, 9)
        check.assert_called_once_with()

    def test_single_command_detail(self):
        code, out, _ = _run(m._cmd_help, ["check-nacos"])
        self.assertEqual(code, 0)
        self.assertIn("check-nacos —", out)
        self.assertIn("别名: nacos", out)
        self.assertIn("模块: modules.monitor.check_nacos.check_nacos", out)
        self.assertIn("xhm check-nacos --help", out)

    def test_single_command_without_alias(self):
        code, out, _ = _run(m._cmd_help, ["monitor"])
        self.assertEqual(code, 0)
        self.assertNotIn("别名:", out)

    def test_unknown_single_command(self):
        code, _, err = _run(m._cmd_help, ["no-such-cmd"])
        self.assertEqual(code, 2)
        self.assertIn("未知命令: no-such-cmd", err)

    def test_default_listing(self):
        code, out, _ = _run(m._cmd_help, [])
        self.assertEqual(code, 0)
        self.assertIn("xhm 自动化运维框架 {}".format(real_version), out)
        self.assertIn("用法: xhm <command> [args...]", out)
        self.assertIn("提示: `xhm <command> --help`", out)
        self.assertIn("check-nacos", out)
        # 分组标题与命令行都应出现
        self.assertIn("监控", out)
        self.assertIn("help", out)

    def test_flag_only_argv_falls_through_to_listing(self):
        code, out, _ = _run(m._cmd_help, ["--something-else"])
        self.assertEqual(code, 0)
        self.assertIn("用法: xhm", out)

    def test_empty_group_is_skipped(self):
        with mock.patch.object(m, "_GROUP_ORDER", ("监控", "不存在的分组")):
            code, out, _ = _run(m._cmd_help, [])
        self.assertEqual(code, 0)
        self.assertNotIn("不存在的分组", out)

    def test_align_stdio_encoding_body(self):
        with mock.patch("common.text.align_stdio_encoding") as align:
            m._align_stdio_encoding()
        align.assert_called_once_with()


class MainGuardTest(unittest.TestCase):
    def test_module_entry_guard_exits_with_main_result(self):
        """`python -m xhm` 的 __main__ 守卫：sys.exit(main())。"""
        import runpy

        script = os.path.join(REPO_ROOT, "xhm", "__main__.py")
        with (
            mock.patch("common.text.align_stdio_encoding"),
            mock.patch.object(sys, "argv", ["xhm", "version"]),
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                with self.assertRaises(SystemExit) as raised:
                    runpy.run_path(script, run_name="__main__")
        self.assertEqual(raised.exception.code, 0)
        self.assertIn(real_version, out.getvalue())


class CheckCatalogTest(unittest.TestCase):
    def _call(self):
        return _run(m._check_catalog, [])

    def test_success(self):
        spec = _spec("cmd", ("alias",), "mod.a")
        # 只替换 xhm.__main__ 里的 importlib 全局，不能 patch 真实的
        # importlib.import_module：Python 3.12 的 mock.patch 解析目标时会走
        # importlib，全局替换会导致后续 patch("common.cli...") 打错对象。
        fake_importlib = mock.Mock()
        with (
            mock.patch.object(m, "iter_commands", return_value=[spec]),
            mock.patch.object(m, "importlib", fake_importlib),
            mock.patch.object(m, "get_command", return_value=object()),
            mock.patch("common.cli.resolve_command", return_value="cmd"),
            mock.patch("common.cli.list_commands", return_value={"cmd": "help"}),
        ):
            code, out, err = self._call()
        self.assertEqual(code, 0, err)
        self.assertIn("[OK] 命令目录与模块自注册一致（1 个命令）", out)

    def test_builtin_specs_are_skipped(self):
        with (
            mock.patch.object(m, "iter_commands", return_value=[_spec("help")]),
            mock.patch("common.cli.list_commands", return_value={"help": ""}),
        ):
            code, out, _ = self._call()
        self.assertEqual(code, 0)
        self.assertIn("1 个命令", out)

    def test_import_failure(self):
        spec = _spec("cmd", module="missing.module")
        fake_importlib = mock.Mock()
        fake_importlib.import_module.side_effect = ImportError("no module")
        with (
            mock.patch.object(m, "iter_commands", return_value=[spec]),
            mock.patch.object(m, "importlib", fake_importlib),
            mock.patch("common.cli.list_commands", return_value={"cmd": ""}),
            mock.patch("common.cli.resolve_command", return_value="cmd"),
        ):
            code, _, err = self._call()
        self.assertEqual(code, 1)
        self.assertIn("模块导入失败: missing.module", err)

    def test_unregistered_command(self):
        spec = _spec("cmd", module="mod.a")
        fake_importlib = mock.Mock()
        with (
            mock.patch.object(m, "iter_commands", return_value=[spec]),
            mock.patch.object(m, "importlib", fake_importlib),
            mock.patch.object(m, "get_command", return_value=None),
            mock.patch("common.cli.resolve_command", return_value="cmd"),
            mock.patch("common.cli.list_commands", return_value={"cmd": ""}),
        ):
            code, _, err = self._call()
        self.assertEqual(code, 1)
        self.assertIn("命令未自注册: cmd", err)

    def test_alias_routing_mismatch(self):
        spec = _spec("cmd", ("al",), "mod.a")
        fake_importlib = mock.Mock()
        with (
            mock.patch.object(m, "iter_commands", return_value=[spec]),
            mock.patch.object(m, "importlib", fake_importlib),
            mock.patch.object(m, "get_command", return_value=object()),
            mock.patch("common.cli.resolve_command", return_value="other"),
            mock.patch("common.cli.list_commands", return_value={"cmd": ""}),
        ):
            code, _, err = self._call()
        self.assertEqual(code, 1)
        self.assertIn("别名路由不一致: al -> other（应为 cmd）", err)

    def test_registered_command_missing_from_catalog(self):
        with (
            mock.patch.object(m, "iter_commands", return_value=[]),
            mock.patch("common.cli.list_commands", return_value={"ghost": ""}),
        ):
            code, _, err = self._call()
        self.assertEqual(code, 1)
        self.assertIn("命令未登记到 command_catalog: ghost", err)


class ServicesTest(unittest.TestCase):
    SERVICES = {
        "jar": {"prefix": "jar", "strategy": "service_port_map", "description": "JAR"},
        "nginx": {"prefix": "nginx", "description": "Nginx"},
    }

    def test_empty_services(self):
        with mock.patch("common.framework_config.get_services", return_value={}):
            code, out, _ = _run(m._cmd_services, [])
        self.assertEqual(code, 1)
        self.assertIn("framework.yaml 未配置 monitor.services", out)

    def test_json_output(self):
        with mock.patch("common.framework_config.get_services", return_value=self.SERVICES):
            code, out, _ = _run(m._cmd_services, ["--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), self.SERVICES)

    def test_table_output(self):
        with mock.patch("common.framework_config.get_services", return_value=self.SERVICES):
            code, out, _ = _run(m._cmd_services, [])
        self.assertEqual(code, 0)
        self.assertIn("前缀", out)
        self.assertIn("jar", out)
        self.assertIn("service_port_map", out)
        self.assertIn("Nginx", out)
        self.assertIn("nginx", out)


class ConfigCommandTest(unittest.TestCase):
    CONFIG = {"defaults": {"ssh_user": "u", "ssh_timeout": 5}}

    def _patch_load(self):
        return mock.patch("common.framework_config.load_config", return_value=dict(self.CONFIG))

    def test_validate_only_success(self):
        with (
            self._patch_load(),
            mock.patch("common.framework_config.redact_config", side_effect=lambda c: c),
            mock.patch("common.config_validator.validate_config_dict", return_value=(True, [])),
            mock.patch("common.config_validator.format_validation_errors") as fmt,
        ):
            code, out, _ = _run(m._cmd_config, ["--validate"])
        self.assertEqual(code, 0)
        self.assertIn("[OK] 配置校验通过", out)
        self.assertNotIn("ssh_user", out)
        fmt.assert_not_called()

    def test_validate_only_failure(self):
        from common.config_validator import ValidationError

        errors = [ValidationError(path="defaults.ssh_timeout", message="字段类型错误")]
        with (
            self._patch_load(),
            mock.patch(
                "common.config_validator.validate_config_dict", return_value=(False, errors)
            ),
            mock.patch("common.config_validator.format_validation_errors", return_value="DETAIL"),
        ):
            code, out, _ = _run(m._cmd_config, ["--validate"])
        self.assertEqual(code, 1)
        self.assertIn("配置校验发现 1 处问题", out)
        self.assertIn("DETAIL", out)

    def test_json_output_is_clean_json(self):
        """--json 输出必须是合法 JSON：生效路径明细/校验结论都不进 stdout。"""
        with (
            self._patch_load(),
            mock.patch("common.framework_config.redact_config", side_effect=lambda c: c),
            mock.patch("common.config_validator.validate_config_dict", return_value=(True, [])),
            mock.patch("xhm.diagnostics.print_resolved_paths") as paths,
        ):
            code, out, err = _run(m._cmd_config, ["--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["defaults"]["ssh_user"], "u")
        self.assertIn("[OK] 配置校验通过", err)
        paths.assert_not_called()

    def test_json_output_validation_failure_keeps_stdout_json(self):
        from common.config_validator import ValidationError

        errors = [ValidationError(path="defaults.ssh_timeout", message="字段类型错误")]
        with (
            self._patch_load(),
            mock.patch("common.framework_config.redact_config", side_effect=lambda c: c),
            mock.patch(
                "common.config_validator.validate_config_dict", return_value=(False, errors)
            ),
            mock.patch("common.config_validator.format_validation_errors", return_value="DETAIL"),
        ):
            code, out, err = _run(m._cmd_config, ["--json"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["defaults"]["ssh_user"], "u")
        self.assertIn("配置校验发现 1 处问题", err)
        self.assertIn("DETAIL", err)

    def test_yaml_output(self):
        with (
            self._patch_load(),
            mock.patch("common.framework_config.redact_config", side_effect=lambda c: c),
            mock.patch("common.config_validator.validate_config_dict", return_value=(True, [])),
            mock.patch("xhm.diagnostics.print_resolved_paths") as paths,
        ):
            code, out, _ = _run(m._cmd_config, [])
        self.assertEqual(code, 0)
        self.assertIn("ssh_user: u", out)
        paths.assert_called_once_with()

    def test_yaml_import_error_falls_back_to_json(self):
        with (
            self._patch_load(),
            mock.patch("common.framework_config.redact_config", side_effect=lambda c: c),
            mock.patch("common.config_validator.validate_config_dict", return_value=(True, [])),
            mock.patch("xhm.diagnostics.print_resolved_paths"),
            mock.patch.dict(sys.modules, {"yaml": None}),
        ):
            code, out, _ = _run(m._cmd_config, [])
        self.assertEqual(code, 0)
        self.assertIn('"ssh_user": "u"', out)


class EnvCommandTest(unittest.TestCase):
    def test_delegates_argv(self):
        with mock.patch("xhm.env_check.run", return_value=7) as run:
            code, _, _ = _run(m._cmd_env, ["--verbose"])
        self.assertEqual(code, 7)
        run.assert_called_once_with(["--verbose"])


class CodeQualityCommandTest(unittest.TestCase):
    def test_text_report_no_issues(self):
        with (
            mock.patch(
                "common.code_quality.check_code_quality", return_value={"complexity": []}
            ) as check,
            mock.patch("common.code_quality.format_quality_report", return_value="REPORT"),
        ):
            code, out, _ = _run(m._cmd_code_quality, [])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "REPORT")
        check.assert_called_once_with(None)

    def test_path_argument_is_forwarded(self):
        with (
            mock.patch(
                "common.code_quality.check_code_quality", return_value={"complexity": []}
            ) as check,
            mock.patch("common.code_quality.format_quality_report", return_value="R"),
        ):
            _run(m._cmd_code_quality, ["--json", "some/dir"])
        check.assert_called_once_with("some/dir")

    def test_issues_return_one(self):
        from common.code_quality import QualityIssue

        issue = QualityIssue(file="a.py", line=1, rule="complexity", message="m")
        with (
            mock.patch(
                "common.code_quality.check_code_quality", return_value={"complexity": [issue]}
            ),
            mock.patch("common.code_quality.format_quality_report", return_value="R"),
        ):
            code, _, _ = _run(m._cmd_code_quality, [])
        self.assertEqual(code, 1)

    def test_json_output(self):
        from common.code_quality import QualityIssue

        issue = QualityIssue(file="a.py", line=3, rule="complexity", message="m")
        with (
            mock.patch(
                "common.code_quality.check_code_quality", return_value={"complexity": [issue]}
            ),
            mock.patch("common.code_quality.format_quality_report", return_value="R"),
        ):
            code, out, _ = _run(m._cmd_code_quality, ["--json"])
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertEqual(payload["complexity"][0]["file"], "a.py")
        self.assertEqual(payload["complexity"][0]["line"], 3)


class SearchCommandTest(unittest.TestCase):
    def test_usage_when_keyword_missing(self):
        code, _, err = _run(m._cmd_search, ["--host", "h1"])
        self.assertEqual(code, 2)
        self.assertIn("用法: xhm search", err)

    def test_usage_when_hosts_missing(self):
        code, _, err = _run(m._cmd_search, ["keyword"])
        self.assertEqual(code, 2)
        self.assertIn("用法: xhm search", err)

    def test_host_flag_does_not_swallow_next_flag(self):
        """`--host --json` 不能把 --json 当成主机名。"""
        code, _, err = _run(m._cmd_search, ["kw", "--host", "--json"])
        self.assertEqual(code, 2)
        self.assertIn("用法: xhm search", err)

    def test_bad_recent_value(self):
        code, _, err = _run(m._cmd_search, ["kw", "--host", "h1", "--recent", "abc"])
        self.assertEqual(code, 2)
        self.assertIn("--recent 需要整数参数: abc", err)

    def test_bad_lines_value(self):
        code, _, err = _run(m._cmd_search, ["kw", "--host", "h1", "--lines", "x"])
        self.assertEqual(code, 2)
        self.assertIn("--lines 需要整数参数: x", err)

    def test_options_are_parsed_and_forwarded(self):
        with mock.patch(
            "common.log_search.search_logs_parallel", return_value={"h1": (True, "ok")}
        ) as search:
            code, _, _ = _run(
                m._cmd_search,
                [
                    "keyword",
                    "--host",
                    " h1, h2 ,,",
                    "--path",
                    "/logs",
                    "--pattern",
                    "app.log",
                    "--recent",
                    "5",
                    "--lines",
                    "10",
                    "--unknown",
                ],
            )
        self.assertEqual(code, 0)
        search.assert_called_once_with(
            ["h1", "h2"],
            "keyword",
            "/logs",
            "app.log",
            recent_minutes=5,
            max_lines=10,
        )

    def test_defaults_forwarded(self):
        with mock.patch(
            "common.log_search.search_logs_parallel", return_value={"h1": (True, "ok")}
        ) as search:
            _run(m._cmd_search, ["kw", "--host", "h1"])
        search.assert_called_once_with(["h1"], "kw", "/", "*.log", recent_minutes=0, max_lines=500)

    def test_text_output_and_failure_exit(self):
        results = {"h1": (True, "line1\n"), "h2": (False, "boom"), "h3": (True, "")}
        with mock.patch("common.log_search.search_logs_parallel", return_value=results):
            code, out, _ = _run(m._cmd_search, ["kw", "--host", "h1"])
        self.assertEqual(code, 1)
        self.assertIn("===== h1 (OK) =====", out)
        self.assertIn("line1", out)
        self.assertIn("===== h2 (失败) =====", out)
        self.assertIn("boom", out)
        self.assertIn("(无输出)", out)

    def test_all_success_exit_zero(self):
        with mock.patch(
            "common.log_search.search_logs_parallel", return_value={"h1": (True, "ok")}
        ):
            code, _, _ = _run(m._cmd_search, ["kw", "--host", "h1"])
        self.assertEqual(code, 0)

    def test_json_output(self):
        results = {"h1": (True, "out")}
        with mock.patch("common.log_search.search_logs_parallel", return_value=results):
            code, out, _ = _run(m._cmd_search, ["kw", "--host", "h1", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"h1": {"ok": True, "output": "out"}})

    def test_path_and_pattern_missing_value_are_ignored(self):
        """`--path` / `--pattern` 末尾缺值时按未知旗标跳过，沿用默认值。"""
        for flag in ("--path", "--pattern"):
            with self.subTest(flag=flag):
                with mock.patch(
                    "common.log_search.search_logs_parallel", return_value={"h1": (True, "ok")}
                ) as search:
                    code, _, _ = _run(m._cmd_search, ["kw", "--host", "h1", flag])
                self.assertEqual(code, 0)
                search.assert_called_once_with(
                    ["h1"], "kw", "/", "*.log", recent_minutes=0, max_lines=500
                )

    def test_int_option_missing_value_is_ignored(self):
        """`--recent` / `--lines` 末尾缺值时跳过，沿用默认值而非报错。"""
        for flag in ("--recent", "--lines"):
            with self.subTest(flag=flag):
                with mock.patch(
                    "common.log_search.search_logs_parallel", return_value={"h1": (True, "ok")}
                ) as search:
                    code, _, _ = _run(m._cmd_search, ["kw", "--host", "h1", flag])
                self.assertEqual(code, 0)
                search.assert_called_once_with(
                    ["h1"], "kw", "/", "*.log", recent_minutes=0, max_lines=500
                )


class DelegationTest(unittest.TestCase):
    def test_impact(self):
        with mock.patch("xhm.impact.run", return_value=3) as run:
            code, _, _ = _run(m._cmd_impact, ["symbol"])
        self.assertEqual(code, 3)
        run.assert_called_once_with(["symbol"])

    def test_remote(self):
        with mock.patch("xhm.remote_cmd.run", return_value=4) as run:
            code, _, _ = _run(m._cmd_remote, ("host", "cmd"))
        self.assertEqual(code, 4)
        run.assert_called_once_with(("host", "cmd"))


class RunModuleTest(unittest.TestCase):
    def test_handler_result_int(self):
        with (
            mock.patch.object(m, "importlib") as importer,
            mock.patch.object(m, "get_command", return_value=lambda args: 5),
        ):
            code = m._run_module("cmd", "mod", ["a"])
        self.assertEqual(code, 5)
        importer.import_module.assert_called_once_with("mod")

    def test_handler_non_int_normalized_to_zero(self):
        with (
            mock.patch.object(m, "importlib"),
            mock.patch.object(m, "get_command", return_value=lambda args: None),
        ):
            self.assertEqual(m._run_module("cmd", "mod", []), 0)

    def test_import_error(self):
        with mock.patch.object(m, "importlib") as importer:
            importer.import_module.side_effect = ImportError("nope")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = m._run_module("cmd", "bad.mod", [])
        self.assertEqual(code, 1)
        self.assertIn("无法加载模块 bad.mod: nope", err.getvalue())

    def test_unregistered_handler(self):
        with (
            mock.patch.object(m, "importlib"),
            mock.patch.object(m, "get_command", return_value=None),
        ):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = m._run_module("cmd", "mod", [])
        self.assertEqual(code, 1)
        self.assertIn("未注册命令 'cmd'", err.getvalue())


class MainTest(unittest.TestCase):
    def setUp(self):
        self._align = mock.patch.object(m, "_align_stdio_encoding")
        self._align.start()
        self.addCleanup(self._align.stop)

    def test_no_args_runs_help(self):
        with mock.patch.object(sys, "argv", ["xhm"]):
            code, out, _ = _run(m.main, None)
        self.assertEqual(code, 0)
        self.assertIn("xhm 自动化运维框架", out)

    def test_unknown_command(self):
        code, _, err = _run(m.main, ["bogus"])
        self.assertEqual(code, 2)
        self.assertIn("未知命令: bogus", err)
        self.assertIn("可用命令见 `xhm help`", err)

    def test_alias_routes_to_builtin(self):
        fake = mock.Mock(return_value=6)
        with mock.patch.dict(m._BUILTINS, {"env": fake}):
            code, _, _ = _run(m.main, ["doctor", "--x"])
        self.assertEqual(code, 6)
        fake.assert_called_once_with(["--x"])

    def test_business_command_dispatches_to_module(self):
        with mock.patch.object(m, "_run_module", return_value=4) as run_module:
            code, _, _ = _run(m.main, ["monitor", "arg1"])
        self.assertEqual(code, 4)
        run_module.assert_called_once_with(
            "monitor", "modules.monitor.process_monitor.monitor", ["arg1"]
        )

    def test_command_without_module_implementation(self):
        fake_spec = ("fake", (), "工具", "说明", None)
        with (
            mock.patch.object(m, "_BY_NAME", {"fake": fake_spec}),
            mock.patch.object(m, "_ALIASES", {}),
        ):
            code, _, err = _run(m.main, ["fake"])
        self.assertEqual(code, 1)
        self.assertIn("命令 fake 缺少实现", err)

    def test_argv_sequence_accepted(self):
        fake = mock.Mock(return_value=0)
        with mock.patch.dict(m._BUILTINS, {"version": fake}):
            code = m.main(("version",))
        self.assertEqual(code, 0)
        fake.assert_called_once_with([])

    def test_align_stdio_called(self):
        with (
            mock.patch.object(m, "_align_stdio_encoding") as align,
            mock.patch.dict(m._BUILTINS, {"version": mock.Mock(return_value=0)}),
        ):
            m.main(["version"])
        align.assert_called_once_with()


if __name__ == "__main__":
    unittest.main(verbosity=2)
