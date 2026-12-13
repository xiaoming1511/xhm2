#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""common/code_quality.py 单测：AST 规则、排除逻辑、白名单与报告输出。

全部基于临时目录里的样例源码，不扫描真实仓库、不写仓库文件。
"""

import ast
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common import code_quality as cq
from common.code_quality import CodeQualityChecker, QualityIssue


def _write(root, rel, text):
    path = os.path.join(root, rel)
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


class TempProjectCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="xhm_cq_")
        self.addCleanup(shutil.rmtree, self.root, True)
        cq._checker = None

    def tearDown(self):
        cq._checker = None


class AnnotationWhitelistTest(TempProjectCase):
    def test_existing_entries_are_returned(self):
        _write(self.root, "common/cli.py", "")
        _write(self.root, "xhm/__main__.py", "")
        existing = cq.annotation_core_files(self.root)
        self.assertIn("common/cli.py", existing)
        self.assertIn("xhm/__main__.py", existing)
        self.assertEqual(existing, sorted(existing))

    def test_stale_entries_are_reported(self):
        _write(self.root, "common/cli.py", "")
        stale = cq.stale_annotation_core_files(self.root)
        self.assertNotIn("common/cli.py", stale)
        self.assertIn("common/audit.py", stale)
        self.assertEqual(stale, sorted(stale))

    def test_default_repo_root_uses_real_files(self):
        self.assertIn("xhm/__main__.py", cq.annotation_core_files())


class IterFilesTest(TempProjectCase):
    def test_walks_only_python_files(self):
        _write(self.root, "a.py", "")
        _write(self.root, "pkg/b.py", "")
        _write(self.root, "note.txt", "x")
        _write(self.root, "build/ignored.py", "")
        _write(self.root, "docs/ignored.py", "")
        _write(self.root, "archive/ignored.py", "")
        _write(self.root, "backup/ignored.py", "")
        _write(self.root, "temp.py", "")
        checker = CodeQualityChecker(self.root)
        found = {os.path.relpath(p, self.root) for p in checker._iter_python_files()}
        self.assertEqual(found, {"a.py", os.path.join("pkg", "b.py")})

    def test_archive_and_backup_dirs_are_excluded(self):
        """archive/ 与 backup/ 整个目录不进质量检查（README 的冻结说明依赖这条）。"""
        _write(self.root, "archive/dpzs_data_backup/dpzs20261015.py", "x = 1\n")
        _write(self.root, "backup/old.py", "x = 1\n")
        _write(self.root, "keep.py", "x = 1\n")
        checker = CodeQualityChecker(self.root)
        found = {os.path.relpath(p, self.root) for p in checker._iter_python_files()}
        self.assertEqual(found, {"keep.py"})

    def test_single_file_target(self):
        path = _write(self.root, "one.py", "")
        checker = CodeQualityChecker(self.root)
        self.assertEqual(list(checker._iter_python_files(path)), [path])

    def test_single_non_python_file_target(self):
        path = _write(self.root, "one.txt", "")
        checker = CodeQualityChecker(self.root)
        self.assertEqual(list(checker._iter_python_files(path)), [])

    def test_single_excluded_file_target(self):
        path = _write(self.root, "temp.py", "")
        checker = CodeQualityChecker(self.root)
        self.assertEqual(list(checker._iter_python_files(path)), [])


class ParseFileTest(TempProjectCase):
    def test_parse_and_cache(self):
        path = _write(self.root, "a.py", "x = 1\n")
        checker = CodeQualityChecker(self.root)
        first = checker._parse_file(path)
        self.assertIsInstance(first, ast.Module)
        _write(self.root, "a.py", "y = 2\n")
        self.assertIs(checker._parse_file(path), first)

    def test_syntax_error_returns_none_and_warns(self):
        path = _write(self.root, "bad.py", "def broken(:\n")
        checker = CodeQualityChecker(self.root)
        with mock.patch.object(cq, "safe_print") as printer:
            self.assertIsNone(checker._parse_file(path))
        self.assertIn("跳过无法解析的文件", printer.call_args.args[0])

    def test_missing_file_returns_none(self):
        checker = CodeQualityChecker(self.root)
        with mock.patch.object(cq, "safe_print"):
            self.assertIsNone(checker._parse_file(os.path.join(self.root, "nope.py")))


class ExcludeFileTest(TempProjectCase):
    def test_excluded_names_and_prefixes(self):
        checker = CodeQualityChecker(self.root)
        self.assertTrue(checker._should_exclude_file(_write(self.root, "temp.py", "")))
        self.assertTrue(checker._should_exclude_file(_write(self.root, ".agents/x.py", "")))
        self.assertTrue(checker._should_exclude_file(_write(self.root, ".codex/x.py", "")))
        self.assertFalse(checker._should_exclude_file(_write(self.root, "normal.py", "")))

    def test_syntax_error_file_is_not_excluded(self):
        """解析失败的文件不能被当成兼容 shim 排除，否则规则静默漏检。"""
        path = _write(self.root, "broken.py", "def x(:\n")
        checker = CodeQualityChecker(self.root)
        with mock.patch.object(cq, "safe_print"):
            self.assertFalse(checker._should_exclude_file(path))

    def test_checks_skip_unparsable_files(self):
        _write(self.root, "broken.py", "def x(:\n")
        checker = CodeQualityChecker(self.root)
        with (
            mock.patch.object(cq, "safe_print"),
            mock.patch.object(cq, "annotation_core_files", return_value=["broken.py"]),
        ):
            self.assertEqual(checker.check_function_length(), [])
            self.assertEqual(checker.check_module_docstrings(), [])
            self.assertEqual(checker.check_missing_annotations(), [])
            self.assertEqual(checker.check_module_imports(), [])

    def test_compat_reexport_is_excluded(self):
        path = _write(self.root, "compat.py", '"""shim"""\nfrom os import *\n')
        checker = CodeQualityChecker(self.root)
        self.assertTrue(checker._should_exclude_file(path))

    def test_relpath_normalizes_backslashes(self):
        checker = CodeQualityChecker(self.root)
        with mock.patch.object(cq.os.path, "relpath", return_value="a\\b.py"):
            self.assertEqual(checker._relpath("/whatever"), "a/b.py")


class CompatReexportTest(unittest.TestCase):
    def test_detection(self):
        checker = CodeQualityChecker("/")
        cases = [
            ('"""doc"""\nfrom os import *\n', True),
            ("from os import *\n", True),
            ('"""doc"""\nfrom os import path\n', False),
            ('"""doc"""\n', False),
            ("", False),
            ("x = 1\n", False),
        ]
        for source, expected in cases:
            with self.subTest(source=source):
                self.assertEqual(checker._is_compat_reexport(ast.parse(source)), expected)


class FunctionLengthTest(TempProjectCase):
    def test_long_function_flagged(self):
        path = _write(
            self.root,
            "long.py",
            "def f():\n" + "".join("    x = 1\n" for _ in range(10)),
        )
        checker = CodeQualityChecker(self.root)
        issues = checker.check_function_length(path, max_lines=5)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].rule, "function_length")
        self.assertEqual(issues[0].line, 1)
        self.assertIn("函数 f 长度为 11 行", issues[0].message)

    def test_short_function_passes(self):
        path = _write(self.root, "short.py", "def f():\n    pass\n")
        checker = CodeQualityChecker(self.root)
        self.assertEqual(checker.check_function_length(path, max_lines=5), [])

    def test_fallback_without_end_lineno(self):
        """旧解释器无 end_lineno 时按子节点最大行号推算。"""
        source = "def f():\n" + "".join("    x = 1\n" for _ in range(10))
        tree = ast.parse(source)
        node = tree.body[0]
        node.end_lineno = None
        checker = CodeQualityChecker(self.root)
        with mock.patch.object(checker, "_iter_functions", return_value=[("/fake.py", tree, node)]):
            issues = checker.check_function_length(max_lines=5)
        self.assertEqual(len(issues), 1)
        self.assertIn("长度为 11 行", issues[0].message)

    def test_async_function_flagged(self):
        path = _write(
            self.root,
            "async_long.py",
            "async def f():\n" + "".join("    x = 1\n" for _ in range(10)),
        )
        checker = CodeQualityChecker(self.root)
        issues = checker.check_function_length(path, max_lines=5)
        self.assertEqual(len(issues), 1)
        self.assertIn("函数 f", issues[0].message)


class FileLengthTest(TempProjectCase):
    def test_long_file_flagged(self):
        path = _write(self.root, "five.py", "".join("x = 1\n" for _ in range(5)))
        checker = CodeQualityChecker(self.root)
        issues = checker.check_file_length(path, max_lines=3)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].rule, "file_length")
        self.assertEqual(issues[0].line, 0)
        self.assertIn("文件长度为 5 行", issues[0].message)

    def test_short_file_passes(self):
        path = _write(self.root, "one.py", "x = 1\n")
        checker = CodeQualityChecker(self.root)
        self.assertEqual(checker.check_file_length(path, max_lines=3), [])

    def test_unreadable_file_is_skipped(self):
        path = _write(self.root, "x.py", "x = 1\n")
        checker = CodeQualityChecker(self.root)
        with (
            mock.patch.object(checker, "_iter_python_files", return_value=[path]),
            mock.patch("builtins.open", side_effect=OSError("denied")),
        ):
            self.assertEqual(checker.check_file_length(max_lines=1), [])


class ComplexityTest(TempProjectCase):
    SOURCE = (
        "async def f(items, ctx):\n"
        "    async for item in items:\n"
        "        pass\n"
        "    async with ctx:\n"
        "        pass\n"
        "    if items and ctx:\n"
        "        pass\n"
        "    while items:\n"
        "        pass\n"
        "    try:\n"
        "        pass\n"
        "    except ValueError:\n"
        "        pass\n"
        "    with ctx:\n"
        "        pass\n"
    )

    def test_complexity_counts_branches_and_boolops(self):
        tree = ast.parse(self.SOURCE)
        checker = CodeQualityChecker(self.root)
        # 1 基准 + AsyncFor + AsyncWith + If + while + except + with + and = 8
        self.assertEqual(checker._calculate_complexity(tree.body[0]), 8)

    def test_check_complexity_threshold(self):
        path = _write(self.root, "complex.py", self.SOURCE)
        checker = CodeQualityChecker(self.root)
        issues = checker.check_complexity(path, max_complexity=7)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].rule, "complexity")
        self.assertIn("复杂度为 8", issues[0].message)

    def test_check_complexity_passes_when_low(self):
        path = _write(self.root, "simple.py", "def f():\n    return 1\n")
        checker = CodeQualityChecker(self.root)
        self.assertEqual(checker.check_complexity(path, max_complexity=1), [])


class DocstringChecksTest(TempProjectCase):
    def test_missing_function_docstring(self):
        _write(
            self.root,
            "docs.py",
            "def documented():\n"
            '    """Has one."""\n'
            "    return 1\n"
            "\n"
            "def undocumented():\n"
            "    return 2\n"
            "\n"
            "async def async_undocumented():\n"
            "    return 3\n",
        )
        checker = CodeQualityChecker(self.root)
        issues = checker.check_missing_docstrings()
        names = {issue.message for issue in issues}
        self.assertEqual(len(issues), 2)
        self.assertTrue(any("undocumented" in msg for msg in names))
        self.assertTrue(any("async_undocumented" in msg and "_" in msg for msg in names))

    def test_module_docstring_rules(self):
        _write(self.root, "has_doc.py", '"""Module doc."""\nx = 1\n')
        _write(self.root, "no_doc.py", "x = 1\n")
        _write(self.root, "empty_doc.py", '""""""\nx = 1\n')
        _write(self.root, "__init__.py", "")
        checker = CodeQualityChecker(self.root)
        issues = checker.check_module_docstrings()
        files = {os.path.basename(issue.file) for issue in issues}
        self.assertIn("no_doc.py", files)
        self.assertIn("empty_doc.py", files)
        self.assertNotIn("has_doc.py", files)
        self.assertNotIn("__init__.py", files)
        self.assertTrue(all(issue.line == 1 for issue in issues))

    def test_placeholder_docstrings(self):
        _write(
            self.root,
            "placeholder.py",
            "def a():\n"
            '    """返回值说明"""\n'
            "    return 1\n"
            "\n"
            "def b():\n"
            '    """参数说明"""\n'
            "    return 1\n"
            "\n"
            "def c():\n"
            '    """x 参数"""\n'
            "    return 1\n"
            "\n"
            "def d():\n"
            '    """这是一个足够长的正常描述，虽然有 参数 两个字但超过二十四个字符长度限制"""\n'
            "    return 1\n"
            "\n"
            "def e():\n"
            '    """真实说明用法。"""\n'
            "    return 1\n"
            "\n"
            "def f():\n"
            "    return 1\n",
        )
        checker = CodeQualityChecker(self.root)
        issues = checker.check_placeholder_docstrings()
        self.assertEqual(len(issues), 3)
        messages = " ".join(issue.message for issue in issues)
        self.assertIn("函数 a", messages)
        self.assertIn("函数 b", messages)
        self.assertIn("函数 c", messages)
        self.assertNotIn("函数 d", messages)
        self.assertNotIn("函数 e", messages)
        self.assertNotIn("函数 f", messages)

    def test_placeholder_long_marker_doc_is_not_flagged(self):
        _write(
            self.root,
            "long_placeholder.py",
            "def f():\n"
            '    """参数说明：这个函数处理很多事情，文档虽然以占位词开头但描述足够长不应误判，'
            '这里再补充一些内容确保超过四十个字符。"""\n'
            "    return 1\n",
        )
        checker = CodeQualityChecker(self.root)
        self.assertEqual(checker.check_placeholder_docstrings(), [])

    def test_whitespace_only_docstring_is_ignored(self):
        _write(
            self.root,
            "blank_doc.py",
            'def f():\n    """   """\n    return 1\n',
        )
        checker = CodeQualityChecker(self.root)
        self.assertEqual(checker.check_placeholder_docstrings(), [])


