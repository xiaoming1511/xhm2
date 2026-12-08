# -*- coding: utf-8 -*-
"""真实 Nacos 兼容性 smoke：项目代码 ↔ 真实 Nacos 2.x（v1 API + 鉴权）。

与 ``test_nacos_contract_smoke.py`` 的分工：

- 契约 smoke 用本地假服务锁定**请求格式**（双后端、错误分支），每个 PR 都跑；
- 本文件连**真实 Nacos 容器**，验证 v1 登录/实例注册/实例查询在真实版本与
  真实鉴权协议下的行为，只在 ``.github/workflows/nacos-compat.yml`` 的
  手动/每夜 job 中运行。

默认跳过（未设置 ``XHM_REAL_NACOS=1``），因此不影响普通单测与现有 23 项
``XHM_SMOKE=1`` smoke。连接参数：

- ``XHM_REAL_NACOS_HOST`` / ``XHM_REAL_NACOS_PORT``：Nacos 地址（默认
  127.0.0.1:8848）；
- ``NACOS_USER`` / ``NACOS_PASS``：沿用项目配置注入方式；
- 分组/命名空间/协议/端口通过 patch ``check_nacos`` 的取值函数注入，
  不复制生产协议实现。

协议覆盖：

1. ``POST /nacos/v1/auth/users/login`` 登录拿 accessToken；
2. ``POST /nacos/v1/ns/instance`` 注册测试实例（``GROUP@@app``，
   token 按 Nacos v1 约定放在表单参数 ``accessToken``）；
3. 项目代码 ``_login_nacos`` / ``_query_app_instances`` / ``_compare_results``
   查询：存在的实例状态 1，不存在的实例状态 0；
4. 错误 token 与错误口令 → 查询失败状态 2 / 登录失败；
5. ``finally`` 中注销实例，避免污染共享的 Nacos 容器。
"""

from __future__ import annotations

import os
import unittest
from unittest import mock
from urllib.parse import urlencode

from modules.monitor.check_nacos import check_nacos as nacos

from . import smoke_helpers as h

try:
    import httpx
except ImportError:  # pragma: no cover - 最小运行环境未装 httpx 时走 curl 回退
    httpx = None


REAL_ENABLED = os.environ.get("XHM_REAL_NACOS") == "1"
REAL_REASON = (
    "真实 Nacos smoke 默认跳过；设置 XHM_REAL_NACOS=1、NACOS_USER/NACOS_PASS "
    "并启动 nacos/nacos-server:v2.3.2 后运行"
)
real_nacos_only = unittest.skipUnless(REAL_ENABLED, REAL_REASON)

HOST = h.env("XHM_REAL_NACOS_HOST", "127.0.0.1")
PORT = int(h.env("XHM_REAL_NACOS_PORT", "8848"))
GROUP = "xhm-smoke"
NAMESPACE = "public"

INSTANCE_PATH = "/nacos/v1/ns/instance"


