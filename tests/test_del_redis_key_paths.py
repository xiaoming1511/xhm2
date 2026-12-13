# -*- coding: utf-8 -*-
"""del_redis（Redis 缓存删除）关键路径测试。

redis-cli / SSH / 解密工具全部 mock，不依赖真实 Redis 或主机：
- PING、GET、DEL 各阶段失败与重载重试上限；
- 口令获取（明文/密文/缺失）与主机解析失败；
- 参数解析、确认流程与退出码；
- 调试模式的分层探测结果分类。
"""

import importlib.util
import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common.secret_tool import STAGE_EMPTY, STAGE_RUN_FAILED, DecryptOutcome
from modules.tools import del_redis as dr


class ProbeParseTest(unittest.TestCase):
    def test_parse_probe_extracts_identity_body_and_rc(self):
        identity, body, rc = dr._parse_probe("noise\n__XHM_AT__ host1 user1\nPONG\n__XHM_RC__ 0\n")
        self.assertEqual(identity, "HOST=host1 USER=user1")
        self.assertEqual(body, "noise\nPONG")
        self.assertEqual(rc, 0)

    def test_parse_probe_missing_markers(self):
        self.assertEqual(dr._parse_probe("PONG"), ("", "PONG", None))
        identity, _body, rc = dr._parse_probe("__XHM_AT__\n__XHM_RC__ not-a-number")
        self.assertEqual(identity, "HOST=? USER=?")
        self.assertIsNone(rc)

    def test_reply_text_skips_noise_and_takes_last_line(self):
        body = "Warning: Using a password\nLast login: x\nfirst\nsecond\n"
        self.assertEqual(dr._reply_text(body), "second")
        self.assertEqual(dr._reply_text("Warning: Using a password\n"), "")

    def test_parse_del_count(self):
        self.assertEqual(dr._parse_del_count("(integer) 1"), 1)
        self.assertEqual(dr._parse_del_count("1"), 1)
        self.assertEqual(dr._parse_del_count("(nil)"), None)
        self.assertEqual(dr._parse_del_count(""), None)

    def test_parse_del_count_non_numeric_token_keeps_scanning(self):
        # 反例报文（ERR / 文本）里没有数字：每个 token 都要继续找，
        # 扫完仍解析不到删除条数，返回 None 而不是误报 0。
        self.assertIsNone(dr._parse_del_count("ERR no such key"))
        self.assertIsNone(dr._parse_del_count("ERR"))


class HostResolveTest(unittest.TestCase):
    def test_valid_ip_returned_as_is(self):
        self.assertEqual(dr._resolve_host("10.0.0.1"), "10.0.0.1")

    def test_alias_resolved_from_inventory(self):
        with mock.patch.object(
            dr, "get_raw_inventory", return_value={"hosts_addr_map": {"redisa1": "10.0.0.5"}}
        ):
            self.assertEqual(dr._resolve_host(" redisa1 "), "10.0.0.5")

    def test_unresolved_alias_warns_and_returns_original(self):
        with (
            mock.patch.object(dr, "get_raw_inventory", return_value={"hosts_addr_map": {}}),
            mock.patch.object(dr, "safe_print") as printer,
        ):
            self.assertEqual(dr._resolve_host("redisa9"), "redisa9")
        self.assertIn("未在 Ansible 清单中解析到 IP", printer.call_args.args[0])

    def test_inventory_error_warns_and_returns_original(self):
        with (
            mock.patch.object(dr, "get_raw_inventory", side_effect=OSError("no inv")),
            mock.patch.object(dr, "safe_print") as printer,
        ):
            self.assertEqual(dr._resolve_host("redisa1"), "redisa1")
        self.assertIn("解析失败", printer.call_args.args[0])