class AnnotationsTest(TempProjectCase):
    SOURCE = (
        '"""doc"""\n'
        "def good(a: int) -> int:\n"
        "    return a\n"
        "\n"
        "def no_return(a: int):\n"
        "    return a\n"
        "\n"
        "def no_param(a) -> int:\n"
        "    return 1\n"
        "\n"
        "class C:\n"
        "    def method(self, a: int) -> int:\n"
        "        return a\n"
        "\n"
        "    @classmethod\n"
        "    def cm(cls, a: int) -> int:\n"
        "        return a\n"
        "\n"
        "def varargs(*args, **kwargs) -> None:\n"
        "    return None\n"
        "\n"
        "def posonly(a, /, b: int) -> int:\n"
        "    return b\n"
        "\n"
        "def kwonly(*, a) -> int:\n"
        "    return 1\n"
    )

    def test_missing_annotations_across_parameter_kinds(self):
        _write(self.root, "ann.py", self.SOURCE)
        checker = CodeQualityChecker(self.root)
        with mock.patch.object(cq, "annotation_core_files", return_value=["ann.py"]):
            issues = checker.check_missing_annotations()
        messages = [issue.message for issue in issues]
        self.assertEqual(len(issues), 5, messages)
        self.assertTrue(any("函数 no_return 缺少返回类型注解" in msg for msg in messages))
        self.assertTrue(any("函数 no_param 的参数 a" in msg for msg in messages))
        self.assertTrue(any("函数 varargs 的参数 args" in msg for msg in messages))
        self.assertTrue(any("函数 posonly 的参数 a" in msg for msg in messages))
        self.assertTrue(any("函数 kwonly 的参数 a" in msg for msg in messages))
        self.assertFalse(any("good" in msg for msg in messages))
        self.assertFalse(any(" method " in msg or "method " in msg for msg in messages))
        self.assertFalse(any("cm " in msg for msg in messages))

    def test_files_outside_whitelist_are_ignored(self):
        _write(self.root, "other.py", "def f(a):\n    return a\n")
        checker = CodeQualityChecker(self.root)
        with mock.patch.object(cq, "annotation_core_files", return_value=["ann.py"]):
            self.assertEqual(checker.check_missing_annotations(), [])


