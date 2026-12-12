# -*- coding: utf-8 -*-
"""check_nacos 的 httpx 后端测试（MockTransport，不真实联网）。

``check_nacos`` 把 httpx 当可选依赖：装了就走连接池复用，缺失或请求异常
时回退 curl。CI 的 lint-and-test / quality job 都通过 requirements-dev.txt
安装 httpx，因此本文件在 CI 中会真正执行 httpx 分支；没有 httpx 的最小
运行环境自动跳过。

覆盖点：
- POST 表单登录：httpx 客户端路径、表单编码、URL；
- GET 查询：Bearer token 走 Authorization 头，不落 URL；
- 非 2xx 响应仍返回失败（与 curl 回退路径的 ``_split_http_code`` 契约一致）；
- httpx 抛异常时回退 curl（fail-open 到既有后端，不中断巡检）。
"""

import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:
    import httpx
except ImportError:  # pragma: no cover - 未安装 httpx 的环境跳过本文件
    httpx = None

from modules.monitor.check_nacos import check_nacos as nacos


@unittest.skipIf(httpx is None, "未安装 httpx，跳过 httpx 后端测试")
class HttpxBackendTest(unittest.TestCase):
    """用 httpx.MockTransport 替换真实网络，验证请求构造与返回值。"""

    def setUp(self):
        self.requests = []
        self.response = httpx.Response(200, json={"accessToken": "tok"})
        self.error = None
        self.client = httpx.Client(transport=httpx.MockTransport(self._handle))
        self.addCleanup(self.client.close)
        patcher = mock.patch.object(nacos, "_get_http_client", return_value=self.client)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _handle(self, request):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return self.response

    def test_post_form_uses_httpx_client(self):
        ok, body = nacos._http_post_form(
            "http://nacos:8848/nacos/v1/auth/users/login",
            {"username": "nacos", "password": "p@ss&word"},
        )

        self.assertTrue(ok)
        self.assertIn("accessToken", body)
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(str(request.url), "http://nacos:8848/nacos/v1/auth/users/login")
        self.assertEqual(request.headers["content-type"], "application/x-www-form-urlencoded")
        # 口令含 & 时必须被表单编码，不能拼成第二个参数
        self.assertEqual(request.content, b"username=nacos&password=p%40ss%26word")

    def test_get_json_sends_bearer_token_header(self):
        ok, body = nacos._http_get_json("http://nacos:8848/api/instances", "secret-token")

        self.assertTrue(ok)
        self.assertEqual(body, '{"accessToken":"tok"}')
        request = self.requests[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.headers["authorization"], "Bearer secret-token")
        # token 不能出现在 URL（避免落访问日志）
        self.assertNotIn("secret-token", str(request.url))

    def test_non_2xx_response_is_failure(self):
        self.response = httpx.Response(401, text="unauthorized")

        ok, body = nacos._http_get_json("http://nacos:8848/api/instances", "bad-token")

        self.assertFalse(ok)
        self.assertEqual(body, "unauthorized")

    def test_httpx_exception_falls_back_to_curl(self):
        self.error = httpx.ConnectError("boom")
        with (
            mock.patch.object(nacos, "safe_print"),
            mock.patch.object(nacos, "_curl_post_form", return_value=(True, "curl-body")) as curl,
        ):
            ok, body = nacos._http_post_form("http://nacos:8848/login", {"username": "u"})

        self.assertTrue(ok)
        self.assertEqual(body, "curl-body")
        curl.assert_called_once_with("http://nacos:8848/login", {"username": "u"}, 30)

    def test_login_uses_httpx_and_returns_token(self):
        with (
            mock.patch.object(nacos, "_nacos_scheme", return_value="http"),
            mock.patch.object(nacos, "_nacos_user", return_value="nacos"),
            mock.patch.object(nacos, "_nacos_pass", return_value="pass"),
            mock.patch.object(nacos, "_nacos_port", return_value=8848),
        ):
            token, addr = nacos._login_nacos(["10.0.0.1"])

        self.assertEqual(token, "tok")
        self.assertEqual(addr, "10.0.0.1:8848")
        self.assertEqual(self.requests[0].content, b"username=nacos&password=pass")

    def test_close_http_client_releases_shared_client(self):
        self.addCleanup(setattr, nacos, "_http_client", None)
        nacos._http_client = self.client

        nacos.close_http_client()

        self.assertIsNone(nacos._http_client)


if __name__ == "__main__":
    unittest.main()