@real_nacos_only
class NacosRealSmokeTest(unittest.TestCase):
    """真实 Nacos：登录、注册、查询、鉴权失败与清理。"""

    def setUp(self):
        self._patchers = []
        self.messages = []

        # 代理变量清空，避免本机代理劫持 127.0.0.1（与契约 smoke 一致）。
        env_patch = mock.patch.dict(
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
        env_patch.start()
        self._patchers.append(env_patch)

        if not nacos._nacos_pass():
            self.skipTest("未设置 NACOS_PASS，无法连接真实 Nacos")

        # 真实 httpx.Client 显式 trust_env=False，避免本机代理配置影响直连。
        if httpx is not None:
            self.client = httpx.Client(timeout=30, follow_redirects=True, trust_env=False)
            self.addCleanup(self.client.close)
            self._patch("_get_http_client", return_value=self.client)

        self._patch("_nacos_scheme", side_effect=lambda: "http")
        self._patch("_nacos_port", side_effect=lambda: PORT)
        self._patch("_get_nacos_group", side_effect=lambda: GROUP)
        self._patch("_nacos_namespace", side_effect=lambda: NAMESPACE)
        self._patch("safe_print", side_effect=self._record_message)

    def tearDown(self):
        for patcher in reversed(self._patchers):
            patcher.stop()

    def _patch(self, name, **kwargs):
        patcher = mock.patch.object(nacos, name, **kwargs)
        patcher.start()
        self._patchers.append(patcher)

    def _record_message(self, message):
        self.messages.append(str(message))

    def _base_url(self) -> str:
        return "http://{}:{}".format(HOST, nacos._nacos_port())

    def _service_name(self, app: str) -> str:
        return "{}@@{}".format(nacos._get_nacos_group(), app)

    def _register_instance(self, token: str, app: str, ip: str, port: int) -> tuple[bool, str]:
        """v1 注册实例；token 按真实协议放在表单参数 ``accessToken``。"""
        ok, out = nacos._http_post_form(
            "{}{}".format(self._base_url(), INSTANCE_PATH),
            {
                "serviceName": self._service_name(app),
                "ip": ip,
                "port": str(port),
                "namespaceId": nacos._nacos_namespace(),
                "accessToken": token,
            },
        )
        return ok, out

    def _deregister_instance(self, token: str, app: str, ip: str, port: int) -> tuple[bool, str]:
        """v1 注销实例（DELETE + accessToken 查询参数），用于 finally 清理。"""
        params = {
            "serviceName": self._service_name(app),
            "ip": ip,
            "port": str(port),
            "namespaceId": nacos._nacos_namespace(),
            "accessToken": token,
        }
        url = "{}{}".format(self._base_url(), INSTANCE_PATH)
        if nacos._httpx is not None:
            resp = nacos._get_http_client().delete(url, params=params, timeout=30)
            return resp.status_code < 400, resp.text
        # 未安装 httpx 时用 curl 完成清理，仍然是真实 HTTP 请求。
        ok, out, err = nacos.run_command(
            [
                "curl",
                "-s",
                "--max-time",
                "30",
                "-X",
                "DELETE",
                "{}?{}".format(url, urlencode(params)),
            ],
            timeout=30,
        )
        return ok, out if ok else err

    def _query_rows(self, token: str, expected_map: dict[str, list[str]]):
        addr = "{}:{}".format(HOST, nacos._nacos_port())
        app_results = nacos._query_app_instances(addr, token, expected_map)
        return nacos._compare_results(expected_map, app_results, "now")

    def _status(self, token: str, expected_map: dict[str, list[str]], app: str, ip: str) -> int:
        rows = self._query_rows(token, expected_map)
        for _time, row_app, row_ip, status in rows:
            if row_app == app and row_ip == ip:
                return status
        self.fail("未得到 {}/{} 的查询结果: {}".format(app, ip, rows))

    def test_login_register_query_and_auth_failures(self):
        app = "real-smoke-app"
        ip = "192.0.2.10"  # TEST-NET-1，仅作为 Nacos 里的实例地址，不发起连接
        port = 18080
        token = None
        registered = False

        try:
            # 1. 项目代码登录真实 Nacos
            token, addr = nacos._login_nacos([HOST])
            self.assertIsNotNone(
                token,
                "真实 Nacos 登录失败；消息: {}".format(self.messages),
            )
            self.assertEqual(addr, "{}:{}".format(HOST, PORT))

            # 2. 注册测试实例
            ok, out = self._register_instance(token, app, ip, port)
            self.assertTrue(ok, "注册实例失败: {}".format(out))
            self.assertIn("ok", out.lower())
            registered = True

            # 3. 查询：注册的实例状态 1（有界轮询等待注册可见）
            expected = {app: [ip]}
            h.wait_until(
                lambda: self._status(token, expected, app, ip) == 1,
                timeout=30,
                description="真实 Nacos 实例注册可见",
            )
            self.assertEqual(self._query_rows(token, expected), [("now", app, ip, 1)])

            # 3b. 同应用下不存在的实例状态 0（实例缺失，不是查询失败）
            missing = {app: ["192.0.2.99"]}
            self.assertEqual(self._query_rows(token, missing)[0][3], 0)

            # 4a. 错误 token：查询失败状态 2，不能误报为缩容（0）
            bad_token_rows = self._query_rows("invalid-real-smoke-token", expected)
            self.assertEqual(bad_token_rows[0][3], 2)

            # 4b. 错误口令：登录直接失败，且不会再发起实例查询
            with mock.patch.object(nacos, "_nacos_pass", return_value="wrong-password"):
                bad_token, bad_addr = nacos._login_nacos([HOST])
            self.assertIsNone(bad_token)
            self.assertIsNone(bad_addr)
        finally:
            # 5. 无论断言是否失败都注销测试实例；token 失效时重新登录再删。
            if registered:
                cleanup_token = token
                if not cleanup_token:
                    cleanup_token, _addr = nacos._login_nacos([HOST])
                if cleanup_token:
                    ok, out = self._deregister_instance(cleanup_token, app, ip, port)
                    if not ok:
                        self.messages.append("注销测试实例失败: {}".format(out))


@real_nacos_only
class NacosRealProtocolShapeTest(unittest.TestCase):
    """真实服务上的协议形状断言：确认假服务契约与真实 Nacos 一致。"""

    def setUp(self):
        self._patchers = []
        self.messages = []
        env_patch = mock.patch.dict(
            os.environ,
            {
                "http_proxy": "",
                "https_proxy": "",
                "all_proxy": "",
                "HTTP_PROXY": "",
                "HTTPS_PROXY": "",
                "ALL_PROXY": "",
            },
        )
        env_patch.start()
        self._patchers.append(env_patch)
        if not nacos._nacos_pass():
            self.skipTest("未设置 NACOS_PASS，无法连接真实 Nacos")
        self._patch("_nacos_scheme", side_effect=lambda: "http")
        self._patch("_nacos_port", side_effect=lambda: PORT)
        self._patch("_get_nacos_group", side_effect=lambda: GROUP)
        self._patch("_nacos_namespace", side_effect=lambda: NAMESPACE)
        self._patch("safe_print", side_effect=lambda message: self.messages.append(str(message)))

    def tearDown(self):
        for patcher in reversed(self._patchers):
            patcher.stop()

    def _patch(self, name, **kwargs):
        patcher = mock.patch.object(nacos, name, **kwargs)
        patcher.start()
        self._patchers.append(patcher)

    def test_login_returns_access_token_from_v1_endpoint(self):
        """登录响应必须带 accessToken，且不把 token 写进日志。"""
        token, addr = nacos._login_nacos([HOST])

        self.assertIsNotNone(token, "真实 Nacos 登录失败；消息: {}".format(self.messages))
        self.assertEqual(addr, "{}:{}".format(HOST, PORT))
        self.assertNotIn(token, "\n".join(self.messages))

    def test_unknown_app_returns_empty_list_not_failure(self):
        """未注册的应用返回空实例列表（状态 0），而不是查询失败（2）。"""
        token, _addr = nacos._login_nacos([HOST])
        self.assertIsNotNone(token, "真实 Nacos 登录失败；消息: {}".format(self.messages))
        rows = nacos._compare_results(
            {"any-app": ["192.0.2.1"]},
            nacos._query_app_instances(
                "{}:{}".format(HOST, nacos._nacos_port()),
                token,
                {"any-app": ["192.0.2.1"]},
            ),
            "now",
        )
        # 未注册的应用返回空实例列表（状态 0），而不是查询失败（2）。
        self.assertEqual(rows[0][3], 0)