class ModuleImportsTest(TempProjectCase):
    def test_banned_module_predicate(self):
        for name in (
            "modules",
            "modules.foo",
            "xhm.modules",
            "xhm.modules.foo",
            "xhm.common",
            "xhm.common.foo",
        ):
            self.assertTrue(cq.CodeQualityChecker._is_banned_module(name), name)
        for name in ("xhm.version", "common.utils", "os", "modulesx", "xhm.commonx"):
            self.assertFalse(cq.CodeQualityChecker._is_banned_module(name), name)

    def test_module_scope_imports_flagged_function_scope_allowed(self):
        _write(
            self.root,
            "imports.py",
            '"""doc"""\n'
            "from modules.foo import x  # noqa: F401\n"
            "import modules.bar  # noqa: F401\n"
            "from xhm.version import __version__  # noqa: F401\n"
            "from . import sibling  # noqa: F401\n"
            "\n"
            "def f():\n"
            "    from modules.inner import z  # noqa: F401\n"
            "    return z\n"
            "\n"
            "from os import path  # noqa: F401\n",
        )
        checker = CodeQualityChecker(self.root)
        issues = checker.check_module_imports()
        targets = sorted(issue.message for issue in issues)
        self.assertEqual(len(issues), 2, targets)
        self.assertIn("modules.foo", " ".join(targets))
        self.assertIn("modules.bar", " ".join(targets))

    def test_test_files_are_skipped(self):
        _write(
            self.root,
            "tests/test_sample.py",
            "from modules.foo import x  # noqa: F401\n",
        )
        checker = CodeQualityChecker(self.root)
        self.assertEqual(checker.check_module_imports(), [])

    def test_is_at_module_scope(self):
        tree = ast.parse("from modules.foo import x\ndef f():\n    from modules.bar import y\n")
        checker = CodeQualityChecker(self.root)
        module_import, function_import = [
            node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        ]
        self.assertTrue(checker._is_at_module_scope(tree, module_import))
        self.assertFalse(checker._is_at_module_scope(tree, function_import))


