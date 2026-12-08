# -*- coding: utf-8 -*-
"""SSH / SCP 真实链路 smoke：项目封装 → 本机 sshd。

覆盖：

- ``common.ssh_utils.run_remote_command`` 的 stdout 与退出码语义；
- ``common.ssh_utils.run_scp_command`` 上传真实文件，再用 ``run_remote_command``
  读回内容并比对。

连接参数来自 ``XHM_SMOKE_SSH_*``：smoke 会在真实 ``~/.ssh/config`` 顶部临时插入
一个只匹配目标主机的 Host 块（退出时恢复原文件），ControlPath 则放在临时 HOME。
不访问外部主机。
"""

from __future__ import annotations

import contextlib
import os
import shlex
import tempfile
import unittest
from contextlib import ExitStack

from common.ssh_utils import run_remote_command, run_scp_command

from . import smoke_helpers as h


@h.smoke_only
class SshSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._stack = ExitStack()
        cls.addClassCleanup(cls._stack.close)
        # ControlPath 放临时 HOME，避免在真实 ~/.ssh 留下 socket；
        # 连接参数（Port/IdentityFile）由临时插入的 ~/.ssh/config 块提供。
        cls._home = cls._stack.enter_context(h.isolated_home())
        h.activate_home(cls._stack, cls._home)
        cls._stack.enter_context(h.ssh_config_block())
        h.wait_until(h.ssh_ready, timeout=60, description="本机 sshd 可登录")

    def test_run_remote_command_stdout_and_exit_code(self):
        ok, out = run_remote_command(h.SSH_HOST, "echo xhm_smoke_ssh", user=h.SSH_USER, timeout=30)
        self.assertTrue(ok, out)
        self.assertEqual(out.strip(), "xhm_smoke_ssh")

        ok, _out = run_remote_command(h.SSH_HOST, "exit 7", user=h.SSH_USER, timeout=30)
        self.assertFalse(ok)

    def test_scp_upload_and_read_back(self):
        remote_path = "/tmp/{}.txt".format(h.unique_name("xhm_smoke_scp_"))
        self.addCleanup(self._remove_remote, remote_path)
        content = "xhm smoke scp {}".format(h.unique_name("payload-"))
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as handle:
            handle.write(content + "\n")
            local_path = handle.name
        self.addCleanup(self._remove_local, local_path)

        ok, out, err = run_scp_command(
            local_path, remote_path, host=h.SSH_HOST, user=h.SSH_USER, timeout=30
        )
        self.assertTrue(ok, err or out)

        ok, out = run_remote_command(
            h.SSH_HOST, "cat {}".format(shlex.quote(remote_path)), user=h.SSH_USER, timeout=30
        )
        self.assertTrue(ok, out)
        self.assertEqual(out, content)

    @staticmethod
    def _remove_local(path):
        with contextlib.suppress(OSError):
            os.remove(path)

    @staticmethod
    def _remove_remote(path):
        with contextlib.suppress(Exception):
            run_remote_command(
                h.SSH_HOST, "rm -f {}".format(shlex.quote(path)), user=h.SSH_USER, timeout=30
            )
