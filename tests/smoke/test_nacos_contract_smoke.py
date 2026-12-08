# -*- coding: utf-8 -*-
"""Nacos 本地契约 smoke：真实 socket + 真实 HTTP 覆盖完整巡检链路。

测试内用标准库 ``http.server.ThreadingHTTPServer`` 在 ``127.0.0.1:0`` 起一个
假 Nacos（端口由系统分配），按 ``check_nacos`` 实际发出的请求实现两个端点：

- ``POST /nacos/v1/auth/users/login``：表单登录，校验用户名/口令后返回
  ``accessToken``；口令错误返回 Nacos 风格的 403 JSON；
- ``GET /nacos/v1/ns/instance/list``：校验 ``Authorization: Bearer <token>``，
  记录 ``serviceName``/``namespaceId`` 等查询参数，返回实例列表；另可切换为
  403 / 非法 JSON / 500 / 空列表等失败分支。

两条后端都由真实代码执行：

- httpx：``_get_http_client`` 被换成一个真实的 ``httpx.Client``
  （``trust_env=False`` 避免本机代理变量干扰），但仍是真实 socket 往返；
- curl：把模块的 ``_httpx`` 置空，``_curl_post_form`` / ``_curl_get_json``
  会真的 fork ``curl`` 子进程；``run_command`` 只包一层计数，仍然调用原函数。

不启动真实 Nacos 容器，不联网（除 127.0.0.1），不裸 sleep，默认单测
（未设置 ``XHM_SMOKE=1``）全部跳过。
"""

from __future__ import annotations

import json
import os
import threading
import unittest
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from modules.monitor.check_nacos import check_nacos as nacos

from . import smoke_helpers as h

try:
    import httpx
except ImportError:  # pragma: no cover - 最小运行环境未装 httpx
    httpx = None


LOGIN_PATH = "/nacos/v1/auth/users/login"
LIST_PATH = "/nacos/v1/ns/instance/list"


class _FakeNacosServer(ThreadingHTTPServer):
    """记录请求并可按 case 切换响应模式的假 Nacos。"""

    daemon_threads = True
    allow_reuse_address = True