class PasswordTest(unittest.TestCase):
    def test_plain_password_node_specific_wins(self):
        env = {"XHM_REDIS_PASSWORD": "global", "XHM_REDIS_PASSWORD_1": "node1"}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(dr, "_log_password_source") as logger,
        ):
            self.assertEqual(dr.get_password("1"), "node1")
            self.assertEqual(dr.get_password("2"), "global")
        self.assertEqual(logger.call_count, 2)

    def test_missing_password_raises(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(dr.XhmError) as ctx:
                dr.get_password("1")
        self.assertIn("--with-auth", str(ctx.exception))

    def test_empty_ip_num_consults_global_variable_only(self):
        # 未绑定节点（ip_num 为空）时只看全局变量，不能误用 _1/_2 后缀值。
        env = {"XHM_REDIS_PASSWORD": "global", "XHM_REDIS_PASSWORD_1": "node1"}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(dr, "_log_password_source") as logger,
        ):
            self.assertEqual(
                dr._env_value("", "XHM_REDIS_PASSWORD"), ("global", "XHM_REDIS_PASSWORD")
            )
            self.assertEqual(dr.get_password(""), "global")
        logger.assert_called_once()
        self.assertEqual(logger.call_args.args[0], "")
        self.assertIn("XHM_REDIS_PASSWORD（明文）", logger.call_args.args[1])

    def test_decrypt_tool_missing_raises(self):
        with (
            mock.patch.dict(os.environ, {"XHM_REDIS_ENC_PASS": "cipher"}, clear=True),
            mock.patch.object(dr, "check_decrypt_tool", return_value="not_found"),
        ):
            with self.assertRaises(dr.XhmError) as ctx:
                dr.get_password("1")
        self.assertIn("解密工具不存在", str(ctx.exception))

    def test_decrypt_tool_not_executable_raises(self):
        with (
            mock.patch.dict(os.environ, {"XHM_REDIS_ENC_PASS": "cipher"}, clear=True),
            mock.patch.object(dr, "check_decrypt_tool", return_value="not_executable"),
        ):
            with self.assertRaises(dr.XhmError) as ctx:
                dr.get_password("1")
        self.assertIn("不可用或不可执行", str(ctx.exception))

    def test_decrypt_run_failure_and_empty_output(self):
        for outcome, needle in (
            (DecryptOutcome(STAGE_RUN_FAILED, "", "", "boom"), "执行失败"),
            (DecryptOutcome(STAGE_EMPTY, "", "", ""), "输出为空"),
        ):
            with (
                mock.patch.dict(os.environ, {"XHM_REDIS_ENC_PASS": "cipher"}, clear=True),
                mock.patch.object(dr, "check_decrypt_tool", return_value=None),
                mock.patch.object(dr, "invoke_decrypt_tool", return_value=outcome),
            ):
                with self.assertRaises(dr.XhmError) as ctx:
                    dr.get_password("1")
            self.assertIn(needle, str(ctx.exception))

    def test_decrypt_success_returns_plain_password(self):
        outcome = DecryptOutcome("ok", "plain-secret", "", "")
        with (
            mock.patch.dict(os.environ, {"XHM_REDIS_ENC_PASS_2": "cipher"}, clear=True),
            mock.patch.object(dr, "check_decrypt_tool", return_value=None),
            mock.patch.object(dr, "invoke_decrypt_tool", return_value=outcome) as invoke,
            mock.patch.object(dr, "_log_password_source"),
        ):
            self.assertEqual(dr.get_password("2"), "plain-secret")
        invoke.assert_called_once()


class RedisConfigTest(unittest.TestCase):
    def test_defaults_when_config_empty(self):
        with (
            mock.patch("modules.tools.config.CLI_PATH", ""),
            mock.patch("modules.tools.config.CLI_EXTRA_ARGS", None),
        ):
            self.assertEqual(dr._get_redis_config(), ("rediscli", []))

    def test_list_and_string_extra_args(self):
        with (
            mock.patch("modules.tools.config.CLI_PATH", "redis-cli"),
            mock.patch("modules.tools.config.CLI_EXTRA_ARGS", ["-c", "", 1]),
        ):
            self.assertEqual(dr._get_redis_config(), ("redis-cli", ["-c", "1"]))
        with (
            mock.patch("modules.tools.config.CLI_PATH", "redis-cli"),
            mock.patch("modules.tools.config.CLI_EXTRA_ARGS", "-c --raw"),
        ):
            self.assertEqual(dr._get_redis_config(), ("redis-cli", ["-c", "--raw"]))


class LazyExportTest(unittest.TestCase):
    """节点发现/配置常量经模块 __getattr__ 惰性导出，且不吞掉 dunder 访问。"""

    def test_redis_constants_are_exported_from_tools_config(self):
        from modules.tools import config

        self.assertEqual(dr.IP_MAP, config.IP_MAP)
        self.assertEqual(dr.IP_LABELS, config.IP_LABELS)
        self.assertEqual(dr._REDIS_KEY_PREFIX, config.KEY_PREFIX)
        self.assertEqual(dr._DEFAULT_IP_NUM, config.DEFAULT_IP_NUM)
        self.assertEqual(dr._DEFAULT_REDIS_PORT, config.DEFAULT_REDIS_PORT)
        self.assertEqual(dr._DEFAULT_REDIS_CLI_PATH, config.DEFAULT_REDIS_CLI_PATH)
        self.assertEqual(dr._RELOAD_WAIT_SEC, config.RELOAD_WAIT_SEC)
        self.assertEqual(dr._RELOAD_MAX_RETRIES, config.RELOAD_MAX_RETRIES)
        self.assertEqual(dr._DECRYPT_TOOL, config.DECRYPT_TOOL)

    def test_unknown_and_dunder_attributes_raise_attribute_error(self):
        with self.assertRaises(AttributeError):
            _ = dr._definitely_not_a_redis_constant
        # unittest/pytest 会遍历 sys.modules 取 dunder 属性；这里必须直接
        # AttributeError，不能触发 modules.tools.config 导入。
        with self.assertRaises(AttributeError):
            _ = dr.__warningregistry__


