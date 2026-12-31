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
    """定位与当前解释器同环境的 ansible-playbook（venv 未激活也能找到）。

    优先尊重显式 ``XHM_ANSIBLE_PLAYBOOK_BIN``（CI/多版本共存场景可指定），
    否则找当前解释器同目录的 ansible-playbook，最后回退 PATH。
    """
    override = os.environ.get("XHM_ANSIBLE_PLAYBOOK_BIN", "").strip()
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return override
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

    def test_clean_case_variant_sensitive_path_rejected(self):
        """绕过 CLI 直接调 playbook：.SSH 大小写变体也必须命中敏感名单。"""
        sensitive_dir = os.path.join(self.tmpdir, ".SSH")
        secret = self._make_file(".SSH/authorized_keys", "ssh-rsa test")
        proc = self._run(
            "remote_clean.yml",
            {"target": _HOST, "clean_path": sensitive_dir, "confirm": "true"},
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-2000:])
        self.assertIn("[安全拦截]", proc.stdout)
        self.assertTrue(os.path.exists(secret), "大小写变体敏感路径被删除")

    def test_clean_double_dot_filename_allowed_and_removed(self):
        """段判定后 a..b.txt 等含 '..' 的合法文件名可正常清理（修复非放宽）。"""
        target = self._make_file("clean_legit/a..b.txt", "x")
        proc = self._run(
            "remote_clean.yml",
            {"target": _HOST, "clean_path": target, "confirm": "true"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertFalse(os.path.exists(target))
        self.assertIn("[完成]", proc.stdout)

    def test_clean_dotdot_traversal_still_rejected(self):
        """'..' 作为路径段一律拒绝（含解析后仍在允许前缀内的路径）。"""
        kept = self._make_file("clean_bad/keep.txt", "x")
        nested = os.path.join(self.tmpdir, "clean_bad", "sub")
        os.makedirs(nested, exist_ok=True)
        paths = (
            "../../etc/passwd",
            nested + "/..",
            os.path.join(self.tmpdir, "clean_bad", "logs", "..", "keep.txt"),
        )
        for path in paths:
            with self.subTest(clean_path=path):
                proc = self._run(
                    "remote_clean.yml",
                    {"target": _HOST, "clean_path": path, "confirm": "true"},
                )
                self.assertEqual(proc.returncode, 2, (path, proc.stdout[-2000:]))
                self.assertIn("[安全拦截]", proc.stdout)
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

    def test_clean_glob_expanding_to_sensitive_file_rejected_and_kept(self):
        """F2：通配符展开出的真实文件必须逐项复核，命中 .bashrc 等即中止删除。"""
        bashrc = self._make_file("glob_sensitive/.bashrc", "export X=1")
        profile = self._make_file("glob_sensitive/.profile", "export Y=2")
        keep = self._make_file("glob_sensitive/keep.tmp", "keep")
        base = os.path.join(self.tmpdir, "glob_sensitive")
        for pattern in (
            os.path.join(base, ".bash*"),
            os.path.join(base, ".bashr?"),
            os.path.join(base, ".profil?"),
        ):
            with self.subTest(pattern=pattern):
                proc = self._run(
                    "remote_clean.yml",
                    {"target": _HOST, "clean_path": pattern, "confirm": "true"},
                )
                self.assertEqual(proc.returncode, 2, (pattern, proc.stdout[-2000:]))
                self.assertIn("[安全拦截]", proc.stdout)
                self.assertTrue(os.path.exists(bashrc), "敏感文件 .bashrc 被删除")
                self.assertTrue(os.path.exists(profile), "敏感文件 .profile 被删除")
                self.assertTrue(os.path.exists(keep), "被拒绝的清理仍删除了匹配文件")

    def test_clean_dir_mode_revalidation_aborts_whole_deletion(self):
        """目录模式匹配到的真实文件同样逐项复核，任一违规即中止整个删除块。"""
        keyword_file = self._make_file("dir_sensitive/catalog.tmp", "x")
        other_file = self._make_file("dir_sensitive/other.tmp", "x")
        proc = self._run(
            "remote_clean.yml",
            {
                "target": _HOST,
                "clean_dir": os.path.join(self.tmpdir, "dir_sensitive"),
                "clean_pattern": "*.tmp",
                "confirm": "true",
            },
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-2000:])
        self.assertIn("[安全拦截]", proc.stdout)
        self.assertTrue(os.path.exists(keyword_file), "违规文件不应被删除")
        self.assertTrue(os.path.exists(other_file), "任一违规时应中止整个删除（其他文件保留）")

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

    def test_archive_transfer_to_case_variant_system_source_rejected(self):
        """绕过 CLI 直接调 playbook：大小写变体系统源（/ETC）必须同样被拒。

        PR #123 的 CLI guard 已按 casefold 比对，但 playbook 的
        「传输源路径校验」仍拿原始大小写匹配小写名单：macOS（大小写不敏感
        文件系统）上 /ETC 指向 /etc，assert 直接放行并一路跑到打包阶段；
        Linux（大小写敏感）上 /ETC 不存在，原 when 里的 stat.exists 又会把
        整个 assert 跳过而 rc=0。这里断言无论路径是否存在都先被安全拦截。
        """
        dest = os.path.join(self.tmpdir, "case_src_out.tar.gz")
        transfer_dest = os.path.join(self.tmpdir, "case_src_received") + "/"
        for src in ("/ETC", "/Etc/shadow", "/VAR/SPOOL/CRON/root"):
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
                self.assertIn("[安全拦截]", proc.stdout, src)
                self.assertIn("transfer_to", proc.stdout, src)
                self.assertIn("fetch", proc.stdout, src)
                self.assertFalse(os.path.exists(dest), "被拒绝的 archive 仍创建了压缩包")
                self.assertFalse(
                    os.path.exists(os.path.join(transfer_dest, os.path.basename(dest))),
                    "被拒绝的 archive 仍把压缩包传到对端",
                )

    def test_archive_transfer_to_glob_source_rejected(self):
        """F2：archive 模块原生展开 glob，带 transfer_to 时源路径禁通配符。"""
        self._make_file("glob_src/secret.txt", "payload")
        dest = os.path.join(self.tmpdir, "glob_src_out.tar.gz")
        transfer_dest = os.path.join(self.tmpdir, "glob_src_received") + "/"
        patterns = (
            os.path.join(self.tmpdir, "glob_src", "*"),
            os.path.join(self.tmpdir, "glob_src", "secret.tx?"),
            "/etc*",
            "/u?r",
            "/home/u/.ss*",
            "/var/spool/cro*",
        )
        for src in patterns:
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
                self.assertIn("[安全拦截]", proc.stdout, src)
                self.assertIn("transfer_to", proc.stdout, src)
                self.assertIn("glob", proc.stdout, src)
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

    def test_archive_path_guards_reject_bad_dest_and_transfer_dest(self):
        """dest / transfer_dest 与 CLI 同口径：系统目录与相对路径直接拒绝。"""
        src_dir = os.path.join(self.tmpdir, "dest_guard_src")
        self._make_file("dest_guard_src/a.txt", "hello")
        cases = (
            {"dest": "/ETC/out.tgz"},
            {"dest": "relative/out.tgz"},
            {
                "dest": os.path.join(self.tmpdir, "dest_guard_out.tar.gz"),
                "transfer_to": _PEER,
                "transfer_dest": "/ETC/",
            },
            {
                "dest": os.path.join(self.tmpdir, "dest_guard_out.tar.gz"),
                "transfer_to": _PEER,
                "transfer_dest": "relative/dest/",
            },
        )
        for extra in cases:
            with self.subTest(extra=extra):
                proc = self._run(
                    "remote_archive.yml",
                    {"target": _HOST, "src": src_dir, **extra},
                )
                self.assertEqual(proc.returncode, 2, (extra, proc.stdout[-2000:]))
                expected = "参数校验失败" if "transfer_to" in extra else "安全拦截"
                self.assertIn(expected, proc.stdout)
                self.assertNotIn("[完成]", proc.stdout)
                self.assertFalse(os.path.exists(extra["dest"]))

    def test_archive_paths_with_double_dot_names_allowed(self):
        """src/dest/transfer_dest 含 '..' 子串的合法文件名与目录必须放行。"""
        src = self._make_file("archive_legit/my..file", "payload")
        out_dir = os.path.join(self.tmpdir, "archive_legit_out")
        os.makedirs(out_dir, exist_ok=True)

        dest = os.path.join(out_dir, "out..tgz")
        proc = self._run("remote_archive.yml", {"target": _HOST, "src": src, "dest": dest})
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertTrue(os.path.isfile(dest))

        transfer_dest = os.path.join(self.tmpdir, "recv..dir") + "/"
        dest_transfer = os.path.join(out_dir, "out2..tgz")
        proc = self._run(
            "remote_archive.yml",
            {
                "target": _HOST,
                "src": src,
                "dest": dest_transfer,
                "transfer_to": _PEER,
                "transfer_dest": transfer_dest,
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertTrue(os.path.isfile(dest_transfer))
        self.assertTrue(os.path.isfile(os.path.join(transfer_dest, "out2..tgz")))

        remove_src = self._make_file("archive_remove_legit/drop..me.txt", "payload")
        dest_remove = os.path.join(out_dir, "out3..tgz")
        proc = self._run(
            "remote_archive.yml",
            {
                "target": _HOST,
                "src": remove_src,
                "dest": dest_remove,
                "remove_source": "true",
                "confirm": "true",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        self.assertTrue(os.path.isfile(dest_remove))
        self.assertFalse(os.path.exists(remove_src))

    def test_archive_dotdot_traversal_rejected(self):
        """dest / transfer_dest / 带 transfer_to 的 src 含 '..' 段均须拒绝。"""
        src_dir = os.path.join(self.tmpdir, "archive_bad_src")
        self._make_file("archive_bad_src/a.txt", "hello")
        nested = os.path.join(self.tmpdir, "archive_bad_dotdot", "sub")
        os.makedirs(nested, exist_ok=True)
        dest_ok = os.path.join(self.tmpdir, "archive_bad_out.tar.gz")
        transfer_dest_ok = os.path.join(self.tmpdir, "archive_bad_recv") + "/"
        bad_paths = ("/tmp/../etc/hosts", "../../etc/passwd", nested + "/..")
        for bad in bad_paths:
            with self.subTest(field="dest", path=bad):
                proc = self._run(
                    "remote_archive.yml",
                    {"target": _HOST, "src": src_dir, "dest": bad},
                )
                self.assertEqual(proc.returncode, 2, (bad, proc.stdout[-2000:]))
                self.assertIn("[安全拦截]", proc.stdout)
            with self.subTest(field="src+transfer_to", path=bad):
                proc = self._run(
                    "remote_archive.yml",
                    {
                        "target": _HOST,
                        "src": bad,
                        "dest": dest_ok,
                        "transfer_to": _PEER,
                        "transfer_dest": transfer_dest_ok,
                    },
                )
                self.assertEqual(proc.returncode, 2, (bad, proc.stdout[-2000:]))
                self.assertIn("[安全拦截]", proc.stdout)
                self.assertFalse(os.path.exists(dest_ok))
                self.assertFalse(
                    os.path.exists(os.path.join(transfer_dest_ok, os.path.basename(dest_ok)))
                )
            with self.subTest(field="transfer_dest", path=bad):
                proc = self._run(
                    "remote_archive.yml",
                    {
                        "target": _HOST,
                        "src": src_dir,
                        "dest": dest_ok,
                        "transfer_to": _PEER,
                        "transfer_dest": bad,
                    },
                )
                self.assertEqual(proc.returncode, 2, (bad, proc.stdout[-2000:]))
                self.assertIn("参数校验失败", proc.stdout)
                self.assertNotIn("[完成]", proc.stdout)
                self.assertFalse(os.path.exists(dest_ok))

    def test_archive_remove_source_dotdot_traversal_rejected(self):
        """remove_source=true 时源路径含 '..' 段（即使解析后）也必须拒绝。"""
        nested = os.path.join(self.tmpdir, "archive_rm_dotdot", "sub")
        os.makedirs(nested, exist_ok=True)
        kept = self._make_file("archive_remove_kept/a.txt", "hello")
        dest = os.path.join(self.tmpdir, "archive_rm_out.tar.gz")
        for bad in ("/tmp/../etc/hosts", "../../etc/passwd", nested + "/.."):
            with self.subTest(src=bad):
                proc = self._run(
                    "remote_archive.yml",
                    {
                        "target": _HOST,
                        "src": bad,
                        "dest": dest,
                        "remove_source": "true",
                        "confirm": "true",
                    },
                )
                self.assertEqual(proc.returncode, 2, (bad, proc.stdout[-2000:]))
                self.assertIn("[安全拦截]", proc.stdout)
        self.assertTrue(os.path.exists(kept))
        self.assertTrue(os.path.isdir(nested))

    # --- remote_copy.yml（copy/fetch 共用 playbook） -----------------------
    def test_copy_paths_with_double_dot_names_allowed(self):
        """my..file / a..b/f.txt 与含 '..' 的 dest_path 目录必须放行并落地。"""
        cases = (("copy_legit/my..file", "my..file"), ("copy_legit/a..b/f.txt", "f.txt"))
        for relative, basename in cases:
            with self.subTest(src=relative):
                src = self._make_file(relative, "payload")
                dest = os.path.join(self.tmpdir, "copy_out..dir_" + basename) + "/"
                proc = self._run(
                    "remote_copy.yml",
                    {
                        "src": "local",
                        "src_host": _HOST,
                        "src_path": src,
                        "dest_host": _PEER,
                        "dest_path": dest,
                    },
                )
                self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
                landed = os.path.join(dest, basename)
                self.assertTrue(os.path.isfile(landed), landed)
                with open(landed, encoding="utf-8") as handle:
                    self.assertEqual(handle.read(), "payload")

    def test_fetch_paths_with_double_dot_filename_allowed(self):
        """fetch 的 src_path 为 my..file、dest_path 含 '..' 目录必须放行并落地。"""
        src = self._make_file("fetch_legit/my..file", "payload")
        dest = os.path.join(self.tmpdir, "fetch_out..dir")
        proc = self._run(
            "remote_copy.yml",
            {
                "src_host": _HOST,
                "src_path": src,
                "dest": "local",
                "dest_host": _HOST,
                "dest_path": dest,
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-2000:])
        landed = os.path.join(dest, _HOST, "my..file")
        self.assertTrue(os.path.isfile(landed), landed)
        with open(landed, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "payload")

    def test_copy_dotdot_traversal_rejected(self):
        """copy 的 src_path/dest_path 含 '..' 段（相对/可解析）均须拒绝。"""
        src_ok = self._make_file("copy_bad/good.txt", "x")
        dest_ok = os.path.join(self.tmpdir, "copy_bad_out") + "/"
        nested = os.path.join(self.tmpdir, "copy_bad_dotdot", "sub")
        os.makedirs(nested, exist_ok=True)
        bad_paths = ("/tmp/../etc/hosts", "../../etc/passwd", nested + "/..")
        for bad in bad_paths:
            with self.subTest(field="src_path", path=bad):
                proc = self._run(
                    "remote_copy.yml",
                    {
                        "src": "local",
                        "src_host": _HOST,
                        "src_path": bad,
                        "dest_host": _PEER,
                        "dest_path": dest_ok,
                    },
                )
                self.assertEqual(proc.returncode, 2, (bad, proc.stdout[-2000:]))
                self.assertIn("[安全拦截]", proc.stdout)
            with self.subTest(field="dest_path", path=bad):
                proc = self._run(
                    "remote_copy.yml",
                    {
                        "src": "local",
                        "src_host": _HOST,
                        "src_path": src_ok,
                        "dest_host": _PEER,
                        "dest_path": bad,
                    },
                )
                self.assertEqual(proc.returncode, 2, (bad, proc.stdout[-2000:]))
                self.assertIn("[安全拦截]", proc.stdout)
        self.assertFalse(os.path.exists(dest_ok))
        self.assertTrue(os.path.exists(src_ok))

    def test_fetch_dotdot_traversal_rejected(self):
        """fetch 的 src_path/dest_path 含 '..' 段（相对/可解析）均须拒绝。"""
        src_ok = self._make_file("fetch_bad/good.txt", "x")
        dest_ok = os.path.join(self.tmpdir, "fetch_bad_out")
        nested = os.path.join(self.tmpdir, "fetch_bad_dotdot", "sub")
        os.makedirs(nested, exist_ok=True)
        bad_paths = ("/tmp/../etc/hosts", "../../etc/passwd", nested + "/..")
        for bad in bad_paths:
            with self.subTest(field="src_path", path=bad):
                proc = self._run(
                    "remote_copy.yml",
                    {
                        "src_host": _HOST,
                        "src_path": bad,
                        "dest": "local",
                        "dest_host": _HOST,
                        "dest_path": dest_ok,
                    },
                )
                self.assertEqual(proc.returncode, 2, (bad, proc.stdout[-2000:]))
                self.assertIn("[安全拦截]", proc.stdout)
            with self.subTest(field="dest_path", path=bad):
                proc = self._run(
                    "remote_copy.yml",
                    {
                        "src_host": _HOST,
                        "src_path": src_ok,
                        "dest": "local",
                        "dest_host": _HOST,
                        "dest_path": bad,
                    },
                )
                self.assertEqual(proc.returncode, 2, (bad, proc.stdout[-2000:]))
                self.assertIn("[安全拦截]", proc.stdout)
        self.assertFalse(os.path.exists(dest_ok))
        self.assertTrue(os.path.exists(src_ok))

    def test_copy_direct_playbook_case_variant_source_rejected(self):
        """copy playbook 原先无路径校验；补闸后大小写变体系统路径必须被拒。"""
        dest = os.path.join(self.tmpdir, "copy_guard_dest") + "/"
        proc = self._run(
            "remote_copy.yml",
            {
                "src": "local",
                "src_host": _HOST,
                "src_path": "/ETC",
                "dest_host": _PEER,
                "dest_path": dest,
            },
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-2000:])
        self.assertIn("[安全拦截]", proc.stdout)
        self.assertFalse(os.path.exists(dest))

    # --- remote_config.yml ------------------------------------------------
    def test_config_case_variant_sensitive_path_rejected(self):
        """config_path 的 .SSH 大小写变体也必须命中敏感名单。"""
        proc = self._run(
            "remote_config.yml",
            {
                "target": _HOST,
                "config_path": "/app/.SSH/authorized_keys",
                "config_line": "x",
            },
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-2000:])
        self.assertIn("[安全拦截]", proc.stdout)

    def test_config_dotdot_traversal_rejected(self):
        """config_path 的 '..' 路径段仍按段判定拒绝（不因改为 split 而放宽）。"""
        proc = self._run(
            "remote_config.yml",
            {
                "target": _HOST,
                "config_path": "/app/../tmp/xhm_nonexistent_dotdot_config",
                "config_line": "x",
            },
        )
        self.assertEqual(proc.returncode, 2, proc.stdout[-2000:])
        self.assertIn("[安全拦截]", proc.stdout)


if __name__ == "__main__":
    unittest.main()
