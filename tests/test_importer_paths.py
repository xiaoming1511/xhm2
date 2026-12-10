# -*- coding: utf-8 -*-
"""``common.importer`` 关键路径测试：动态导入、缓存、失败文案与惰性代理。

覆盖用户可见行为：导入回来的是什么模块、同名模块是否被别的目录抢走、
失败时抛什么异常/文案、``sys.path`` 是否被恢复、惰性代理是否只加载一次。
每个用例使用临时目录与唯一模块名，并在结束时清理 ``sys.modules``，避免
污染同进程的其他用例；不向仓库目录写任何文件。
"""

import importlib.machinery
import os
import shutil
import sys
import tempfile
import types
import unittest
import uuid
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import importer, text


def _unique(prefix):
    """生成进程内唯一的模块名，避免共享 ``sys.modules`` 相互干扰。"""
    return "{}_{}".format(prefix, uuid.uuid4().hex)


def _write_module(directory, name, body):
    """在 directory 下写一个单文件模块，返回其绝对路径。"""
    path = os.path.join(directory, name + ".py")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(body)
    return path


def _exec_as_caller(caller_file, source):
    """在 ``__file__`` 指向 caller_file 的伪调用方模块里执行源码。

    ``import_sibling`` / ``lazy_module`` 按调用方 ``__file__`` 推导目录，
    用伪调用方就能在临时目录里验证路径解析，无需往仓库写文件。
    """
    fake = types.ModuleType("xhm_fake_caller_" + uuid.uuid4().hex)
    fake.__file__ = caller_file
    exec(compile(source, caller_file, "exec"), fake.__dict__)
    return fake


def _cleanup_dir(path):
    shutil.rmtree(path, ignore_errors=True)