class RemoteRedisTest(unittest.TestCase):
    def test_command_shape_includes_identity_and_rc(self):
        with (
            mock.patch.object(dr, "_resolve_host", return_value="10.0.0.1"),
            mock.patch.object(dr, "_remote_exec", return_value=(True, "PONG")) as remote,
        ):
            result = dr._remote_redis(
                "redisa1", "rediscli", ["-c"], ["PING"], password="pw", show_identity=True
            )
        self.assertEqual(result, (True, "PONG"))
        kwargs = remote.call_args.kwargs
        self.assertEqual(kwargs["user"], dr.DEFAULT_REMOTE_USER)
        self.assertEqual(kwargs["timeout"], 45)
        stdin = kwargs["stdin_data"]
        self.assertIn("__XHM_AT__", stdin)
        self.assertIn("REDISCLI_AUTH=pw", stdin)
        self.assertIn("PING", stdin)
        self.assertIn("__XHM_RC__ $?", stdin)

    def test_command_without_identity_omits_identity_echo(self):
        # 生产删除链路默认不回显身份：stdin 只保留 feed 与退出码回显，
        # 不能多出 __XHM_AT__ 行污染 redis-cli 的应答解析。
        with (
            mock.patch.object(dr, "_resolve_host", return_value="10.0.0.1"),
            mock.patch.object(dr, "_remote_exec", return_value=(True, "PONG")) as remote,
        ):
            self.assertEqual(dr._remote_redis("redisa1", "rediscli", [], ["PING"]), (True, "PONG"))
        stdin = remote.call_args.kwargs["stdin_data"]
        self.assertNotIn("__XHM_AT__", stdin)
        self.assertIn("PING", stdin)
        self.assertIn('echo "__XHM_RC__ $?"', stdin)


class RemoteExecFallbackTest(unittest.TestCase):
    """旧版 run_remote_command 签名（无 timeout/user/stdin_data）的降级适配。"""

    def setUp(self):
        self._original_warned = dr._STDIN_FALLBACK_WARNED[0]
        dr._STDIN_FALLBACK_WARNED[0] = False
        self.addCleanup(self._restore_warned)

    def _restore_warned(self):
        dr._STDIN_FALLBACK_WARNED[0] = self._original_warned

    def test_signature_without_timeout_omits_timeout_kwarg(self):
        # 签名里没有 timeout 时不能再传 timeout，否则旧版函数直接 TypeError。
        seen = {}

        def legacy(host, command):
            seen.update(host=host, command=command)
            return True, "ok"

        with mock.patch.object(dr, "run_remote_command", legacy):
            self.assertEqual(dr._remote_exec("10.0.0.1", "PING", timeout=7), (True, "ok"))
        self.assertEqual(seen, {"host": "10.0.0.1", "command": "PING"})

    def test_stdin_fallback_warns_only_once_for_repeated_calls(self):
        # 旧版没有 stdin_data：每次都要用 heredoc 传命令体，但降级提示只打一次，
        # 避免 GET/DEL/重试把日志刷满。
        commands = []

        def legacy(host, command):
            commands.append(command)
            return True, "done"

        with (
            mock.patch.object(dr, "run_remote_command", legacy),
            mock.patch.object(dr, "safe_print") as printer,
        ):
            first = dr._remote_exec("h", "sh -s", stdin_data="body1\n")
            second = dr._remote_exec("h", "sh -s", stdin_data="body2\n")

        self.assertEqual((first, second), ((True, "done"), (True, "done")))
        self.assertEqual(len(commands), 2)
        self.assertTrue(all(command.startswith("sh -s <<'__XHM_EOF__'") for command in commands))
        self.assertIn("body1", commands[0])
        self.assertIn("body2", commands[1])
        self.assertEqual(printer.call_count, 1)
        self.assertIn("不支持 stdin_data", printer.call_args.args[0])


