# -*- coding: utf-8 -*-
"""file_lock 故障/竞态路径的确定性故障注入测试。

这些分支覆盖的是锁模块最危险的语义：把仍在运行的持有者误判为陈旧锁，
就会删掉活锁、放行第二个进程，破坏互斥。测试全部通过 ``unittest.mock``
注入故障，不向真实进程发信号、不依赖 root、不依赖 /proc 是否存在，因此
在 Linux/macOS/Windows 上的断言一致（Windows 专属分支单独用 os.name
patch 说明）。
"""

import builtins
import errno
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import file_lock, framework_config
from common.file_lock import (
    _handle_existing_lock,
    _lock_dir_owned_by_user,
    _proc_starttime,
    acquire_lock,
    pid_alive,
    release_lock,
)


class _LockDirMixin(unittest.TestCase):
    """把锁目录收敛到临时目录，避免污染 ~/.xhm/locks。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="xhm_lock_fault_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        os.environ["XHM_TEMP_LOCK_DIR"] = os.path.join(self.tmp, "locks")
        framework_config.reload_config()

    def tearDown(self):
        os.environ.pop("XHM_TEMP_LOCK_DIR", None)
        framework_config.reload_config()

    def _resource(self, name="tasks.json"):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{}")
        return path


class LockDirOwnershipTest(_LockDirMixin):
    """锁目录属主校验：无法判断属主时保守放行，确定不属于自己时拒绝。"""

    def test_stat_oserror_falls_back_to_trusted(self):
        """os.stat 失败（权限/瞬时 I/O 错误）时不应阻断加锁，返回 True。

        场景：锁目录位于不可 stat 的文件系统（如某些网络挂载）时，
        属主校验无法得出结论；此时返回 True 让后续 O_EXCL 建锁继续，
        而不是让所有调用方都拿不到锁。
        """
        with mock.patch.object(file_lock.os, "stat", side_effect=OSError("boom")):
            self.assertTrue(_lock_dir_owned_by_user(self.tmp))

    def test_stat_attributeerror_falls_back_to_trusted(self):
        """st_uid 不可用（AttributeError）时同样回退为可信，不崩溃。"""
        with mock.patch.object(file_lock.os, "stat", side_effect=AttributeError("no uid")):
            self.assertTrue(_lock_dir_owned_by_user(self.tmp))

    def test_foreign_owner_rejected(self):
        """目录属主非当前用户时必须返回 False（防 /tmp 预创建劫持）。"""
        fake_stat = mock.Mock(st_uid=os.getuid() + 1)
        with mock.patch.object(file_lock.os, "stat", return_value=fake_stat):
            self.assertFalse(_lock_dir_owned_by_user(self.tmp))

    def test_windows_branch_trusts_without_stat(self):
        """Windows 无 POSIX uid 概念，直接返回 True 且不调用 os.stat。"""
        with mock.patch.object(file_lock.os, "name", "nt"):
            with mock.patch.object(file_lock.os, "stat") as stat_mock:
                self.assertTrue(_lock_dir_owned_by_user(self.tmp))
                stat_mock.assert_not_called()


class PidAliveFaultTest(unittest.TestCase):
    """PID 存活检测：无法判定时必须是保守方向（POSIX 视为存活）。"""

    def test_permission_error_means_alive(self):
        """PermissionError：进程存在但无权限发信号（如属于其他用户）→ 存活。

        若误判为已死会删掉别的用户的活锁，故这里必须为 True。
        """
        with mock.patch.object(
            file_lock.os, "kill", side_effect=PermissionError(errno.EPERM, "denied")
        ):
            self.assertTrue(pid_alive(4321))

    def test_generic_oserror_alive_on_posix(self):
        """POSIX 上通用 OSError（EINVAL/资源耗尽等瞬时错误）保守视为存活。"""
        with mock.patch.object(file_lock.os, "kill", side_effect=OSError(errno.EIO, "io")):
            with mock.patch.object(file_lock.os, "name", "posix"):
                self.assertTrue(pid_alive(4321))

    def test_generic_oserror_dead_on_windows(self):
        """Windows 上 os.kill 对不存在 PID 抛普通 OSError，视为已死以允许接管。"""
        with mock.patch.object(file_lock.os, "kill", side_effect=OSError(errno.ESRCH, "gone")):
            with mock.patch.object(file_lock.os, "name", "nt"):
                self.assertFalse(pid_alive(4321))

    def test_process_lookup_error_means_dead(self):
        """ProcessLookupError：进程确实不存在 → 已死，允许清理残留锁。"""
        with mock.patch.object(
            file_lock.os, "kill", side_effect=ProcessLookupError(errno.ESRCH, "gone")
        ):
            self.assertFalse(pid_alive(4321))

    def test_kill_success_means_alive(self):
        """os.kill(pid, 0) 成功即进程存在。"""
        with mock.patch.object(file_lock.os, "kill", return_value=None) as kill_mock:
            self.assertTrue(pid_alive(4321))
            kill_mock.assert_called_once_with(4321, 0)


class ProcStarttimeTest(unittest.TestCase):
    """/proc/<pid>/stat 解析：PID 复用检测的输入，必须字段对齐。"""

    @staticmethod
    def _stat_line(pid, comm, starttime):
        # 原第 3 字段 state，第 22 字段 starttime → comm 之后偏移 19
        fields = ["S"] + ["0"] * 18 + [str(starttime)] + ["0"] * 30
        return "{} ({}) {}\n".format(pid, comm, " ".join(fields))

    def test_parses_starttime_after_comm_with_spaces_and_parens(self):
        """进程名含空格和 ')' 时仍按最后一个 ')' 对齐，取到正确的启动 tick。

        场景：comm 字段是 "(my proc (x))" 这类带括号的名字，旧实现按空白
        split 会让后续字段整体错位，拿到错误的 starttime，从而把 PID 复用
        误判/漏判——直接影响活锁是否被接管。
        """
        raw = self._stat_line(1234, "my proc (x)", 987654)
        with mock.patch.object(builtins, "open", mock.mock_open(read_data=raw)):
            self.assertEqual(_proc_starttime(1234), 987654)

    def test_short_stat_content_returns_none(self):
        """stat 字段不足时返回 None（无法判定启动时间），而不是抛异常。"""
        with mock.patch.object(builtins, "open", mock.mock_open(read_data="123 (x) S 0\n")):
            self.assertIsNone(_proc_starttime(123))

    def test_non_linux_empty_proc_returns_none(self):
        """非 Linux（/proc 不存在）打开失败时返回 None，调用方退化为仅按 PID 判定。"""
        with mock.patch.object(builtins, "open", side_effect=FileNotFoundError("no /proc")):
            self.assertIsNone(_proc_starttime(123))

    def test_windows_branch_returns_none_without_open(self):
        """Windows 直接返回 None，不尝试读 /proc。"""
        with mock.patch.object(file_lock.os, "name", "nt"):
            with mock.patch.object(builtins, "open") as open_mock:
                self.assertIsNone(_proc_starttime(123))
                open_mock.assert_not_called()


class CorruptLockTest(_LockDirMixin):
    """损坏锁内容必须按陈旧锁接管，而不是带着异常崩掉调用方。"""

    def test_json_non_object_is_corrupt(self):
        """JSON 能解析但顶层不是对象（防御性分支）→ 视为损坏并接管。

        场景：锁文件被截断/被外部工具写成数组或标量。若不拦截，随后
        data.get 会抛 AttributeError 冒出 acquire_lock，调用方直接崩溃。
        这里 patch json.loads 返回非对象来稳定复现该防御分支。
        """
        lock_file = acquire_lock(self._resource(), lock_prefix="fault_")
        self.assertIsNotNone(lock_file)
        try:
            with open(lock_file, "w", encoding="utf-8") as handle:
                handle.write('{"pid": 1}')
            with mock.patch.object(file_lock.json, "loads", return_value=["not", "object"]):
                self.assertTrue(_handle_existing_lock(lock_file, "resource"))
        finally:
            release_lock(lock_file)

    def test_string_start_field_is_corrupt(self):
        """start 存成字符串 → 视为损坏锁并接管，避免把活锁误判为 PID 复用。

        场景：old_start 为 "123" 时与 int 型 current_start 永远不相等，
        双校验会把仍在运行的持有者当成 PID 复用而删锁，放行第二个进程。
        因此非法类型必须在读取阶段就按损坏处理。
        """
        lock_file = acquire_lock(self._resource(), lock_prefix="fault_")
        self.assertIsNotNone(lock_file)
        try:
            with open(lock_file, "w", encoding="utf-8") as handle:
                json.dump({"pid": os.getpid(), "start": "not-an-int"}, handle)
            again = acquire_lock(self._resource(), lock_prefix="fault_")
            self.assertEqual(again, lock_file)
            release_lock(again)
        finally:
            release_lock(lock_file)


class ReleaseLockInvalidContentTest(_LockDirMixin):
    """release_lock 遇到非对象锁内容必须静默放弃，且不得删除文件。

    这些内容都能被 ``json.loads`` 正常解析，但顶层不是 dict：旧版裸 PID 锁、
    外部工具或截断写成的数组/字符串/null。旧实现直接在 ``data.get`` 上抛
    AttributeError，而 release_lock 位于调用方 finally/atexit 中，会把真实
    业务异常覆盖成 AttributeError 并打印退出 traceback。
    """

    # 每个用例独立资源名，避免上一个用例残留的锁文件互相干扰。
    INVALID_CONTENTS = {
        "bare_pid": "1234",
        "json_array": "[1, 2]",
        "json_string": '"str"',
        "json_null": "null",
    }

    def test_non_object_content_is_silent_and_keeps_file(self):
        """非对象内容：不抛异常，且锁文件保持原样（保守不删、不接管）。

        非对象锁无法用 pid+start 校验归属；裸 PID 锁可能仍属于存活的其他
        进程，删除或接管都可能误删活锁、破坏互斥，因此只能放弃释放。
        """
        for index, (case, content) in enumerate(self.INVALID_CONTENTS.items()):
            with self.subTest(case=case):
                lock_file = acquire_lock(
                    self._resource("release_{}.json".format(index)), lock_prefix="fault_"
                )
                self.assertIsNotNone(lock_file)
                try:
                    with open(lock_file, "w", encoding="utf-8") as handle:
                        handle.write(content)
                    release_lock(lock_file)  # 不应抛出
                    self.assertTrue(os.path.exists(lock_file))
                    with open(lock_file, "r", encoding="utf-8") as handle:
                        self.assertEqual(handle.read(), content)
                finally:
                    os.remove(lock_file)

    def test_own_dict_lock_is_still_removed(self):
        """反向断言：本进程的正常 dict 锁仍会被删除，防止修成"永不删除"。

        修复只应拦住非对象内容；若顺手把正常路径也变成不删，则锁永远
        无法释放，后续进程要等陈旧锁接管才能工作。
        """
        lock_file = acquire_lock(self._resource("release_normal.json"), lock_prefix="fault_")
        self.assertIsNotNone(lock_file)
        try:
            release_lock(lock_file)
            self.assertFalse(os.path.exists(lock_file))
        finally:
            if os.path.exists(lock_file):
                os.remove(lock_file)


class ReleaseLockFaultTest(_LockDirMixin):
    """释放路径的 I/O 失败必须被吞掉，不能把异常抛给 atexit/调用方。"""

    def test_remove_oserror_is_silent(self):
        """os.remove 失败（权限/已被删）时 release_lock 静默返回，不抛异常。

        场景：atexit 阶段文件系统已卸载或权限变化，抛异常会污染进程退出。
        """
        lock_file = acquire_lock(self._resource(), lock_prefix="fault_")
        self.assertIsNotNone(lock_file)
        with mock.patch.object(file_lock.os, "remove", side_effect=OSError("busy")):
            release_lock(lock_file)  # 不应抛出
        self.assertTrue(os.path.exists(lock_file))
        # 清理：恢复 remove 后正常释放
        release_lock(lock_file)
        self.assertFalse(os.path.exists(lock_file))

    def test_exists_oserror_is_silent_in_outer_guard(self):
        """os.path.exists 本身抛 OSError 时，外层 try 吞掉异常，release 不崩。"""
        lock_file = acquire_lock(self._resource(), lock_prefix="fault_")
        self.assertIsNotNone(lock_file)
        with mock.patch.object(file_lock.os.path, "exists", side_effect=OSError("stat fail")):
            release_lock(lock_file)  # 不应抛出
        # 恢复后正常释放以清理 atexit 注册
        release_lock(lock_file)
        self.assertFalse(os.path.exists(lock_file))

    def test_release_does_not_remove_lock_owned_by_other_pid(self):
        """锁内容属于其他 PID 时不得删除，防止误删别人的活锁并放行第三个进程。"""
        lock_file = acquire_lock(self._resource(), lock_prefix="fault_")
        self.assertIsNotNone(lock_file)
        try:
            with open(lock_file, "w", encoding="utf-8") as handle:
                json.dump({"pid": os.getpid() + 1, "start": 1}, handle)
            release_lock(lock_file)
            self.assertTrue(os.path.exists(lock_file))
        finally:
            os.remove(lock_file)


if __name__ == "__main__":
    unittest.main()
