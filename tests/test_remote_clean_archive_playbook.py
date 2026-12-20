# -*- coding: utf-8 -*-
"""remote_clean.yml / remote_archive.yml 真实执行回归测试。

``--syntax-check`` 不执行任务，因此抓不到运行期的 Jinja/Ansible 表达式错误。
本文件用临时 inventory + ``ansible_connection=local`` 真实执行两个 playbook：

1. ``remote_clean.yml``：
   - 原写法 ``_clean_targets | select('length')`` 引用了不存在的 test
     （ansible-core 2.21.5 没有 length test），任何 ``xhm remote clean``
     调用都会在「拒绝空路径条目」任务必挂；改为 ``select``（过滤真值）后
     单路径 / 多路径 / 通配符 / 目录+模式四种正常用法都必须 rc=0 且文件
     确实被删除，空条目（``a,,b`` / 尾逗号）仍须 rc=2 并报「存在空条目」。
2. ``remote_archive.yml``：
   - 原写法 ``delegate_to: "{{ transfer_to }}"`` 在未传 ``transfer_to``
     （默认用法）时，Ansible 先渲染 delegate_to 再求值 when，直接报
     ``'transfer_to' is undefined``；``remove_source=true`` 时甚至发生在
     源已删除之后。修复后不带 ``transfer_to`` 必须 rc=0、压缩包生成、
     ``remove_source`` 正常删除源且 rc=0；带 ``transfer_to`` 的传输分支
     照旧成功；``transfer_to=""`` 仍被「传输参数校验」以 rc=2 拒绝。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

_PLAYBOOK_DIR = os.path.join(_ROOT, "ansible", "playbook")


def _ansible_playbook_bin():
    """定位与当前解释器同环境的 ansible-playbook（venv 未激活也能找到）。"""
    candidate = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return shutil.which("ansible-playbook")


ANSIBLE_PLAYBOOK = _ansible_playbook_bin()

_HOST = "xhm_pb_ca_target"
_PEER = "xhm_pb_ca_peer"


@unittest.skipUnless(ANSIBLE_PLAYBOOK, "ansible-playbook 不可用")
class RemoteCleanArchivePlaybookTest(unittest.TestCase):
    """真实执行 clean/archive playbook（临时 inventory + local 连接）。"""

    def setUp(self):
        # 必须落在 /tmp 下：remote_clean.yml 的 clean_allow_prefixes 白名单含
        # /tmp，而 macOS 默认临时目录 /var/folders/... 会被安全拦截。
        self.tmpdir = tempfile.mkdtemp(prefix="xhm_pb_clean_archive_", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmpdir, True)
        # playbook 固定把中转文件放到 /tmp/xhm_archive_transfer/<hostname>/，
        # 测试结束兜底清理（用专属主机名避免与其他用例互相干扰）。
        self.addCleanup(shutil.rmtree, f"/tmp/xhm_archive_transfer/{_HOST}", True)
        self.inventory = os.path.join(self.tmpdir, "hosts.ini")
        with open(self.inventory, "w", encoding="utf-8") as handle:
            handle.write(
                f"[all]\n{_HOST} ansible_connection=local\n{_PEER} ansible_connection=local\n"
            )

    def _run(self, playbook, extra):
        # 去掉 PYTHONWARNINGS：coverage job 把它设为 error，而 ansible 依赖
        # 自身会发 CryptographyDeprecationWarning，不能因此误判 playbook 失败。
        env = {key: value for key, value in os.environ.items() if key != "PYTHONWARNINGS"}
        cmd = [
            ANSIBLE_PLAYBOOK,
            "-i",
            self.inventory,
            os.path.join(_PLAYBOOK_DIR, playbook),
            "-e",
            json.dumps(extra, ensure_ascii=False),
        ]
        return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)

    def _make_file(self, relative, content="x"):
        path = os.path.join(self.tmpdir, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    # --- remote_clean.yml -------------------------------------------------
    def test_clean_single_path_succeeds_and_removes_file(self):
        target = self._make_file("single/target.txt")
        proc = self._run(
            "remote_clean.yml",
            {"target": _HOST, "clean_path": target, "confirm": "true"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertFalse(os.path.exists(target))
        self.assertIn("[完成]", proc.stdout)

    def test_clean_multi_paths_succeed_and_remove_files(self):
        first = self._make_file("multi/a.txt")
        second = self._make_file("multi/b.txt")
        proc = self._run(
            "remote_clean.yml",
            {"target": _HOST, "clean_path": f"{first},{second}", "confirm": "true"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertFalse(os.path.exists(first))
        self.assertFalse(os.path.exists(second))

    def test_clean_glob_path_succeeds_and_removes_matches(self):
        matched_a = self._make_file("glob/a.tmp")
        matched_b = self._make_file("glob/b.tmp")
        kept = self._make_file("glob/keep.txt")
        proc = self._run(
            "remote_clean.yml",
            {
                "target": _HOST,
                "clean_path": os.path.join(self.tmpdir, "glob", "*.tmp"),
                "confirm": "true",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertFalse(os.path.exists(matched_a))
        self.assertFalse(os.path.exists(matched_b))
        self.assertTrue(os.path.exists(kept))

    def test_clean_dir_mode_succeeds_and_removes_matches(self):
        matched = self._make_file("dir/a.tmp")
        kept = self._make_file("dir/keep.txt")
        proc = self._run(
            "remote_clean.yml",
            {
                "target": _HOST,
                "clean_dir": os.path.join(self.tmpdir, "dir"),
                "clean_pattern": "*.tmp",
                "confirm": "true",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertFalse(os.path.exists(matched))
        self.assertTrue(os.path.exists(kept))

    def test_clean_empty_entry_still_rejected(self):
        first = self._make_file("empty/a.txt")
        second = self._make_file("empty/b.txt")
        for clean_path in (f"{first},,{second}", f"{first},"):
            proc = self._run(
                "remote_clean.yml",
                {"target": _HOST, "clean_path": clean_path, "confirm": "true"},
            )
            self.assertEqual(proc.returncode, 2, (clean_path, proc.stdout[-2000:]))
            self.assertIn("存在空条目", proc.stdout, clean_path)
            self.assertIn("安全拦截", proc.stdout, clean_path)
        self.assertTrue(os.path.exists(first))
        self.assertTrue(os.path.exists(second))

    # --- remote_archive.yml -----------------------------------------------
    def test_archive_without_transfer_to_succeeds(self):
        src_dir = os.path.join(self.tmpdir, "arch_src")
        self._make_file("arch_src/a.txt", "hello")
        dest = os.path.join(self.tmpdir, "arch_out.tar.gz")
        proc = self._run(
            "remote_archive.yml",
            {"target": _HOST, "src": src_dir, "dest": dest},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertTrue(os.path.isfile(dest))
        self.assertGreater(os.path.getsize(dest), 0)
        # remove_source 默认 false：源目录必须保留。
        self.assertTrue(os.path.isdir(src_dir))
        self.assertIn("[完成]", proc.stdout)

    def test_archive_transfer_to_runs_transfer_branch(self):
        src_dir = os.path.join(self.tmpdir, "transfer_src")
        self._make_file("transfer_src/a.txt", "hello")
        dest = os.path.join(self.tmpdir, "transfer_out.tar.gz")
        transfer_dest = os.path.join(self.tmpdir, "received") + "/"
        proc = self._run(
            "remote_archive.yml",
            {
                "target": _HOST,
                "src": src_dir,
                "dest": dest,
                "transfer_to": _PEER,
                "transfer_dest": transfer_dest,
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertTrue(os.path.isfile(dest))
        self.assertTrue(os.path.isfile(os.path.join(transfer_dest, "transfer_out.tar.gz")))
        self.assertIn("[传输完成]", proc.stdout)

    def test_archive_remove_source_succeeds_without_transfer_to(self):
        """默认用法 + remove_source：先删源后报错的老问题必须消失。"""
        src_dir = os.path.join(self.tmpdir, "remove_src")
        self._make_file("remove_src/a.txt", "hello")
        dest = os.path.join(self.tmpdir, "remove_out.tar.gz")
        proc = self._run(
            "remote_archive.yml",
            {
                "target": _HOST,
                "src": src_dir,
                "dest": dest,
                "remove_source": "true",
                "confirm": "true",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertTrue(os.path.isfile(dest))
        self.assertFalse(os.path.exists(src_dir))

    def test_archive_transfer_to_system_source_rejected(self):
        """直接调 playbook 带 transfer_to 也必须 fail-closed，不能把系统文件打包外送。"""
        dest = os.path.join(self.tmpdir, "sys_src_out.tar.gz")
        transfer_dest = os.path.join(self.tmpdir, "sys_src_received") + "/"
        for src in ("/etc/hosts", "/etc/passwd"):
            with self.subTest(src=src):
                proc = self._run(
                    "remote_archive.yml",
                    {
                        "target": _HOST,
                        "src": src,
                        "dest": dest,
                        "transfer_to": _PEER,
                        "transfer_dest": transfer_dest,
                    },
                )
                self.assertEqual(proc.returncode, 2, (src, proc.stdout[-2000:]))
                self.assertIn("transfer_to", proc.stdout)
                self.assertIn("fetch", proc.stdout)
                self.assertFalse(os.path.exists(dest), "被拒绝的 archive 仍创建了压缩包")
                self.assertFalse(
                    os.path.exists(os.path.join(transfer_dest, os.path.basename(dest))),
                    "被拒绝的 archive 仍把压缩包传到对端",
                )

    def test_archive_empty_transfer_to_rejected(self):
        src_dir = os.path.join(self.tmpdir, "empty_transfer_src")
        self._make_file("empty_transfer_src/a.txt", "hello")
        dest = os.path.join(self.tmpdir, "empty_transfer_out.tar.gz")
        proc = self._run(
            "remote_archive.yml",
            {
                "target": _HOST,
                "src": src_dir,
                "dest": dest,
                "transfer_to": "",
            },
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-2000:])
        self.assertIn("transfer_to 不能为空", proc.stdout)
        self.assertFalse(os.path.exists(dest))
        self.assertTrue(os.path.isdir(src_dir))


if __name__ == "__main__":
    unittest.main()