class ImportWithDirTest(unittest.TestCase):
    """按目录加载单文件模块：返回值、缓存、同名冲突与 sys.path 清洁。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_importer_")
        self.addCleanup(_cleanup_dir, self.work)

    def _load(self, directory, name):
        """加载后登记清理，保证测试之间 sys.modules 干净。"""
        module = importer._import_with_dir(name, directory)
        self.addCleanup(sys.modules.pop, name, None)
        return module

    def test_loads_module_and_keeps_sys_path(self):
        name = _unique("xhm_mod")
        path = _write_module(self.work, name, "VALUE = 42\n")
        before = list(sys.path)

        module = self._load(self.work, name)

        self.assertEqual(module.VALUE, 42)
        self.assertEqual(
            os.path.normcase(os.path.abspath(module.__file__)),
            os.path.normcase(path),
        )
        self.assertIs(sys.modules[name], module)
        self.assertEqual(sys.path, before)

    def test_second_load_returns_cached_object(self):
        name = _unique("xhm_cache")
        _write_module(self.work, name, "VALUE = 1\n")

        first = self._load(self.work, name)
        second = importer._import_with_dir(name, self.work)

        self.assertIs(first, second)
        self.assertEqual(second.VALUE, 1)

    def test_same_bare_name_from_other_dir_is_not_hijacked(self):
        """项目里有多份 config.py：同名模块必须按目录各自加载，不能拿到别家。"""
        name = _unique("xhm_dup")
        other = tempfile.mkdtemp(prefix="xhm_importer_other_")
        self.addCleanup(_cleanup_dir, other)
        _write_module(self.work, name, "ORIGIN = 'first'\n")
        _write_module(other, name, "ORIGIN = 'second'\n")

        first = self._load(self.work, name)
        second = importer._import_with_dir(name, other)

        self.assertEqual(first.ORIGIN, "first")
        self.assertEqual(second.ORIGIN, "second")
        self.assertIs(sys.modules[name], second)

    def test_missing_spec_raises_import_error_with_path(self):
        name = _unique("xhm_nospec")
        path = _write_module(self.work, name, "VALUE = 1\n")
        with mock.patch.object(
            importer.importlib.util, "spec_from_file_location", return_value=None
        ):
            with self.assertRaises(ImportError) as ctx:
                importer._import_with_dir(name, self.work)

        self.assertEqual(str(ctx.exception), "无法为 {} 创建导入规格".format(path))
        self.assertNotIn(name, sys.modules)

    def test_spec_without_loader_also_raises(self):
        name = _unique("xhm_noloader")
        path = _write_module(self.work, name, "VALUE = 1\n")
        spec = importlib.machinery.ModuleSpec(name, loader=None)
        with mock.patch.object(
            importer.importlib.util, "spec_from_file_location", return_value=spec
        ):
            with self.assertRaises(ImportError) as ctx:
                importer._import_with_dir(name, self.work)

        self.assertEqual(str(ctx.exception), "无法为 {} 创建导入规格".format(path))
        self.assertNotIn(name, sys.modules)

    def test_package_falls_back_to_sys_path_and_restores_it(self):
        """目录下没有同名 .py 时走 sys.path 兜底（子包场景），结束后恢复。"""
        package = _unique("xhm_pkg")
        os.makedirs(os.path.join(self.work, package))
        with open(os.path.join(self.work, package, "__init__.py"), "w", encoding="utf-8") as h:
            h.write("VALUE = 'pkg'\n")
        before = list(sys.path)

        module = self._load(self.work, package)

        self.assertEqual(module.VALUE, "pkg")
        self.assertEqual(sys.path, before)

    def test_package_failure_restores_sys_path(self):
        name = _unique("xhm_absent")
        before = list(sys.path)

        with self.assertRaises(ImportError):
            importer._import_with_dir(name, self.work)

        self.assertEqual(sys.path, before)
        self.assertNotIn(name, sys.modules)

    def test_locked_recheck_returns_module_cached_after_fast_path(self):
        """模拟竞态：进锁前缓存为空、加锁后已被别的线程加载，应直接复用。"""
        name = _unique("xhm_race")
        _write_module(self.work, name, "VALUE = 'loaded'\n")
        module = self._load(self.work, name)

        proxy = _ModulesProxy(sys.modules, first_get_none=True)
        with mock.patch.object(importer, "sys", types.SimpleNamespace(modules=proxy)):
            result = importer._import_with_dir(name, self.work)

        self.assertIs(result, module)
        self.assertIs(sys.modules[name], module)
        self.assertGreaterEqual(proxy.gets, 2)


class ImportFromRootTest(unittest.TestCase):
    """从项目根导入：成功保留根路径，失败必须回滚 sys.path。"""

    ROOT = os.path.abspath(_ROOT)

    def _without_root(self):
        """摘掉项目根，模拟脚本模式下未把根目录加入 sys.path。

        Returns:
            摘掉项目根之后的 sys.path 快照（用于断言失败回滚结果）。
        """
        saved = list(sys.path)
        self.addCleanup(sys.path.__setitem__, slice(None), saved)
        sys.path[:] = [entry for entry in sys.path if entry != self.ROOT]
        return list(sys.path)

    def test_success_inserts_project_root(self):
        self._without_root()

        module = importer.import_from_root("common.text")

        self.assertIs(module, text)
        self.assertEqual(sys.path[0], self.ROOT)

    def test_failure_rolls_back_project_root(self):
        saved = self._without_root()
        name = _unique("xhm_missing_pkg")

        with self.assertRaises(ImportError):
            importer.import_from_root(name)

        self.assertEqual(sys.path, saved)

    def test_already_present_root_is_not_duplicated(self):
        saved = list(sys.path)
        self.addCleanup(sys.path.__setitem__, slice(None), saved)
        while self.ROOT in sys.path:
            sys.path.remove(self.ROOT)
        sys.path.insert(0, self.ROOT)

        self.assertIs(importer.import_from_root("common.text"), text)
        self.assertEqual(sys.path.count(self.ROOT), 1)


class ImportSiblingTest(unittest.TestCase):
    """即时导入调用方同目录模块：路径解析与失败上抛。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_sibling_")
        self.addCleanup(_cleanup_dir, self.work)
        self.name = _unique("xhm_sibling_mod")
        self.path = _write_module(self.work, self.name, "VALUE = 7\n")
        self.addCleanup(sys.modules.pop, self.name, None)

    def test_imports_module_next_to_caller(self):
        caller = os.path.join(self.work, "caller.py")
        fake = _exec_as_caller(
            caller,
            "import common.importer as _importer\nRESULT = _importer.import_sibling({!r})\n".format(
                self.name
            ),
        )

        self.assertEqual(fake.RESULT.VALUE, 7)
        self.assertEqual(
            os.path.normcase(os.path.abspath(fake.RESULT.__file__)),
            os.path.normcase(self.path),
        )

    def test_missing_sibling_raises_import_error(self):
        caller = os.path.join(self.work, "caller.py")
        missing = _unique("xhm_missing_sibling")
        with self.assertRaises(ImportError):
            _exec_as_caller(
                caller,
                "import common.importer as _importer\n_importer.import_sibling({!r})\n".format(
                    missing
                ),
            )
        self.assertNotIn(missing, sys.modules)