class _FakeNacosHandler(BaseHTTPRequestHandler):
    """只实现 check_nacos 用到的两个端点，字段名以客户端代码为准。"""

    server_version = "FakeNacos/1.0"

    def log_message(self, _format, *args):  # 静音默认访问日志，避免污染测试输出
        pass

    def do_POST(self):
        path = urlsplit(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8")
        form = parse_qs(raw, keep_blank_values=True)
        username = form.get("username", [None])[0]
        password = form.get("password", [None])[0]
        self._record(
            {
                "method": "POST",
                "path": path,
                "username": username,
                "password": password,
                "content_type": self.headers.get("Content-Type"),
            }
        )
        if path != LOGIN_PATH:
            self._send_json(404, {"status": 404, "message": "not found"})
            return
        if username == self.server.username and password == self.server.password:
            self._send_json(
                200,
                {
                    "accessToken": self.server.token,
                    "tokenTtl": 18000,
                    "globalAdmin": True,
                    "username": username,
                },
            )
        else:
            self._send_json(403, {"status": 403, "message": "unknown user!"})

    def do_GET(self):
        parsed = urlsplit(self.path)
        params = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
        auth = self.headers.get("Authorization") or ""
        has_token = auth.startswith("Bearer ")
        token_ok = has_token and auth[len("Bearer ") :] == self.server.token
        service_name = params.get("serviceName", "")
        app_name = service_name.split("@@", 1)[1] if "@@" in service_name else service_name
        self._record(
            {
                "method": "GET",
                "path": parsed.path,
                "serviceName": service_name,
                "app": app_name,
                "groupName": params.get("groupName"),
                "namespaceId": params.get("namespaceId"),
                "pageNo": params.get("pageNo"),
                "pageSize": params.get("pageSize"),
                "has_token": has_token,
                "token_ok": token_ok,
            }
        )
        if parsed.path != LIST_PATH:
            self._send_json(404, {"status": 404, "message": "not found"})
            return
        if not token_ok:
            self._send_json(403, {"status": 403, "message": "token invalid"})
            return
        mode = self.server.mode
        if mode == "forbidden":
            self._send_json(403, {"status": 403, "message": "forbidden"})
        elif mode == "bad_json":
            self._send_raw(200, b"{not-json")
        elif mode == "server_error":
            self._send_json(500, {"status": 500, "message": "boom"})
        elif mode == "empty":
            self._send_json(200, {"hosts": [], "dom": "DEFAULT"})
        else:
            hosts = [{"ip": ip, "port": 8080} for ip in self.server.instances.get(app_name, [])]
            self._send_json(200, {"hosts": hosts, "dom": "DEFAULT"})

    def _record(self, entry):
        with self.server.lock:
            self.server.requests.append(entry)

    def _send_json(self, code, payload):
        self._send_raw(code, json.dumps(payload).encode("utf-8"))

    def _send_raw(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _NacosContractBase(unittest.TestCase):
    """起假 Nacos，并把 check_nacos 的配置取值指到它上面。"""

    def setUp(self):
        self._stack = ExitStack()
        self.addCleanup(self._stack.close)

        self.server = _FakeNacosServer(("127.0.0.1", 0), _FakeNacosHandler)
        self.server.username = "nacos"
        self.server.password = "p@ss&word"
        self.server.token = "contract-token"
        self.server.instances = {}
        self.server.mode = "ok"
        self.server.requests = []
        self.server.lock = threading.Lock()
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        self.addCleanup(self._stop_server)

        # 绑定完成后端口立即可用，不需要 sleep 轮询。
        self.port = self.server.server_address[1]
        self.user = "nacos"
        self.password = "p@ss&word"
        self.group = "hsh&x=1"
        self.namespace = "ns#1"
        self.messages = []

        def record_message(message):
            self.messages.append(str(message))

        # 清空代理变量，确保 httpx/curl 都直连 127.0.0.1，不被本机代理劫持。
        self._stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "http_proxy": "",
                    "https_proxy": "",
                    "all_proxy": "",
                    "HTTP_PROXY": "",
                    "HTTPS_PROXY": "",
                    "ALL_PROXY": "",
                    "NO_PROXY": "127.0.0.1,localhost",
                    "no_proxy": "127.0.0.1,localhost",
                },
            )
        )
        self._stack.enter_context(
            mock.patch.object(nacos, "safe_print", side_effect=record_message)
        )
        self._stack.enter_context(
            mock.patch.object(nacos, "_nacos_scheme", side_effect=lambda: "http")
        )
        self._stack.enter_context(
            mock.patch.object(nacos, "_nacos_port", side_effect=lambda: self.port)
        )
        self._stack.enter_context(
            mock.patch.object(nacos, "_nacos_user", side_effect=lambda: self.user)
        )
        self._stack.enter_context(
            mock.patch.object(nacos, "_nacos_pass", side_effect=lambda: self.password)
        )
        self._stack.enter_context(
            mock.patch.object(nacos, "_get_nacos_group", side_effect=lambda: self.group)
        )
        self._stack.enter_context(
            mock.patch.object(nacos, "_nacos_namespace", side_effect=lambda: self.namespace)
        )

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)

    def _run_chain(self, expected_map):
        """登录 → 并行查询 → 比较，返回 (addr, rows)。"""
        token, addr = nacos._login_nacos(["127.0.0.1"])
        self.assertIsNotNone(token, "登录应成功，实际拿到空 token；消息: {}".format(self.messages))
        self.assertEqual(addr, "127.0.0.1:{}".format(self.port))
        app_results = nacos._query_app_instances(addr, token, expected_map)
        return addr, nacos._compare_results(expected_map, app_results, "now")

    def _requests(self, method):
        return [entry for entry in self.server.requests if entry["method"] == method]

    def _status_by_key(self, rows):
        return {(row[1], row[2]): row[3] for row in rows}


