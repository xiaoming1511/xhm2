# -*- coding: utf-8 -*-
"""check_nacos（Nacos 实例巡检）业务层关键路径测试。

HTTP/curl 与清单全部 mock，不联网：
- 登录 token 获取（多节点回退、坏响应）；
- 实例列表解析与一致性比较（正常 / 缺失 / 查询失败）；
- curl 回退的命令构造与临时文件清理；
- 主流程的认证失败、空环境、落盘失败退出码。
"""

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.monitor.check_nacos import check_nacos as nacos


class SplitHttpCodeTest(unittest.TestCase):
    def test_two_xx_ok(self):
        self.assertEqual(nacos._split_http_code("body\n200"), (True, "body"))

    def test_non_2xx_fails(self):
        self.assertEqual(nacos._split_http_code("denied\n401"), (False, "denied"))

    def test_no_status_code_is_passthrough(self):
        self.assertEqual(nacos._split_http_code("plain"), (True, "plain"))


class CurlFallbackTest(unittest.TestCase):
    def test_post_form_uses_private_temp_file_and_cleans_up(self):
        captured = {}

        def fake_run(cmd, timeout=30):
            captured["cmd"] = cmd
            path = cmd[cmd.index("-d") + 1].lstrip("@")
            captured["path"] = path
            with open(path, encoding="utf-8") as handle:
                captured["body"] = handle.read()
            return True, "token-body\n200", ""

        with mock.patch.object(nacos, "run_command", side_effect=fake_run):
            ok, body = nacos._curl_post_form(
                "http://nacos/login", {"username": "u", "password": "p&1"}
            )

        self.assertTrue(ok)
        self.assertEqual(body, "token-body")
        self.assertIn("password=p%261", captured["body"])
        # 临时文件用完即删，明文口令不会残留
        self.assertFalse(os.path.exists(captured["path"]))

    def test_post_form_propagates_command_failure(self):
        with mock.patch.object(nacos, "run_command", return_value=(False, "curl err", "")):
            self.assertEqual(nacos._curl_post_form("u", {}), (False, "curl err"))

    def test_get_json_sends_token_header(self):
        with mock.patch.object(
            nacos, "run_command", return_value=(True, "{}" + "\n200", "")
        ) as runner:
            ok, body = nacos._curl_get_json("http://nacos/list", "tok")
        self.assertTrue(ok)
        self.assertEqual(body, "{}")
        cmd = runner.call_args.args[0]
        self.assertIn("Authorization: Bearer tok", cmd)
        self.assertNotIn("tok", cmd[-1])

    def test_http_helpers_fall_back_when_httpx_missing(self):
        with (
            mock.patch.object(nacos, "_httpx", None),
            mock.patch.object(nacos, "_curl_post_form", return_value=(True, "post")) as post,
            mock.patch.object(nacos, "_curl_get_json", return_value=(True, "get")) as get,
        ):
            self.assertEqual(nacos._http_post_form("u", {"a": 1}), (True, "post"))
            self.assertEqual(nacos._http_get_json("u", "t"), (True, "get"))
        post.assert_called_once_with("u", {"a": 1}, 30)
        get.assert_called_once_with("u", "t", 30)


class ConfigHelpersTest(unittest.TestCase):
    def test_env_overrides_config(self):
        with (
            mock.patch.dict(
                os.environ,
                {"NACOS_USER": "envuser", "NACOS_NAMESPACE": "envns"},
                clear=False,
            ),
            mock.patch("modules.monitor.check_nacos.config.USER", "cfguser"),
            mock.patch("modules.monitor.check_nacos.config.NAMESPACE", "cfgns"),
        ):
            self.assertEqual(nacos._nacos_user(), "envuser")
            self.assertEqual(nacos._nacos_namespace(), "envns")

    def test_config_defaults(self):
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("modules.monitor.check_nacos.config.USER", "cfguser"),
            mock.patch("modules.monitor.check_nacos.config.NAMESPACE", "cfgns"),
            mock.patch("modules.monitor.check_nacos.config.NACOS_GROUP", "grp"),
            mock.patch("modules.monitor.check_nacos.config.SCHEME", ""),
            mock.patch("modules.monitor.check_nacos.config.PORT", "bad"),
        ):
            self.assertEqual(nacos._nacos_user(), "cfguser")
            self.assertEqual(nacos._nacos_namespace(), "cfgns")
            self.assertEqual(nacos._get_nacos_group(), "grp")
            self.assertEqual(nacos._nacos_scheme(), "http")
            self.assertEqual(nacos._nacos_port(), 8848)

    def test_port_from_config(self):
        with mock.patch("modules.monitor.check_nacos.config.PORT", "8849"):
            self.assertEqual(nacos._nacos_port(), 8849)