class LazyModuleTest(unittest.TestCase):
    """惰性代理：首次访问才加载、只加载一次、调用委托与属性透传。"""

    def test_attribute_access_loads_once_for_many_reads(self):
        calls = []
        module = types.SimpleNamespace(VALUE=11, NAME="lazy")

        def loader():
            calls.append(1)
            return module

        proxy = importer.LazyModule(loader)
        self.assertEqual(calls, [])  # 构造时不导入
        self.assertEqual(proxy.VALUE, 11)
        self.assertEqual(proxy.NAME, "lazy")
        self.assertEqual(calls, [1])

    def test_load_returns_same_object(self):
        module = types.SimpleNamespace(VALUE=1)
        proxy = importer.LazyModule(lambda: module)

        self.assertIs(proxy.load(), module)
        self.assertIs(proxy.load(), module)

    def test_call_delegates_to_loaded_object(self):
        proxy = importer.LazyModule(lambda: lambda a, b=0: a + b)

        self.assertEqual(proxy(2, b=3), 5)

    def test_lazy_module_with_explicit_base_dir(self):
        with tempfile.TemporaryDirectory() as work:
            name = _unique("xhm_lazy")
            _write_module(work, name, "VALUE = 'lazy-file'\n")
            self.addCleanup(sys.modules.pop, name, None)

            proxy = importer.lazy_module(name, base_dir=work)

            self.assertEqual(proxy.VALUE, "lazy-file")

    def test_lazy_module_defaults_to_caller_directory(self):
        work = tempfile.mkdtemp(prefix="xhm_lazy_caller_")
        self.addCleanup(_cleanup_dir, work)
        name = _unique("xhm_lazy_caller_mod")
        _write_module(work, name, "VALUE = 'caller-dir'\n")
        self.addCleanup(sys.modules.pop, name, None)
        caller = os.path.join(work, "caller.py")

        fake = _exec_as_caller(
            caller,
            "import common.importer as _importer\nPROXY = _importer.lazy_module({!r})\n".format(
                name
            ),
        )

        self.assertEqual(fake.PROXY.VALUE, "caller-dir")


class _ModulesProxy:
    """``sys.modules`` 包装：首次 get 返回 None，模拟并发加载窗口。"""

    def __init__(self, real, first_get_none=False):
        self._real = real
        self._first_none = first_get_none
        self.gets = 0

    def get(self, key, default=None):
        self.gets += 1
        if self._first_none and self.gets == 1:
            return None
        return self._real.get(key, default)

    def __getitem__(self, key):
        return self._real[key]

    def __setitem__(self, key, value):
        self._real[key] = value

    def __contains__(self, key):
        return key in self._real

    def pop(self, key, default=None):
        return self._real.pop(key, default)


if __name__ == "__main__":
    unittest.main()