@h.smoke_only
@unittest.skipIf(httpx is None, "未安装 httpx，跳过 httpx 后端契约 smoke")
class NacosHttpxContractSmokeTest(_NacosContractBase):
    """真实 httpx 后端：真实 socket 往返假 Nacos。"""

    def setUp(self):
        super().setUp()
        self.client = httpx.Client(timeout=30, follow_redirects=True, trust_env=False)
        self.addCleanup(self.client.close)
        self._stack.enter_context(
            mock.patch.object(nacos, "_get_http_client", return_value=self.client)
        )
        self.curl_calls = []
        real_run = nacos.run_command

        def counting_run(cmd, *args, **kwargs):
            self.curl_calls.append(list(cmd))
            return real_run(cmd, *args, **kwargs)

        self._stack.enter_context(mock.patch.object(nacos, "run_command", side_effect=counting_run))

    def test_login_query_compare_success(self):
        self.server.instances = {
            "app1": ["10.0.0.1", "10.0.0.9"],
            "app2": ["10.0.0.2"],
        }
        expected = {"app1": ["10.0.0.1"], "app2": ["10.0.0.2"]}

        addr, rows = self._run_chain(expected)

        self.assertEqual(addr, "127.0.0.1:{}".format(self.port))
        self.assertEqual(
            rows,
            [
                ("now", "app1", "10.0.0.1", 1),
                ("now", "app2", "10.0.0.2", 1),
            ],
        )
        # 真实请求到达假服务器：1 次登录 + 每个应用 1 次查询
        self.assertEqual(len(self._requests("POST")), 1)
        login = self._requests("POST")[0]
        self.assertEqual(login["path"], LOGIN_PATH)
        self.assertEqual(login["username"], "nacos")
        self.assertEqual(login["password"], "p@ss&word")  # 口令经表单编码后原样到达
        gets = self._requests("GET")
        self.assertEqual({entry["app"] for entry in gets}, {"app1", "app2"})
        self.assertTrue(all(entry["path"] == LIST_PATH for entry in gets))
        self.assertTrue(all(entry["token_ok"] for entry in gets))
        # httpx 成功路径不触发 curl 回退
        self.assertEqual(self.curl_calls, [])
        self.assertFalse(
            any("[!] httpx" in message for message in self.messages),
            "httpx 不应回退 curl: {}".format(self.messages),
        )

    def test_wrong_password_login_fails_without_exception(self):
        self.password = "p@ss&wrong"
        self.server.instances = {"app1": ["10.0.0.1"]}

        token, addr = nacos._login_nacos(["127.0.0.1"])

        self.assertIsNone(token)
        self.assertIsNone(addr)
        login = self._requests("POST")[0]
        self.assertEqual(login["password"], "p@ss&wrong")
        # 登录失败后不应再发起实例查询
        self.assertEqual(self._requests("GET"), [])
        self.assertEqual(self.curl_calls, [])

    def test_query_failures_map_to_status_2(self):
        expected = {"app1": ["10.0.0.1"]}
        cases = {
            "forbidden": "Nacos 实例查询失败",
            "bad_json": "Nacos 实例响应解析失败",
            "server_error": "Nacos 实例查询失败",
        }
        for mode, message in cases.items():
            with self.subTest(mode=mode):
                self.server.mode = mode
                self.server.requests.clear()
                self.messages.clear()

                _addr, rows = self._run_chain(expected)

                self.assertEqual(self._status_by_key(rows)[("app1", "10.0.0.1")], 2)
                self.assertTrue(
                    any(message in item for item in self.messages),
                    "缺少预期错误信息 {!r}: {}".format(message, self.messages),
                )
                # 查询确实到达了服务端，只是按该分支失败
                self.assertEqual(len(self._requests("GET")), 1)

    def test_empty_instance_list_maps_to_status_0(self):
        self.server.mode = "empty"
        self.server.instances = {"app1": ["10.0.0.1"]}
        expected = {"app1": ["10.0.0.1", "10.0.0.2"]}

        _addr, rows = self._run_chain(expected)

        by_key = self._status_by_key(rows)
        self.assertEqual(by_key[("app1", "10.0.0.1")], 0)
        self.assertEqual(by_key[("app1", "10.0.0.2")], 0)

    def test_params_are_urlencoded_and_reach_server(self):
        self.server.instances = {"app1": ["10.0.0.1"]}
        expected = {"app1": ["10.0.0.1"]}

        _addr, rows = self._run_chain(expected)

        self.assertEqual(self._status_by_key(rows)[("app1", "10.0.0.1")], 1)
        query = self._requests("GET")[0]
        # & / = / # 等保留字符经 urlencode 后仍能原样还原，说明编码正确
        self.assertEqual(query["serviceName"], "hsh&x=1@@app1")
        self.assertEqual(query["namespaceId"], "ns#1")
        self.assertIsNone(query["groupName"])
        self.assertIsNone(query["pageNo"])
        self.assertIsNone(query["pageSize"])
        self.assertTrue(query["has_token"])


