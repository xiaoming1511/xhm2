# -*- coding: utf-8 -*-
"""clean / archive 真实链路 smoke：走 ``xhm remote`` 入口 → builder/guard → playbook。

与 ``tests/test_remote_clean_archive_playbook.py`` 的分工：

- 那份回归测试直接 ``ansible-playbook -e '{...}'``，验证 playbook 自身的
  Jinja/Ansible 表达式（例如 ``select('length')``、``delegate_to`` 渲染顺序）；
- 本文件走项目真实入口 ``xhm.remote_cmd.run()``，覆盖 ``common/remote_ops``
  的 builder、``_normalize_targets``、clean/archive guard 与 playbook 的契约：
  builder 产出的 extra vars 键名、guard 往 extra_vars 里写的 ``confirm``、
  ``--yes`` 剥离、k=v 额外变量解析、目标名归一化，再到真实 ``ansible-playbook``。

每个用例都断言**副作用**（文件是否被删/保留、压缩包是否落地且大小非 0、
传输出现在目标目录、被拒绝时源与目标都未动），而不是只看退出码或文案——
契约错位往往表现为 "rc=0 但零文件" 的静默空跑（见
``tests/smoke/test_remote_copy_smoke.py`` 的血泪记录）。

沿用 ``tests/smoke`` 的约定：``@h.smoke_only``（需要 ``XHM_SMOKE=1``），
本机没有 ansible-playbook 时自动跳过；``remote_archive.yml`` 依赖
``community.general`` 集合（``archive`` 模块），CI smoke job 已安装。
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
import uuid
from contextlib import ExitStack
from unittest import mock

import yaml

from common import ansible_ops

from . import smoke_helpers as h

#: 压缩包源内容：断言归档里确实是这份数据。
_PAYLOAD = "xhm-clean-archive-smoke-payload"


@h.smoke_only
class RemoteCleanArchiveSmokeTest(unittest.TestCase):
    """真实 ``xhm remote clean`` / ``xhm remote archive`` 链路。"""

    @classmethod
    def setUpClass(cls):
        exe = ansible_ops.get_ansible_bin("playbook")
        if not ansible_ops.is_executable(exe):
            raise unittest.SkipTest(
                "未找到 ansible-playbook（{}），跳过 clean/archive 真实链路 smoke".format(exe)
            )

    def setUp(self):
        self._stack = ExitStack()
        self.addCleanup(self._stack.close)
        # clean 白名单只含 /tmp、/projects、/app、/data、/opt/app、/home 等；
        # macOS 默认临时目录 /var/folders/... 不在白名单，必须显式落在 /tmp。
        self.tmpdir = tempfile.mkdtemp(prefix="xhm_clean_archive_smoke_", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmpdir, True)
        # 每台测试主机用唯一名字，中转目录 /tmp/xhm_archive_transfer/<hostname>/
        # 互不干扰，并在用例结束时兜底清理。
        suffix = uuid.uuid4().hex[:10]
        self.target_host = "xhm_smoke_ca_{}_a".format(suffix)
        self.peer_host = "xhm_smoke_ca_{}_b".format(suffix)
        self.group_name = "xhm_smoke_ca_{}_grp".format(suffix)
        self.extra_hosts = ["xhm_smoke_ca_{}_e{}".format(suffix, i) for i in range(1, 4)]
        all_hosts = [self.target_host, self.peer_host, *self.extra_hosts]
        for host in all_hosts:
            self.addCleanup(shutil.rmtree, "/tmp/xhm_archive_transfer/{}".format(host), True)

        # 清单必须是 all.children.<组>.hosts 形状：load_inventory_file 只解析
        # all.children（顶层 all.hosts 会解析成 0 个组）；主机必须带
        # ansible_connection=local，否则 playbook 会走 ssh 连真实地址。
        self.inventory = os.path.join(self.tmpdir, "hosts.yml")
        host_vars = {
            host: {
                "ansible_connection": "local",
                "ansible_python_interpreter": sys.executable,
            }
            for host in all_hosts
        }
        with open(self.inventory, "w", encoding="utf-8") as handle:
            yaml.safe_dump(
                {"all": {"children": {self.group_name: {"hosts": host_vars}}}},
                handle,
                sort_keys=False,
            )

        # _run_playbook 会读 framework.yaml 派生的真实清单；这里改为临时清单，
        # 保证 5 台 local 主机可解析且不触碰真实主机。
        self._stack.enter_context(
            mock.patch.object(ansible_ops, "get_inventory_file", return_value=self.inventory)
        )
        # guard 读的是 inventory_utils.ANSIBLE_INVENTORY_FILE（不是
        # ansible_ops.get_inventory_file）；两处都要指向临时清单并清掉 raw
        # 缓存，否则 guard 会去读仓库里的真实 hosts.yml，临时主机名会被判为
        # 解析不出而 fail-closed 拒绝。
        from common import inventory_utils

        self._stack.enter_context(
            mock.patch.object(inventory_utils, "ANSIBLE_INVENTORY_FILE", self.inventory)
        )
        self._stack.enter_context(mock.patch.object(inventory_utils, "_raw_inventory_cache", None))
        # 审计不应写进运行者的真实 ~/.xhm：重定向到临时目录，保持 smoke 隔离。
        self._stack.enter_context(
            mock.patch("common.audit.audit_dir", return_value=os.path.join(self.tmpdir, "audit"))
        )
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

    def _make_file(self, relative, content=_PAYLOAD):
        path = os.path.join(self.tmpdir, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    def _assert_archive(self, dest, member_suffix="a.txt"):
        """压缩包真实存在、非空，且包含预期成员。"""
        self.assertTrue(os.path.isfile(dest), "压缩包不存在: {}".format(dest))
        self.assertGreater(os.path.getsize(dest), 0, "压缩包为空: {}".format(dest))
        with tarfile.open(dest, "r:gz") as archive:
            names = archive.getnames()
        self.assertTrue(
            any(name.endswith(member_suffix) for name in names),
            "压缩包里没有 {}: {}".format(member_suffix, names),
        )

    # --- clean ------------------------------------------------------------
    def test_clean_single_path_removes_only_target(self):
        target = self._make_file("single/target.txt")
        neighbor = self._make_file("single/keep.txt")
        rc, output = self._run(["clean", "--yes", self.target_host, target])
        self.assertEqual(rc, 0, output[-2000:])
        self.assertFalse(os.path.exists(target), "目标文件未被删除")
        self.assertTrue(os.path.exists(neighbor), "旁边的文件被误删")

    def test_clean_multi_paths_removes_all_listed(self):
        first = self._make_file("multi/a.txt")
        second = self._make_file("multi/b.txt")
        neighbor = self._make_file("multi/keep.txt")
        rc, output = self._run(["clean", "--yes", self.target_host, "{},{}".format(first, second)])
        self.assertEqual(rc, 0, output[-2000:])
        self.assertFalse(os.path.exists(first), "第一个文件未被删除")
        self.assertFalse(os.path.exists(second), "第二个文件未被删除")
        self.assertTrue(os.path.exists(neighbor), "未列出的文件被误删")

    def test_clean_glob_removes_matches_and_keeps_others(self):
        matched_a = self._make_file("glob/a.tmp")
        matched_b = self._make_file("glob/b.tmp")
        kept = self._make_file("glob/keep.txt")
        rc, output = self._run(
            ["clean", "--yes", self.target_host, os.path.join(self.tmpdir, "glob", "*.tmp")]
        )
        self.assertEqual(rc, 0, output[-2000:])
        self.assertFalse(os.path.exists(matched_a), "匹配的 a.tmp 未被删除")
        self.assertFalse(os.path.exists(matched_b), "匹配的 b.tmp 未被删除")
        self.assertTrue(os.path.exists(kept), "不匹配的 keep.txt 被误删")

    def test_clean_dir_with_pattern_removes_matches_and_keeps_others(self):
        matched = self._make_file("dir/a.tmp")
        kept = self._make_file("dir/keep.txt")
        rc, output = self._run(
            [
                "clean",
                "--yes",
                self.target_host,
                "clean_dir={}".format(os.path.join(self.tmpdir, "dir")),
                "clean_pattern=*.tmp",
            ]
        )
        self.assertEqual(rc, 0, output[-2000:])
        self.assertFalse(os.path.exists(matched), "目录模式下匹配的 a.tmp 未被删除")
        self.assertTrue(os.path.exists(kept), "目录模式下不匹配的 keep.txt 被误删")

    def test_clean_empty_entry_rejected_without_deleting(self):
        first = self._make_file("empty/a.txt")
        second = self._make_file("empty/b.txt")
        for clean_path in ("{},,{}".format(first, second), "{}, ".format(first)):
            rc, output = self._run(["clean", "--yes", self.target_host, clean_path])
            self.assertNotEqual(rc, 0, (clean_path, output[-2000:]))
            self.assertIn("存在空条目", output, clean_path)
            self.assertTrue(
                os.path.exists(first), "被拒绝的清理仍删除了 a.txt: {}".format(clean_path)
            )
            self.assertTrue(
                os.path.exists(second), "被拒绝的清理仍删除了 b.txt: {}".format(clean_path)
            )

    def test_clean_exclusion_target_over_limit_rejected_without_deleting(self):
        """``!<host>`` 是「全集 − 1」= 4 台：limit=2 必须被 guard 拒绝，文件保留。

        旧实现把 ``!host`` 当选中 host 计数（1 台），guard 放行后 Ansible
        实际在其余 4 台上删除文件（rc=0、文件消失）。
        """
        target = self._make_file("exclusion/target.txt")
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "2"}):
            rc, output = self._run(["clean", "--yes", "!{}".format(self.target_host), target])
        self.assertEqual(rc, 2, output[-2000:])
        self.assertIn("4 台主机", output)
        self.assertIn("上限 2", output)
        self.assertTrue(os.path.exists(target), "被拒绝的 clean 仍删除了文件")

    def test_clean_exclusion_target_within_limit_executes_on_other_hosts(self):
        """limit=4 时 ``!<host>`` 放行并在其余 4 台上执行（被排除主机不执行）。"""
        target = self._make_file("exclusion_ok/target.txt")
        with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "4"}):
            rc, output = self._run(["clean", "--yes", "!{}".format(self.target_host), target])
        self.assertEqual(rc, 0, output[-2000:])
        self.assertFalse(os.path.exists(target), "放行的 clean 未删除目标文件")
        # 前置校验 play（hosts: all:localhost、run_once）会在首台主机上执行
        # 校验任务并进入 PLAY RECAP，因此被排除主机在 recap 中并非完全不出现；
        # 但它只能有前置校验任务的 ok 计数，不能像其他主机那样叠加主动作 play
        # 的任务计数。
        recap = output.split("PLAY RECAP", 1)[-1]

        def _ok_count(host):
            line = next(
                item for item in recap.splitlines() if item.strip().startswith("{} ".format(host))
            )
            return int(line.split("ok=", 1)[1].split()[0])

        target_ok = _ok_count(self.target_host)
        self.assertGreater(target_ok, 0, output[-2000:])
        for host in [self.peer_host, *self.extra_hosts]:
            self.assertGreater(_ok_count(host), target_ok, output[-2000:])

    def test_clean_unknown_token_rejected_without_deleting(self):
        """拼错的 token（``<组>,typo`` / ``!typo``）必须 fail-closed，不能警告后继续。"""
        for target in ("{},typo".format(self.group_name), "!typo"):
            with self.subTest(target=target):
                path = self._make_file("unknown/{}.txt".format(uuid.uuid4().hex[:8]))
                with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "2"}):
                    rc, output = self._run(["clean", "--yes", target, path])
                self.assertEqual(rc, 2, (target, output[-2000:]))
                self.assertIn("无法在清单中解析", output, target)
                self.assertTrue(os.path.exists(path), "被拒绝的 clean 仍删除了文件")

    def test_clean_embedded_operator_target_rejected_without_deleting(self):
        """段内 ``&``/``!`` 是字面主机模式，解析不到必须 rc=2 且保留文件。

        ``!<host>&<host>`` 与 ``!all&all`` 在 Ansible 里各是一个 pattern
        （首字符 ``!`` 排除、主体字面匹配不到 → 实际回退全部主机）；旧实现
        把它们误算成 1 或 0 台放行，max_targets=2 下仍会在 5 台上删除文件。
        """
        for target in (
            "!{}&{}".format(self.target_host, self.peer_host),
            "!all&all",
        ):
            with self.subTest(target=target):
                path = self._make_file("embedded_op/{}.txt".format(uuid.uuid4().hex[:8]))
                with mock.patch.dict(os.environ, {"XHM_REMOTE_MAX_TARGETS": "2"}):
                    rc, output = self._run(["clean", "--yes", target, path])
                self.assertEqual(rc, 2, (target, output[-2000:]))
                self.assertIn("无法在清单中解析", output, target)
                self.assertTrue(os.path.exists(path), "被拒绝的 clean 仍删除了文件")

    # --- archive ----------------------------------------------------------
    def test_archive_default_usage_creates_archive_and_keeps_source(self):
        src_dir = os.path.join(self.tmpdir, "arch_src")
        self._make_file("arch_src/a.txt")
        dest = os.path.join(self.tmpdir, "arch_out.tar.gz")
        rc, output = self._run(["archive", self.target_host, src_dir, dest])
        self.assertEqual(rc, 0, output[-2000:])
        self._assert_archive(dest)
        self.assertTrue(os.path.isdir(src_dir), "remove_source 默认 false，源目录不应被删除")
        self.assertTrue(os.path.isfile(os.path.join(src_dir, "a.txt")), "源文件不应被删除")

    def test_archive_remove_source_deletes_source_after_archiving(self):
        src_dir = os.path.join(self.tmpdir, "remove_src")
        self._make_file("remove_src/a.txt")
        dest = os.path.join(self.tmpdir, "remove_out.tar.gz")
        rc, output = self._run(
            [
                "archive",
                "--yes",
                self.target_host,
                src_dir,
                dest,
                "remove_source=true",
                "confirm=true",
            ]
        )
        self.assertEqual(rc, 0, output[-2000:])
        self._assert_archive(dest)
        self.assertFalse(os.path.exists(src_dir), "remove_source=true 后源目录仍存在")

    def test_archive_transfer_to_lands_archive_on_peer(self):
        src_dir = os.path.join(self.tmpdir, "transfer_src")
        self._make_file("transfer_src/a.txt")
        dest = os.path.join(self.tmpdir, "transfer_out.tar.gz")
        peer_dir = os.path.join(self.tmpdir, "received")
        os.makedirs(peer_dir)
        rc, output = self._run(
            [
                "archive",
                self.target_host,
                src_dir,
                dest,
                "transfer_to={}".format(self.peer_host),
                "transfer_dest={}/".format(peer_dir),
            ]
        )
        self.assertEqual(rc, 0, output[-2000:])
        self._assert_archive(dest)
        landed = os.path.join(peer_dir, os.path.basename(dest))
        self._assert_archive(landed)
        self.assertTrue(os.path.isdir(src_dir), "未要求 remove_source 时源目录不应被删除")

    def test_archive_transfer_to_system_or_sensitive_source_rejected(self):
        """带 transfer_to 时 fetch 读不到的系统/敏感路径也不能被 archive 打包推到对端。"""
        peer_dir = os.path.join(self.tmpdir, "rejected_received")
        os.makedirs(peer_dir, exist_ok=True)
        sensitive_ssh = os.path.join(self.tmpdir, "sensitive", ".ssh")
        os.makedirs(sensitive_ssh, exist_ok=True)
        self._make_file("sensitive/.ssh/id_rsa", "fake-key")
        dest = os.path.join(self.tmpdir, "rejected_out.tar.gz")
        for src in ("/etc/hosts", sensitive_ssh):
            with self.subTest(src=src):
                rc, output = self._run(
                    [
                        "archive",
                        self.target_host,
                        src,
                        dest,
                        "transfer_to={}".format(self.peer_host),
                        "transfer_dest={}/".format(peer_dir),
                    ]
                )
                self.assertEqual(rc, 2, (src, output[-2000:]))
                self.assertIn("transfer_to", output)
                self.assertIn("fetch", output)
                self.assertFalse(os.path.exists(dest), "被拒绝的 archive 仍创建了压缩包")
                self.assertFalse(
                    os.path.exists(os.path.join(peer_dir, os.path.basename(dest))),
                    "被拒绝的 archive 仍把压缩包传到对端",
                )

    def test_archive_without_transfer_to_still_allows_system_source(self):
        """不带 transfer_to 的纯本机打包仍允许系统文件（既有用法不能被一刀切拒掉）。"""
        dest = os.path.join(self.tmpdir, "local_system_out.tar.gz")
        rc, output = self._run(["archive", self.target_host, "/etc/passwd", dest])
        self.assertEqual(rc, 0, output[-2000:])
        self.assertTrue(os.path.isfile(dest), "不带 transfer_to 的 /etc/passwd 本机归档被误拒")

    def test_archive_empty_transfer_to_rejected_without_creating_archive(self):
        src_dir = os.path.join(self.tmpdir, "empty_transfer_src")
        self._make_file("empty_transfer_src/a.txt")
        dest = os.path.join(self.tmpdir, "empty_transfer_out.tar.gz")
        rc, output = self._run(["archive", self.target_host, src_dir, dest, "transfer_to="])
        self.assertNotEqual(rc, 0, output[-2000:])
        self.assertIn("传输参数校验", output)
        self.assertIn("transfer_to 不能为空", output)
        self.assertFalse(os.path.exists(dest), "transfer_to 为空仍创建了压缩包")
        self.assertTrue(os.path.isdir(src_dir), "被拒绝的 archive 不应删除源目录")


if __name__ == "__main__":
    unittest.main(verbosity=2)