class SingleNodeTest(unittest.TestCase):
    def setUp(self):
        self.configs = [
            mock.patch("modules.tools.config.IP_MAP", {"1": "redisa1"}),
            mock.patch("modules.tools.config.IP_LABELS", {"1": "Redis节点1"}),
            mock.patch("modules.tools.config.KEY_PREFIX", "P:"),
            mock.patch("modules.tools.config.RELOAD_WAIT_SEC", 1),
            mock.patch("modules.tools.config.RELOAD_MAX_RETRIES", 3),
            mock.patch.object(dr, "_resolve_host", return_value="10.0.0.1"),
            mock.patch.object(dr.time, "sleep"),
            mock.patch.object(dr, "safe_print"),
        ]
        for patcher in self.configs:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _run(self, replies, output=None):
        with mock.patch.object(dr, "_remote_redis", side_effect=replies) as remote:
            result = dr._process_single_node("1", 0, 1, "key", "rediscli", [], output=output)
        return result, remote

    def test_success_flow_pings_gets_deletes_and_waits_reload(self):
        replies = [
            (True, "PONG\n__XHM_RC__ 0"),
            (True, "old\n__XHM_RC__ 0"),
            (True, "(integer) 1\n__XHM_RC__ 0"),
            (True, "new-value\n__XHM_RC__ 0"),
        ]
        output = []
        ok, remote = self._run(replies, output=output)

        self.assertTrue(ok)
        self.assertEqual(remote.call_count, 4)
        self.assertEqual(remote.call_args_list[1].args[3], ["GET", "P:key"])
        self.assertEqual(remote.call_args_list[2].args[3], ["DEL", "P:key"])
        text = "\n".join(output)
        self.assertIn("缓存已重新加载", text)
        self.assertIn("old", text)

    def test_ping_failure_with_noauth_hint(self):
        output = []
        ok, remote = self._run(
            [(True, "NOAUTH Authentication required\n__XHM_RC__ 0")], output=output
        )
        self.assertFalse(ok)
        self.assertEqual(remote.call_count, 1)
        text = "\n".join(output)
        self.assertIn("PING 失败", text)
        self.assertIn("--with-auth", text)

    def test_ping_exit_code_overrides_output(self):
        ok, _ = self._run([(True, "PONG\n__XHM_RC__ 1")])
        self.assertFalse(ok)

    def test_get_failure_aborts_before_delete(self):
        output = []
        ok, remote = self._run(
            [(True, "PONG\n__XHM_RC__ 0"), (False, "read error\n__XHM_RC__ 1")], output=output
        )
        self.assertFalse(ok)
        self.assertEqual(remote.call_count, 2)
        self.assertIn("预读缓存值失败", "\n".join(output))

    def test_delete_failure_aborts_without_reload_wait(self):
        output = []
        ok, remote = self._run(
            [
                (True, "PONG\n__XHM_RC__ 0"),
                (True, "old\n__XHM_RC__ 0"),
                (False, "del error\n__XHM_RC__ 1"),
            ],
            output=output,
        )
        self.assertFalse(ok)
        self.assertEqual(remote.call_count, 3)
        self.assertIn("删除失败", "\n".join(output))

    def test_delete_zero_still_waits_for_reload(self):
        output = []
        ok, _ = self._run(
            [
                (True, "PONG\n__XHM_RC__ 0"),
                (True, "old\n__XHM_RC__ 0"),
                (True, "(integer) 0\n__XHM_RC__ 0"),
                (True, "reloaded\n__XHM_RC__ 0"),
            ],
            output=output,
        )
        self.assertTrue(ok)
        self.assertIn("DEL 返回 0", "\n".join(output))

    def test_reload_timeout_returns_false(self):
        replies = [
            (True, "PONG\n__XHM_RC__ 0"),
            (True, "old\n__XHM_RC__ 0"),
            (True, "(integer) 1\n__XHM_RC__ 0"),
        ] + [(True, "(nil)\n__XHM_RC__ 0")] * 3
        output = []
        ok, _ = self._run(replies, output=output)
        self.assertFalse(ok)
        self.assertIn("缓存重载超时", "\n".join(output))

    def test_reload_success_on_later_retry_reports_attempt(self):
        replies = [
            (True, "PONG\n__XHM_RC__ 0"),
            (True, "old\n__XHM_RC__ 0"),
            (True, "(integer) 1\n__XHM_RC__ 0"),
            (True, "(nil)\n__XHM_RC__ 0"),
            (True, "fresh\n__XHM_RC__ 0"),
        ]
        output = []
        ok, remote = self._run(replies, output=output)
        self.assertTrue(ok)
        self.assertEqual(remote.call_count, 5)
        text = "\n".join(output)
        self.assertIn("第2次重试", text)
        self.assertIn("fresh", text)

    def test_poll_exit_code_failure_is_not_treated_as_loaded(self):
        # 值非空但真实退出码非 0：不能当成已重新加载，最终超时返回 False
        replies = [
            (True, "PONG\n__XHM_RC__ 0"),
            (True, "old\n__XHM_RC__ 0"),
            (True, "(integer) 1\n__XHM_RC__ 0"),
        ] + [(True, "value\n__XHM_RC__ 1")] * 3
        output = []
        ok, _ = self._run(replies, output=output)
        self.assertFalse(ok)
        text = "\n".join(output)
        self.assertNotIn("缓存已重新加载", text)
        self.assertIn("缓存重载超时", text)

    def test_ping_identity_is_echoed(self):
        replies = [
            (True, "__XHM_AT__ hostA wasadmin\nPONG\n__XHM_RC__ 0"),
            (True, "old\n__XHM_RC__ 0"),
            (True, "(integer) 1\n__XHM_RC__ 0"),
            (True, "new\n__XHM_RC__ 0"),
        ]
        output = []
        ok, _ = self._run(replies, output=output)
        self.assertTrue(ok)
        self.assertIn("执行落点: HOST=hostA USER=wasadmin", "\n".join(output))

    def test_multi_node_header_uses_label(self):
        replies = [
            (True, "PONG\n__XHM_RC__ 0"),
            (True, "old\n__XHM_RC__ 0"),
            (True, "(integer) 1\n__XHM_RC__ 0"),
            (True, "new\n__XHM_RC__ 0"),
        ]
        output = []
        with mock.patch.object(dr, "_remote_redis", side_effect=replies):
            ok = dr._process_single_node("1", 0, 2, "key", "rediscli", [], output=output)
        self.assertTrue(ok)
        self.assertIn("[1/2] Redis节点1", "\n".join(output))