class ExpectedMapTest(unittest.TestCase):
    def test_builds_map_from_group_vars_and_host_extras(self):
        raw = {
            "group_vars": {"jar": {"apps_base": [{"name": "app1"}, {"name": ""}]}},
            "host_vars": {"h1": {"apps_extra": [{"name": "app2"}, {}]}},
            "hosts_by_group": {
                "jar_a": [
                    {"name": "h1", "ansible_host": "1.1.1.1"},
                    {"name": "h2", "ansible_host": "1.1.1.2"},
                ],
                "jar_b": [{"name": "h3", "ansible_host": "1.1.1.9"}],
            },
        }
        with mock.patch.object(nacos, "get_raw_inventory", return_value=raw):
            expected = nacos.get_expected_map_for_env("a")
        self.assertEqual(expected, {"app1": ["1.1.1.1", "1.1.1.2"], "app2": ["1.1.1.1"]})

    def test_detect_env(self):
        with mock.patch.object(nacos, "detect_active_env_suffixes", return_value=["c"]) as detect:
            self.assertEqual(nacos.detect_env(), "c")
        detect.assert_called_once_with(labels=["a", "b", "c"], check_ports=False)
        with mock.patch.object(nacos, "detect_active_env_suffixes", return_value=[]):
            self.assertIsNone(nacos.detect_env())


class LoginTest(unittest.TestCase):
    def test_http_scheme_warns_once_and_returns_first_valid_token(self):
        with (
            mock.patch.object(nacos, "_nacos_scheme", return_value="http"),
            mock.patch.object(nacos, "_nacos_port", return_value=8848),
            mock.patch.object(nacos, "_nacos_user", return_value="nacos"),
            mock.patch.object(nacos, "_nacos_pass", return_value="pass"),
        ):
            replies = [
                (True, "not-json"),
                (True, json.dumps({"noToken": 1})),
                (True, json.dumps({"accessToken": "tok"})),
            ]
            with (
                mock.patch.object(nacos, "_http_post_form", side_effect=replies) as post,
                mock.patch.object(nacos, "safe_print") as printer,
            ):
                token, addr = nacos._login_nacos(["1.1.1.1", "1.1.1.2", "1.1.1.3"])

        self.assertEqual((token, addr), ("tok", "1.1.1.3:8848"))
        self.assertEqual(post.call_count, 3)
        self.assertIn("http 明文传输", printer.call_args_list[0].args[0])

    def test_all_nodes_failing_returns_none(self):
        with (
            mock.patch.object(nacos, "_nacos_scheme", return_value="https"),
            mock.patch.object(nacos, "_nacos_port", return_value=8848),
            mock.patch.object(nacos, "_nacos_user", return_value="nacos"),
            mock.patch.object(nacos, "_nacos_pass", return_value="pass"),
            mock.patch.object(nacos, "_http_post_form", return_value=(False, "")),
        ):
            self.assertEqual(nacos._login_nacos(["1.1.1.1"]), (None, None))


class QueryTest(unittest.TestCase):
    def test_query_one_app_success(self):
        with (
            mock.patch.object(nacos, "_nacos_scheme", return_value="https"),
            mock.patch.object(nacos, "_get_nacos_group", return_value="hsh"),
            mock.patch.object(nacos, "_nacos_namespace", return_value="prod"),
            mock.patch.object(
                nacos,
                "_http_get_json",
                return_value=(True, json.dumps({"hosts": [{"ip": "1.1.1.1"}]})),
            ) as get,
        ):
            app, ips, failed = nacos._query_one_app("nacos:8848", "tok", "app1")
        self.assertEqual((app, ips, failed), ("app1", ["1.1.1.1"], False))
        url = get.call_args.args[0]
        self.assertIn("serviceName=hsh%40%40app1", url)
        self.assertIn("namespaceId=prod", url)
        self.assertNotIn("tok", url)

    def test_query_one_app_request_failure_and_bad_json(self):
        with (
            mock.patch.object(nacos, "_nacos_scheme", return_value="https"),
            mock.patch.object(nacos, "_get_nacos_group", return_value="hsh"),
            mock.patch.object(nacos, "_nacos_namespace", return_value="prod"),
            mock.patch.object(nacos, "_http_get_json", return_value=(False, "")),
            mock.patch.object(nacos, "safe_print"),
        ):
            self.assertEqual(nacos._query_one_app("n", "t", "app"), ("app", [], True))
        with (
            mock.patch.object(nacos, "_nacos_scheme", return_value="https"),
            mock.patch.object(nacos, "_get_nacos_group", return_value="hsh"),
            mock.patch.object(nacos, "_nacos_namespace", return_value="prod"),
            mock.patch.object(nacos, "_http_get_json", return_value=(True, "bad-json")),
            mock.patch.object(nacos, "safe_print"),
        ):
            self.assertEqual(nacos._query_one_app("n", "t", "app"), ("app", [], True))

    def test_query_app_instances_collects_and_marks_exceptions(self):
        def fake_query(_nacos, _token, app):
            if app == "boom":
                raise RuntimeError("x")
            return app, ["1.1.1.1"], app == "missing"

        with (
            mock.patch.object(nacos, "_query_one_app", side_effect=fake_query),
            mock.patch.object(nacos, "safe_print") as printer,
        ):
            result = nacos._query_app_instances("n", "t", {"ok": [], "missing": [], "boom": []})
        self.assertEqual(result["ok"], (["1.1.1.1"], False))
        self.assertEqual(result["missing"], (["1.1.1.1"], True))
        self.assertEqual(result["boom"], ([], True))
        self.assertIn("查询异常", printer.call_args.args[0])

    def test_compare_results_status_codes(self):
        expected = {"app1": ["1.1.1.1", "1.1.1.2"], "app2": ["1.1.1.3"]}
        results = {
            "app1": (["1.1.1.1"], False),
            "app2": ([], True),
        }
        rows = nacos._compare_results(expected, results, "now")
        by_key = {(r[1], r[2]): r[3] for r in rows}
        self.assertEqual(by_key[("app1", "1.1.1.1")], 1)
        self.assertEqual(by_key[("app1", "1.1.1.2")], 0)
        self.assertEqual(by_key[("app2", "1.1.1.3")], 2)
        self.assertTrue(all(r[0] == "now" for r in rows))