class ReportsAndFacadeTest(TempProjectCase):
    def test_run_all_checks_returns_all_rule_keys(self):
        checker = CodeQualityChecker(self.root)
        results = checker.run_all_checks()
        self.assertEqual(
            set(results),
            {
                "function_length",
                "file_length",
                "complexity",
                "missing_docstring",
                "module_docstring",
                "placeholder_docstring",
                "missing_annotation",
                "module_import",
            },
        )
        self.assertTrue(all(isinstance(value, list) for value in results.values()))

    def test_generate_report_limits_and_counts(self):
        issues = [
            QualityIssue(file="f.py", line=i, rule="r", message="msg{}".format(i)) for i in range(7)
        ]
        checker = CodeQualityChecker(self.root)
        report = checker.generate_report({"r": issues, "empty": []})
        self.assertIn("r: 7", report)
        self.assertIn("empty: passed", report)
        self.assertIn("msg0", report)
        self.assertIn("msg4", report)
        self.assertNotIn("msg5", report)
        self.assertIn("... 还有 2 个问题", report)
        self.assertIn("总计: 7 个问题", report)

    def test_get_checker_caches_by_project_dir(self):
        other = tempfile.mkdtemp(prefix="xhm_cq_other_")
        self.addCleanup(shutil.rmtree, other, True)
        first = cq.get_checker(self.root)
        self.assertIs(cq.get_checker(self.root), first)
        different = cq.get_checker(other)
        self.assertIsNot(first, different)
        cwd_checker = cq.get_checker()
        self.assertEqual(cwd_checker._project_dir, os.getcwd())

    def test_check_code_quality_derives_base_from_path(self):
        sub = os.path.join(self.root, "pkg")
        os.makedirs(sub)
        file_path = _write(self.root, "pkg/mod.py", "")
        fake = mock.Mock()
        fake.run_all_checks.return_value = {}
        with mock.patch.object(cq, "get_checker", return_value=fake) as getter:
            self.assertEqual(cq.check_code_quality(sub), {})
            getter.assert_called_with(sub)
            cq.check_code_quality(file_path)
            getter.assert_called_with(sub)
            cq.check_code_quality(None)
            getter.assert_called_with()

    def test_format_quality_report_uses_global_checker(self):
        fake = mock.Mock()
        fake.generate_report.return_value = "R"
        with mock.patch.object(cq, "get_checker", return_value=fake):
            self.assertEqual(cq.format_quality_report({"r": []}), "R")
        fake.generate_report.assert_called_once_with({"r": []})

    def test_run_all_checks_finds_issues_end_to_end(self):
        body = ["def f(a):"]
        for _ in range(12):
            body.extend(["    if a:", "        pass"])
        body.extend("    x = 1" for _ in range(30))
        source = "\n".join(body + ["y = 1"] * 450) + "\n"
        _write(self.root, "messy.py", source)
        checker = CodeQualityChecker(self.root)
        with mock.patch.object(cq, "annotation_core_files", return_value=["messy.py"]):
            results = checker.run_all_checks()
        self.assertTrue(results["function_length"])
        self.assertTrue(results["file_length"])
        self.assertTrue(results["missing_docstring"])
        self.assertTrue(results["module_docstring"])
        self.assertTrue(results["missing_annotation"])
        self.assertTrue(results["complexity"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