class ParallelWorkersTest(unittest.TestCase):
    def test_configured_worker_count_is_clamped(self):
        with mock.patch("common.framework_config.get", return_value=5):
            self.assertEqual(dr._parallel_node_workers(3), 3)
        with mock.patch("common.framework_config.get", return_value=4):
            self.assertEqual(dr._parallel_node_workers(10), 4)
        with mock.patch("common.framework_config.get", return_value=0):
            self.assertEqual(dr._parallel_node_workers(2), 1)

    def test_invalid_config_falls_back_to_default(self):
        with mock.patch("common.framework_config.get", return_value="bad"):
            self.assertEqual(dr._parallel_node_workers(10), 4)
        with mock.patch("common.framework_config.get", side_effect=TypeError("x")):
            self.assertEqual(dr._parallel_node_workers(10), 4)


class ArgsAndConfirmTest(unittest.TestCase):
    def test_resolve_node_selector(self):
        with mock.patch("modules.tools.config.IP_MAP", {"1": "a", "2": "b"}):
            self.assertEqual(dr._resolve_node_selector("all"), ["1", "2"])
            self.assertEqual(dr._resolve_node_selector("3"), ["1", "2"])
            self.assertEqual(dr._resolve_node_selector("1"), ["1"])
        with (
            mock.patch("modules.tools.config.IP_MAP", {"1": "a"}),
            self.assertRaises(dr.ValidationError),
        ):
            dr._resolve_node_selector("9")

    def test_parse_args_accepts_flags_and_default_node(self):
        with mock.patch("modules.tools.config.DEFAULT_IP_NUM", "2"):
            key, nodes = dr._parse_args(["del_redis.py", "cache-key"])
            self.assertEqual((key, nodes), ("cache-key", ["2"]))
        key, nodes = dr._parse_args(
            ["del_redis.py", "", "cache-key", "1", "--yes", "-y", "--with-auth"]
        )
        self.assertEqual((key, nodes), ("cache-key", ["1"]))

    def test_parse_args_missing_key_raises(self):
        with self.assertRaises(dr.ValidationError) as ctx:
            dr._parse_args(["del_redis.py", "--yes"])
        self.assertIn("参数不足", str(ctx.exception))

    def test_confirm_yes_paths(self):
        dr._confirm_del("key", ["1"], assume_yes=True)
        with (
            mock.patch.object(dr.sys, "stdin") as stdin,
            mock.patch("builtins.input", return_value="yes"),
            mock.patch.object(dr, "safe_print"),
        ):
            stdin.isatty.return_value = True
            dr._confirm_del("key", ["1"], assume_yes=False)

    def test_confirm_non_tty_exits(self):
        with mock.patch.object(dr.sys, "stdin") as stdin, mock.patch.object(dr, "safe_print"):
            stdin.isatty.return_value = False
            with self.assertRaises(SystemExit) as ctx:
                dr._confirm_del("key", ["1"], assume_yes=False)
        self.assertEqual(ctx.exception.code, 2)

    def test_confirm_rejection_exits(self):
        with (
            mock.patch.object(dr.sys, "stdin") as stdin,
            mock.patch("builtins.input", return_value="no"),
            mock.patch.object(dr, "safe_print"),
        ):
            stdin.isatty.return_value = True
            with self.assertRaises(SystemExit) as ctx:
                dr._confirm_del("key", ["1"], assume_yes=False)
        self.assertEqual(ctx.exception.code, 2)

    def test_confirm_eof_exits(self):
        with (
            mock.patch.object(dr.sys, "stdin") as stdin,
            mock.patch("builtins.input", side_effect=EOFError),
            mock.patch.object(dr, "safe_print"),
        ):
            stdin.isatty.return_value = True
            with self.assertRaises(SystemExit) as ctx:
                dr._confirm_del("key", ["1"], assume_yes=False)
        self.assertEqual(ctx.exception.code, 2)


class MainTest(unittest.TestCase):
    def test_debug_mode_delegates(self):
        with (
            mock.patch.object(sys, "argv", ["del_redis.py", "--debug"]),
            mock.patch.object(dr, "run_debug") as debug,
        ):
            dr.main()
        debug.assert_called_once_with(["del_redis.py", "--debug"])

    def test_success_flow_does_not_exit(self):
        with (
            mock.patch.object(sys, "argv", ["del_redis.py", "key", "1", "--yes"]),
            mock.patch.object(dr, "_assert_local_modules"),
            mock.patch.object(dr, "_parse_args", return_value=("key", ["1"])),
            mock.patch.object(dr, "_get_redis_config", return_value=("rediscli", [])),
            mock.patch.object(dr, "_confirm_del"),
            mock.patch.object(dr, "_process_nodes", return_value=[True]),
            mock.patch.object(dr, "safe_print"),
        ):
            dr.main()

    def test_any_node_failure_exits_two(self):
        with (
            mock.patch.object(sys, "argv", ["del_redis.py", "key", "1", "--yes"]),
            mock.patch.object(dr, "_assert_local_modules"),
            mock.patch.object(dr, "_parse_args", return_value=("key", ["1"])),
            mock.patch.object(dr, "_get_redis_config", return_value=("rediscli", [])),
            mock.patch.object(dr, "_confirm_del"),
            mock.patch.object(dr, "_process_nodes", return_value=[True, False]),
            mock.patch.object(dr, "safe_print"),
        ):
            with self.assertRaises(SystemExit) as ctx:
                dr.main()
        self.assertEqual(ctx.exception.code, 2)


class DebugHelperTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(dr, "safe_print")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_debug_targets_explicit_hosts(self):
        targets = dr._debug_targets(["--host", "10.0.0.1,10.0.0.2"])
        self.assertEqual(targets, [("10.0.0.1", "10.0.0.1"), ("10.0.0.2", "10.0.0.2")])

    def test_debug_targets_default_inventory_nodes(self):
        with mock.patch("modules.tools.config.IP_MAP", {"2": "b", "1": "a"}):
            self.assertEqual(dr._debug_targets([]), [("1", "a"), ("2", "b")])

    def test_debug_cache_key_skips_flags_and_selectors(self):
        self.assertEqual(dr._debug_cache_key(["x", "--host", "10.0.0.1", "key"]), "key")
        self.assertEqual(dr._debug_cache_key(["x", "--debug", "all"]), "__xhm_debug_probe__")

    def test_mask_secrets(self):
        text = "redis-cli -a 'p w' --requirepass secret PASSWD=abc"
        masked = dr._mask_secrets(text)
        self.assertNotIn("p w", masked)
        self.assertNotIn("secret", masked)
        self.assertNotIn("abc", masked)
        self.assertIn("****", masked)

    def test_dbg_env_reports_missing_and_present_variables(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(dr, "_dbg") as dbg:
            dr._dbg_env(False)
        self.assertIn("未设置", dbg.call_args.args[1])
        with (
            mock.patch.dict(os.environ, {"XHM_REDIS_PASSWORD": "x"}, clear=True),
            mock.patch.object(dr, "_dbg") as dbg,
        ):
            dr._dbg_env(False)
        self.assertIn("不会使用", dbg.call_args.args[1])

    def test_dbg_local_reports_config_without_side_effects(self):
        with (
            mock.patch.object(dr, "run_command", return_value=(True, "host", "")),
            mock.patch.object(dr, "_dbg") as dbg,
        ):
            dr._dbg_local("rediscli", ["-c"], want_auth=True)
        text = "\n".join(str(call.args[1]) for call in dbg.call_args_list)
        self.assertIn("rediscli", text)
        self.assertIn("REDISCLI_AUTH", text)

    def test_dbg_local_skips_hostname_line_when_first_probe_fails(self):
        # 取主机名失败（ok=False）时不打印空主机名，但后续地址/md5 探测照常进行。
        replies = [
            (False, "", ""),
            (True, "10.0.0.5\n", ""),
            (True, "d41d8cd98f00b204  /path/del_redis.py", ""),
        ]
        with (
            mock.patch.object(dr, "run_command", side_effect=replies),
            mock.patch.object(dr, "_dbg_section"),
            mock.patch.object(dr, "_dbg") as dbg,
        ):
            dr._dbg_local("rediscli", [], want_auth=False)
        text = "\n".join(str(call.args[1]) for call in dbg.call_args_list)
        self.assertNotIn("本机主机名", text)
        self.assertIn("本机地址: 10.0.0.5", text)
        self.assertIn("md5: d41d8cd98f00b204", text)


class CliScriptMaskTest(unittest.TestCase):
    """调试模式读取 wrapper 内容时，口令类参数必须先打码再输出。"""

    def test_wrapper_content_masks_password_like_values(self):
        script = '#!/bin/sh\nexec redis-cli -p 7006 -a topsecret "$@"\n'
        with (
            mock.patch.object(dr, "_remote_exec", return_value=(True, "__XHM_SCRIPT__\n" + script)),
            mock.patch.object(dr, "_resolve_host", side_effect=lambda host: host),
            mock.patch.object(dr, "_dbg") as dbg,
        ):
            dr._dbg_cli_script("10.0.0.1", "/home/wasadmin/bin/rediscli")

        rendered = "\n".join(str(call.args[1]) for call in dbg.call_args_list)
        self.assertIn("****", rendered)
        self.assertNotIn("topsecret", rendered)


class DebugNodeProbeTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(dr, "safe_print")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_ssh_failure_returns_ssh_mark(self):
        with (
            mock.patch.object(dr, "_resolve_host", return_value="10.0.0.1"),
            mock.patch.object(dr, "_remote_exec", return_value=(False, "timeout")),
            mock.patch.object(dr, "_dbg"),
        ):
            self.assertEqual(dr._dbg_node_probe("h", "rediscli", [], "", "key"), "SSH")

    def test_missing_cli_returns_conn_mark(self):
        with (
            mock.patch.object(dr, "_resolve_host", return_value="10.0.0.1"),
            mock.patch.object(
                dr, "_remote_exec", side_effect=[(True, "host\nuser\nip"), (True, "__XHM_NOCLI__")]
            ),
            mock.patch.object(dr, "_dbg"),
        ):
            self.assertEqual(dr._dbg_node_probe("h", "rediscli", [], "", "key"), "CONN")

    def test_noauth_returns_auth_mark(self):
        with (
            mock.patch.object(dr, "_resolve_host", return_value="10.0.0.1"),
            mock.patch.object(
                dr,
                "_remote_exec",
                side_effect=[(True, "host\nuser\nip"), (True, "/usr/bin/rediscli")],
            ),
            mock.patch.object(dr, "_dbg_cli_script"),
            mock.patch.object(
                dr, "_remote_redis", return_value=(True, "NOAUTH required\n__XHM_RC__ 0")
            ),
            mock.patch.object(dr, "_dbg"),
        ):
            self.assertEqual(dr._dbg_node_probe("h", "rediscli", [], "", "key"), "AUTH")

    def test_full_probe_returns_ok(self):
        with (
            mock.patch.object(dr, "_resolve_host", return_value="10.0.0.1"),
            mock.patch.object(
                dr,
                "_remote_exec",
                side_effect=[(True, "host\nuser\nip"), (True, "/usr/bin/rediscli")],
            ),
            mock.patch.object(dr, "_dbg_cli_script"),
            mock.patch.object(
                dr,
                "_remote_redis",
                side_effect=[
                    (True, "PONG\n__XHM_RC__ 0"),
                    (True, "value\n__XHM_RC__ 0"),
                    (True, "1234\n__XHM_RC__ 0"),
                ],
            ),
            mock.patch.object(dr, "_dbg") as dbg,
        ):
            self.assertEqual(dr._dbg_node_probe("h", "rediscli", [], "", "key"), "OK")
        text = "\n".join(str(call.args[1]) for call in dbg.call_args_list)
        self.assertIn("PING=PONG", text)
        self.assertIn("CLUSTER KEYSLOT", text)

    def test_ping_connection_failure_returns_conn_mark(self):
        with (
            mock.patch.object(dr, "_resolve_host", return_value="10.0.0.1"),
            mock.patch.object(
                dr,
                "_remote_exec",
                side_effect=[(True, "host\nuser\nip"), (True, "/usr/bin/rediscli")],
            ),
            mock.patch.object(dr, "_dbg_cli_script"),
            mock.patch.object(dr, "_remote_redis", return_value=(False, "ERR boom\n__XHM_RC__ 1")),
            mock.patch.object(dr, "_dbg") as dbg,
        ):
            self.assertEqual(dr._dbg_node_probe("h", "rediscli", [], "", "key"), "CONN")
        text = "\n".join(str(call.args[1]) for call in dbg.call_args_list)
        self.assertIn("PING 失败", text)
        self.assertIn("ERR boom", text)

    def test_ping_failure_body_blank_lines_are_skipped(self):
        # 远端正文里的空行不能生成空的 "  | " 日志行：只打印非空行。
        with (
            mock.patch.object(
                dr, "_remote_redis", return_value=(False, "\nERR boom\n__XHM_RC__ 1")
            ),
            mock.patch.object(dr, "_dbg") as dbg,
        ):
            self.assertEqual(dr._dbg_probe_ping("h", "rediscli", [], ""), "CONN")
        rendered = [str(call.args[1]) for call in dbg.call_args_list]
        self.assertIn("PING 失败", rendered[0])
        self.assertEqual(len(rendered), 2)
        self.assertIn("ERR boom", rendered[1])
        self.assertNotIn(rendered[0], ("", "  | "))

    def test_get_and_slot_failures_still_return_ok(self):
        with (
            mock.patch.object(dr, "_resolve_host", return_value="10.0.0.1"),
            mock.patch.object(
                dr,
                "_remote_exec",
                side_effect=[(True, "host\nuser\nip"), (True, "/usr/bin/rediscli")],
            ),
            mock.patch.object(dr, "_dbg_cli_script"),
            mock.patch.object(
                dr,
                "_remote_redis",
                side_effect=[
                    (True, "PONG\n__XHM_RC__ 0"),
                    (False, "get down\n__XHM_RC__ 1"),
                    (False, "cluster down\n__XHM_RC__ 1"),
                ],
            ),
            mock.patch.object(dr, "_dbg") as dbg,
        ):
            self.assertEqual(dr._dbg_node_probe("h", "rediscli", [], "", "key"), "OK")
        levels = [call.args[0] for call in dbg.call_args_list]
        text = "\n".join(str(call.args[1]) for call in dbg.call_args_list)
        self.assertIn("WARN", levels)
        self.assertIn("get down", text)
        self.assertIn("CLUSTER KEYSLOT 不可用", text)
        self.assertIn("cluster down", text)

    def test_ping_identity_is_reported(self):
        with (
            mock.patch.object(dr, "_resolve_host", return_value="10.0.0.1"),
            mock.patch.object(
                dr,
                "_remote_exec",
                side_effect=[(True, "host\nuser\nip"), (True, "/usr/bin/rediscli")],
            ),
            mock.patch.object(dr, "_dbg_cli_script"),
            mock.patch.object(
                dr,
                "_remote_redis",
                side_effect=[
                    (True, "__XHM_AT__ hostA wasadmin\nPONG\n__XHM_RC__ 0"),
                    (True, "value\n__XHM_RC__ 0"),
                    (True, "1234\n__XHM_RC__ 0"),
                ],
            ),
            mock.patch.object(dr, "_dbg") as dbg,
        ):
            self.assertEqual(dr._dbg_node_probe("h", "rediscli", [], "", "key"), "OK")
        text = "\n".join(str(call.args[1]) for call in dbg.call_args_list)
        self.assertIn("HOST=hostA USER=wasadmin", text)


class RunDebugTest(unittest.TestCase):
    """--debug 只读模式：只做分层探测，绝不走删除/重载链路。"""

    def test_read_only_debug_probes_nodes_without_any_delete(self):
        argv = ["del_redis.py", "--debug", "cache-key"]
        with (
            mock.patch.object(dr, "_assert_local_modules"),
            mock.patch.object(dr, "_get_redis_config", return_value=("rediscli", [])),
            mock.patch.object(dr, "_debug_targets", return_value=[("1", "redisa1")]),
            mock.patch.object(dr, "_debug_cache_key", return_value="cache-key"),
            mock.patch.object(dr, "_dbg_local") as local,
            mock.patch.object(dr, "_dbg_env") as env,
            mock.patch.object(dr, "_dbg_node_probe", return_value="OK") as probe,
            mock.patch.object(
                dr, "_process_single_node", side_effect=AssertionError("debug 模式不得删除")
            ),
            mock.patch.object(dr, "safe_print"),
        ):
            dr.run_debug(argv)

        local.assert_called_once_with("rediscli", [], False)
        env.assert_called_once_with(False)
        probe.assert_called_once_with("redisa1", "rediscli", [], "", "cache-key")

    def test_debug_auth_failure_is_reported_and_other_nodes_still_probed(self):
        argv = ["del_redis.py", "--debug", "--with-auth", "cache-key"]
        with (
            mock.patch.object(dr, "_assert_local_modules"),
            mock.patch.object(dr, "_get_redis_config", return_value=("rediscli", [])),
            mock.patch.object(
                dr, "_debug_targets", return_value=[("1", "redisa1"), ("2", "redisb1")]
            ),
            mock.patch.object(dr, "_debug_cache_key", return_value="cache-key"),
            mock.patch.object(dr, "_dbg_local"),
            mock.patch.object(dr, "_dbg_env"),
            mock.patch.object(dr, "get_password", side_effect=[dr.XhmError("no password"), "pw-2"]),
            mock.patch.object(dr, "_dbg_node_probe", return_value="OK") as probe,
            mock.patch.object(dr, "_dbg") as dbg,
            mock.patch.object(dr, "safe_print"),
        ):
            dr.run_debug(argv)

        # 节点 1 取口令失败只跳过该节点，节点 2 继续探测。
        probe.assert_called_once_with("redisb1", "rediscli", [], "pw-2", "cache-key")
        text = "\n".join(str(call.args[1]) for call in dbg.call_args_list)
        self.assertIn("取口令失败", text)
        self.assertIn("节点要求认证", text)


class AssertLocalModulesTest(unittest.TestCase):
    def test_passes_for_local_modules(self):
        dr._assert_local_modules()

    def test_raises_for_foreign_module(self):
        import common.config as common_config

        with mock.patch.object(common_config, "__file__", "/elsewhere/common/config.py"):
            with self.assertRaises(dr.XhmError) as ctx:
                dr._assert_local_modules()
        self.assertIn("导入到了别的项目副本", str(ctx.exception))


class BootstrapPathTest(unittest.TestCase):
    """仓库根自举：即使执行前 sys.path 里没有仓库根，也要把它插到最前。"""

    def test_import_inserts_repo_root_when_absent(self):
        module_path = os.path.join(_ROOT, "modules", "tools", "del_redis.py")
        saved_path = list(sys.path)
        try:
            sys.path[:] = [
                entry for entry in sys.path if os.path.abspath(entry or os.getcwd()) != _ROOT
            ]
            self.assertNotIn(_ROOT, sys.path)

            spec = importlib.util.spec_from_file_location("del_redis_bootstrap_probe", module_path)
            loaded = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(loaded)

            self.assertEqual(loaded._REPO_ROOT, _ROOT)
            self.assertEqual(sys.path[0], _ROOT)
        finally:
            sys.path[:] = saved_path


if __name__ == "__main__":
    unittest.main()
