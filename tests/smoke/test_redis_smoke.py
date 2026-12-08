# -*- coding: utf-8 -*-
"""Redis 真实链路 smoke：本机 sshd → redis-cli → 真实 Redis 容器。

覆盖：

1. ``del_redis._remote_redis``：项目构造的远端 redis 命令经 SSH 执行；
2. ``del_redis._process_single_node``：PING → GET → DEL → 等待应用重载的完整流程。

``_process_single_node`` 在 DEL 后会轮询等待应用把值重新写回缓存（这是生产
语义）。smoke 用一个后台线程模拟应用重载，从而验证真实 DEL 发生过、且函数
能观察到重载；测试结束再删除键并断言键确实不存在。
"""

from __future__ import annotations

import threading
import unittest
from contextlib import ExitStack, suppress
from unittest import mock

from modules.tools import config as tools_config
from modules.tools import del_redis

from . import smoke_helpers as h


class _RedisOverSshBase(unittest.TestCase):
    """共享：临时 SSH config 块 + 临时 HOME（ControlPath）+ 服务就绪检查。"""

    redis_extra = []

    @classmethod
    def setUpClass(cls):
        cls._stack = ExitStack()
        cls.addClassCleanup(cls._stack.close)
        cls._home = cls._stack.enter_context(h.isolated_home())
        h.activate_home(cls._stack, cls._home)
        cls._stack.enter_context(h.ssh_config_block())
        cls._user = mock.patch.object(del_redis, "DEFAULT_REMOTE_USER", h.SSH_USER)
        cls._user.start()
        cls.addClassCleanup(cls._user.stop)
        h.wait_until(lambda: h.redis_cli("PING") == "PONG", timeout=60, description="Redis PING")
        h.wait_until(h.ssh_ready, timeout=60, description="本机 sshd 可登录")
        cls.redis_extra = ["-h", h.REDIS_HOST, "-p", str(h.REDIS_PORT)]

    @classmethod
    def _remote(cls, args, show_identity=False, timeout=20):
        return del_redis._remote_redis(
            h.REDIS_HOST,
            "redis-cli",
            cls.redis_extra,
            args,
            show_identity=show_identity,
            timeout=timeout,
        )


@h.smoke_only
class RedisOverSshSmokeTest(_RedisOverSshBase):
    """真实 ``redis-cli`` 经本机 sshd 执行 SET/GET/DEL。"""

    def test_remote_redis_get_and_del(self):
        key = h.unique_name("XHM:SMOKE:")
        self.addCleanup(h.redis_cli, "DEL", key)
        h.redis_cli("SET", key, "value-over-ssh")

        ok, out = self._remote(["GET", key])
        self.assertTrue(ok, out)
        _identity, body, rc = del_redis._parse_probe(out)
        self.assertEqual(rc, 0)
        self.assertEqual(del_redis._reply_text(body), "value-over-ssh")

        ok, out = self._remote(["DEL", key])
        self.assertTrue(ok, out)
        _identity, body, rc = del_redis._parse_probe(out)
        self.assertEqual(rc, 0)
        self.assertEqual(del_redis._parse_del_count(del_redis._reply_text(body)), 1)
        self.assertEqual(h.redis_cli("EXISTS", key), "0")

    def test_remote_redis_ping_identity(self):
        ok, out = self._remote(["PING"], show_identity=True)
        self.assertTrue(ok, out)
        identity, body, rc = del_redis._parse_probe(out)
        self.assertIn("HOST=", identity)
        self.assertIn("USER=", identity)
        self.assertEqual(rc, 0)
        self.assertEqual(del_redis._reply_text(body).upper(), "PONG")


@h.smoke_only
class RedisProcessSingleNodeSmokeTest(_RedisOverSshBase):
    """``_process_single_node`` 的完整删除 + 重载等待流程。"""

    def test_process_single_node_deletes_and_sees_reload(self):
        cache_key = h.unique_name("key_")
        full_key = "XHM:SMOKE:" + cache_key
        self.addCleanup(h.redis_cli, "DEL", full_key)
        h.redis_cli("SET", full_key, "before-delete")

        # 模拟应用在 DEL 后把参数重新加载回缓存。
        stop = threading.Event()

        def repopulate():
            while not stop.is_set():
                with suppress(Exception):
                    h.redis_cli("SET", full_key, "reloaded")
                stop.wait(0.05)

        worker = threading.Thread(target=repopulate, daemon=True)
        worker.start()
        self.addCleanup(stop.set)
        self.addCleanup(worker.join, 5)

        overrides = {
            "IP_MAP": {"1": h.REDIS_HOST},
            "IP_LABELS": {"1": "smoke"},
            "KEY_PREFIX": "XHM:SMOKE:",
            "RELOAD_WAIT_SEC": 0.2,
            "RELOAD_MAX_RETRIES": 25,
        }

        def fake_config_attr(name):
            if name in overrides:
                return overrides[name]
            raise AttributeError(name)

        with mock.patch.object(tools_config, "__getattr__", fake_config_attr):
            ok = del_redis._process_single_node(
                "1",
                0,
                1,
                cache_key,
                "redis-cli",
                self.redis_extra,
                output=[],
            )

        self.assertTrue(ok)
        stop.set()
        worker.join(5)
        h.redis_cli("DEL", full_key)
        self.assertEqual(h.redis_cli("EXISTS", full_key), "0")