@h.smoke_only
class NacosCurlContractSmokeTest(_NacosContractBase):
    """真实 curl 后端：把 ``_httpx`` 置空，真正 fork curl 子进程。"""

    def setUp(self):
        super().setUp()
        self._stack.enter_context(mock.patch.object(nacos, "_httpx", None))
        self.curl_calls = []
        real_run = nacos.run_command

        def counting_run(cmd, *args, **kwargs):
            self.curl_calls.append(list(cmd))
            return real_run(cmd, *args, **kwargs)

        # side_effect 只计数，返回值来自真实 run_command：curl 真的执行。
        self._stack.enter_context(mock.patch.object(nacos, "run_command", side_effect=counting_run))

    def test_curl_success_matches_httpx_and_cleans_form_file(self):
        self.server.instances = {
            "app1": ["10.0.0.1", "10.0.0.9"],
            "app2": ["10.0.0.2"],
        }
        expected = {"app1": ["10.0.0.1"], "app2": ["10.0.0.2"]}

        _addr, rows = self._run_chain(expected)

        # 与 httpx 后端相同的用户可见结果
        self.assertEqual(
            rows,
            [
                ("now", "app1", "10.0.0.1", 1),
                ("now", "app2", "10.0.0.2", 1),
            ],
        )
        self.assertEqual(len(self._requests("POST")), 1)
        self.assertEqual(self._requests("POST")[0]["password"], "p@ss&word")
        gets = self._requests("GET")
        self.assertEqual({entry["app"] for entry in gets}, {"app1", "app2"})
        self.assertTrue(all(entry["token_ok"] for entry in gets))
        # 证明 curl 真的被执行（而不是走了别处）
        self.assertTrue(self.curl_calls, "未观察到 curl 命令")
        self.assertTrue(all(cmd[0] == "curl" for cmd in self.curl_calls))
        # 登录表单临时文件在请求完成后已清理
        form_paths = [
            cmd[cmd.index("-d") + 1][1:]
            for cmd in self.curl_calls
            if "-d" in cmd and cmd[cmd.index("-d") + 1].startswith("@")
        ]
        self.assertTrue(form_paths, "登录命令未使用 -d @file")
        self.assertFalse([path for path in form_paths if os.path.exists(path)])

    def test_curl_wrong_password_login_fails_without_exception(self):
        self.password = "bad-password"
        self.server.instances = {"app1": ["10.0.0.1"]}

        token, addr = nacos._login_nacos(["127.0.0.1"])

        self.assertIsNone(token)
        self.assertIsNone(addr)
        self.assertEqual(self._requests("GET"), [])
        self.assertTrue(self.curl_calls)
        self.assertTrue(all(cmd[0] == "curl" for cmd in self.curl_calls))
        self.assertEqual(self._requests("POST")[0]["password"], "bad-password")


if __name__ == "__main__":
    unittest.main()
