# -*- coding: utf-8 -*-
"""真实 ansible-playbook 的远程传输 smoke：四种形态必须真的落地文件。

覆盖 ``xhm remote copy`` / ``xhm remote fetch`` 文档里的四种形态：

1. ``copy local <src> localhost <dest>``   控制机 → 远端（用 localhost 当远端）
2. ``copy localhost <src> local <dest>``   远端 → 控制机
3. ``copy localhost <src> localhost <dest>`` 远端 → 远端
4. ``fetch localhost <src> <dest>``        远端 → 控制机

为什么不只断言 extra vars：2026-12 的回归里 builder 只产出 ``src_host`` /
``dest_host``，而 ``remote_copy.yml`` 用 ``src == 'local'`` / ``dest == 'local'``
判定控制机侧。结果模式一 ``exit 0 但零文件``（清单里没有名为 ``local`` 的主机、
Ansible 只警告不报错）、模式二去 ssh 一个叫 ``local`` 的主机、fetch 因
``delegate_to: "{{ dest_host }}"`` 缺键直接 fatal。extra vars 形状断言全部
“正确”却抓不到这些，必须让真实 ansible-playbook 跑完并检查目标目录内容。

沿用 ``tests/smoke`` 的约定：``@h.smoke_only``（需要 ``XHM_SMOKE=1``），
本机没有 ansible-playbook 时自动跳过。
"""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from contextlib import ExitStack
from unittest import mock

from common import ansible_ops

from . import smoke_helpers as h

#: 源文件内容：断言目标端到的是同一份内容，而不只是同名文件。
_PAYLOAD = "xhm-remote-copy-local-modes-payload"

#: 远端主机用 localhost：它是 Ansible 的隐式主机（local 连接），不触网，
#: 但又走真实的 ``hosts:`` / ``delegate_to:`` 主机名解析路径。
_REMOTE = "localhost"


@h.smoke_only
class RemoteCopyLocalModesSmokeTest(unittest.TestCase):
    """真实 playbook 执行四种传输形态。"""

    @classmethod
    def setUpClass(cls):
        exe = ansible_ops.get_ansible_bin("playbook")
        if not ansible_ops.is_executable(exe):
            raise unittest.SkipTest("未找到 ansible-playbook（{}），跳过真实传输 smoke".format(exe))

    def setUp(self):
        self._stack = ExitStack()
        self.addCleanup(self._stack.close)
        self.tmpdir = self._stack.enter_context(
            tempfile.TemporaryDirectory(prefix="xhm_copy_smoke_")
        )
        self.src = os.path.join(self.tmpdir, "app.jar")
        with open(self.src, "w", encoding="utf-8") as handle:
            handle.write(_PAYLOAD)
        # 审计不应写进运行者的真实 ~/.xhm：重定向到临时目录，保持 smoke 隔离。
        self._stack.enter_context(
            mock.patch("common.audit.audit_dir", return_value=os.path.join(self.tmpdir, "audit"))
        )
        # 隐式 localhost 在显式 -i 下仍然可用，但 Ansible 会提示一条 warning；
        # 关闭提示不影响行为。
        self._stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "ANSIBLE_LOCALHOST_WARNING": "False",
                    "ANSIBLE_INVENTORY_UNPARSED_WARNING": "False",
                },
            )
        )

    def _run(self, argv):
        import xhm.remote_cmd as remote_cmd

        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = remote_cmd.run(list(argv))
        return rc, stdout.getvalue() + stderr.getvalue()

    def _dest(self, name):
        return os.path.join(self.tmpdir, name)

    def _assert_transferred(self, rc, output, dest):
        """断言 rc=0 且目标目录树下真的出现了内容一致的源文件。"""
        self.assertEqual(rc, 0, "传输退出码非 0：\n{}".format(output))
        root = self._dest(dest)
        self.assertTrue(
            os.path.isdir(root),
            "rc=0 但目标目录 {} 不存在（静默空跑）：\n{}".format(root, output),
        )
        found = [
            os.path.join(dirpath, name)
            for dirpath, _dirnames, filenames in os.walk(root)
            for name in filenames
        ]
        self.assertTrue(
            found,
            "rc=0 但目标目录 {} 下没有任何文件——正是模式一/二的静默空跑症状：\n{}".format(
                root, output
            ),
        )
        self.assertIn(
            "app.jar",
            [os.path.basename(path) for path in found],
            "目标目录下没有 app.jar：{}".format(found),
        )
        with open(
            next(path for path in found if os.path.basename(path) == "app.jar"),
            encoding="utf-8",
        ) as handle:
            self.assertEqual(handle.read(), _PAYLOAD, "目标文件内容与源文件不一致")

    def test_copy_mode1_control_to_remote_is_not_a_silent_noop(self):
        """模式一回归：``local`` 源必须真的把文件送达远端目录。

        修复前这里 rc=0、目标目录不存在/为空——Ansible 因为清单里没有
        ``local`` 组只打 warning，退出码仍是 0。
        """
        rc, output = self._run(["copy", "local", self.src, _REMOTE, self._dest("mode1")])
        self._assert_transferred(rc, output, "mode1")

    def test_copy_mode2_remote_to_control(self):
        rc, output = self._run(["copy", _REMOTE, self.src, "local", self._dest("mode2")])
        self._assert_transferred(rc, output, "mode2")

    def test_copy_mode3_remote_to_remote(self):
        rc, output = self._run(["copy", _REMOTE, self.src, _REMOTE, self._dest("mode3")])
        self._assert_transferred(rc, output, "mode3")

    def test_fetch_remote_to_control(self):
        rc, output = self._run(["fetch", _REMOTE, self.src, self._dest("fetch")])
        self._assert_transferred(rc, output, "fetch")


if __name__ == "__main__":
    unittest.main(verbosity=2)