class MainTest(unittest.TestCase):
    def _run(self, argv, pass_set=True, label="a", token="tok", write=True, query_failed=False):
        fmt = mock.MagicMock()
        fmt.output_result.return_value = 0

        def _on_error(*_args, **_kwargs):
            fmt.output_result.return_value = 1

        fmt.error.side_effect = _on_error
        app_results = {"app1": (["1.1.1.1"], query_failed)}
        expected = {"app1": ["1.1.1.1"]}
        with (
            mock.patch.object(sys, "argv", ["check_nacos.py", *argv]),
            mock.patch.object(nacos, "_nacos_pass", return_value="pass" if pass_set else None),
            mock.patch("common.output.create_formatter", return_value=fmt),
            mock.patch.object(nacos, "detect_env", return_value=label),
            mock.patch.object(nacos, "get_expected_map_for_env", return_value=expected),
            mock.patch.object(
                nacos,
                "get_raw_inventory",
                return_value={"hosts_by_group": {"nacos_a": [{"ansible_host": "1.1.1.1"}]}},
            ),
            mock.patch.object(
                nacos, "_login_nacos", return_value=(token, "1.1.1.1:8848" if token else None)
            ),
            mock.patch.object(nacos, "_query_app_instances", return_value=app_results),
            mock.patch.object(nacos, "write_results", return_value=write),
            mock.patch.object(nacos, "format_timestamp", return_value="now"),
            redirect_stdout(io.StringIO()),
            mock.patch.object(nacos, "safe_print"),
            mock.patch("common.utils.safe_print"),
        ):
            try:
                nacos.main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, fmt

    def test_missing_password_fails_with_config_error(self):
        code, _fmt = self._run([], pass_set=False)
        self.assertEqual(code, 2)

    def test_no_active_environment_exits_nonzero(self):
        code, fmt = self._run([], label=None)
        self.assertEqual(code, 1)
        self.assertTrue(fmt.error.called)

    def test_login_failure_exits_nonzero(self):
        code, fmt = self._run([], token=None)
        self.assertEqual(code, 1)
        self.assertTrue(fmt.error.called)

    def test_success_runs_comparison_and_outputs_json_payload(self):
        code, fmt = self._run(["--json"])
        self.assertEqual(code, 0)
        self.assertTrue(fmt.success.called)
        payload = fmt.success.call_args.kwargs["data"]
        self.assertEqual(payload["environment"], "a")
        self.assertEqual(payload["results"], [{"app": "app1", "ip": "1.1.1.1", "status": 1}])

    def test_write_failure_sets_error_exit_code(self):
        code, fmt = self._run([], write=False)
        self.assertEqual(code, 1)
        self.assertTrue(fmt.error.called)

    def test_query_failure_is_reported_but_written_as_env_error(self):
        code, fmt = self._run(["--json"], query_failed=True)
        self.assertEqual(code, 0)
        payload = fmt.success.call_args.kwargs["data"]
        self.assertEqual(payload["query_failed_apps"], ["app1"])
        self.assertEqual(payload["results"][0]["status"], 2)


if __name__ == "__main__":
    unittest.main()
