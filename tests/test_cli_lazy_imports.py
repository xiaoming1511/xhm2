#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CLI 冷启动路径的惰性导入回归测试。

锁定三件事：

- ``xhm version`` / ``xhm --help`` 冷启动不加载 ``typing`` / ``dataclasses`` /
  ``json`` / ``inspect``，也不加载 ``xhm.search_args`` 与任何业务模块
  （``modules`` / ``menus`` / ``common.utils`` / ``yaml`` 等）；
- ``common.cli.CommandHandler`` 仍可通过 ``from common.cli import CommandHandler``
  取到，且只在首次访问时加载 ``typing``、随后缓存；未知属性仍抛 AttributeError；
- ``common.text.align_stdio_encoding`` 仍吞掉 ``reconfigure`` 抛出的编码类异常，
  不因移除 ``contextlib`` 改变行为。
"""

import os
import subprocess
import sys
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common import text as common_text


def _probe(code: str) -> subprocess.CompletedProcess[bytes]:
    """在全新解释器中执行探针脚本。"""
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
    )


class ColdStartLazyImportTest(unittest.TestCase):
    """冷启动子进程的 sys.modules 快照断言。"""

    PRINTED = {
        "version": "from xhm import __main__; rc = __main__.main(['version'])",
        "--help": "from xhm import __main__; rc = __main__.main(['--help'])",
    }

    def test_cold_path_loads_no_typing_dataclasses_json_or_business_modules(self):
        banned = (
            "typing",
            "dataclasses",
            "json",
            "inspect",
            "xhm.search_args",
            "common.log_search",
            "common.framework_config",
            "common.ansible_ops",
            "common.utils",
            "yaml",
        )
        for name, invocation in self.PRINTED.items():
            with self.subTest(path=name):
                code = "\n".join(
                    [
                        "import sys",
                        invocation,
                        "if rc not in (0, 2):",
                        "    raise SystemExit('bad rc: %r' % (rc,))",
                        "banned = %r" % (banned,),
                        "loaded = [m for m in banned if m in sys.modules]",
                        "business = [m for m in sys.modules"
                        " if m == 'modules' or m.startswith('modules.')"
                        " or m == 'menus' or m.startswith('menus.')]",
                        "if loaded or business:",
                        "    raise SystemExit('unexpected eager imports: %r %r' % (loaded, business))",
                    ]
                )
                proc = _probe(code)
                self.assertEqual(
                    proc.returncode,
                    0,
                    "冷启动惰性导入回归: {!r}".format(
                        proc.stderr.decode("utf-8", "replace")[-500:]
                    ),
                )


class CliLazyTypingTest(unittest.TestCase):
    """``common.cli`` 的 typing 导入与 ``CommandHandler`` 兼容访问。"""

    def test_import_cli_does_not_load_typing_until_handler_alias_accessed(self):
        code = "\n".join(
            [
                "import sys",
                "import common.cli",
                "if 'typing' in sys.modules:",
                "    raise SystemExit('typing loaded on import')",
                "from common.cli import CommandHandler",
                "if 'typing' not in sys.modules:",
                "    raise SystemExit('typing not loaded on CommandHandler access')",
                "if 'CommandHandler' not in common.cli.__dict__:",
                "    raise SystemExit('CommandHandler not cached')",
                "if common.cli.CommandHandler is not CommandHandler:",
                "    raise SystemExit('CommandHandler identity mismatch')",
                "try:",
                "    common.cli.definitely_missing_attr",
                "except AttributeError:",
                "    pass",
                "else:",
                "    raise SystemExit('missing attr did not raise')",
            ]
        )
        proc = _probe(code)
        self.assertEqual(
            proc.returncode,
            0,
            "common.cli 惰性 CommandHandler 回归: {!r}".format(
                proc.stderr.decode("utf-8", "replace")[-500:]
            ),
        )


class AlignStdioEncodingTest(unittest.TestCase):
    """common.text.align_stdio_encoding：异常抑制语义保持不变。"""

    def test_reconfigure_exception_is_suppressed_and_next_stream_continues(self):
        calls: list[str] = []

        def failing_reconfigure(**_kwargs: object) -> None:
            calls.append("first")
            raise ValueError("bad encoding")

        def ok_reconfigure(**_kwargs: object) -> None:
            calls.append("second")

        first = types.SimpleNamespace(encoding="utf-8", reconfigure=failing_reconfigure)
        second = types.SimpleNamespace(encoding="utf-8", reconfigure=ok_reconfigure)
        with (
            mock.patch.object(sys, "stdout", first),
            mock.patch.object(sys, "stderr", second),
        ):
            common_text.align_stdio_encoding("gbk")
        self.assertEqual(calls, ["first", "second"])

    def test_stream_without_reconfigure_is_skipped(self):
        calls: list[str] = []

        def ok_reconfigure(**_kwargs: object) -> None:
            calls.append("called")

        plain = types.SimpleNamespace(encoding="utf-8")
        stream = types.SimpleNamespace(encoding="utf-8", reconfigure=ok_reconfigure)
        with (
            mock.patch.object(sys, "stdout", plain),
            mock.patch.object(sys, "stderr", stream),
        ):
            common_text.align_stdio_encoding("gbk")
        self.assertEqual(calls, ["called"])


if __name__ == "__main__":
    unittest.main()
