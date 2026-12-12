#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""``completions/xhm.bash`` 补全行为的回归测试。

这些测试在真实的 bash 里 source 补全脚本，喂入 ``COMP_WORDS`` /
``COMP_CWORD`` 后调用 ``_xhm_completions``，逐行读出 ``COMPREPLY``，从而锁住
补全候选集合与前缀过滤行为。覆盖：

- 顶层空前缀 = ``xhm help --commands`` 的命令表 + ``--help --json``；
- 顶层前缀过滤（``rem`` → ``remote``）；
- 各一级子命令的参数/子命令补全（``remote``、``remote clean``、``search``、
  ``monitor``、``help``）；
- ``xhm help --commands`` 输出为空时回退 ``help version``。

测试不依赖网络、不调用真实 ``xhm``、不依赖当前目录：脚本路径按本文件位置
解析；bash 缺失时跳过。
"""

import os
import shlex
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPLETION_SCRIPT = os.path.join(REPO_ROOT, "completions", "xhm.bash")

# 模拟 ``xhm help --commands`` 的命令表（只用于测试，与生产目录解耦）。
STUB_COMMANDS = (
    "remote search monitor beifen sync query sql help version config env "
    "doctor services code_quality dpzs chq"
)


def _build_script(commands, words, cword):
    """拼出一次补全调用的 bash 脚本。

    ``commands`` 为 None 时让 ``xhm`` 桩不输出任何内容，用来验证回退逻辑。
    """
    if commands is None:
        xhm_stub = "xhm() { :; }\n"
    else:
        xhm_stub = "xhm() { printf '%s\\n' " + shlex.quote(commands) + "; }\n"
    words_literal = " ".join(shlex.quote(word) for word in words)
    return (
        "#!/bin/bash\n"
        # 覆盖真实补全注册，避免 source 时触碰交互式 shell 状态。
        "complete() { :; }\n"
        + xhm_stub
        + "source %s\n" % shlex.quote(COMPLETION_SCRIPT)
        + "COMP_WORDS=( %s )\n" % words_literal
        + "COMP_CWORD=%d\n" % cword
        + "_xhm_completions\n"
        + 'for _xhm_item in "${COMPREPLY[@]}"; do\n'
        + '    printf "%s\\n" "${_xhm_item}"\n'
        + "done\n"
    )


class BashCompletionTest(unittest.TestCase):
    """通过真实 bash 校验 ``_xhm_completions`` 的候选输出。"""

    def setUp(self):
        if shutil.which("bash") is None:
            self.skipTest("bash 不可用，跳过补全脚本测试")

    def _complete(self, words, cword, commands=STUB_COMMANDS):
        """跑一次补全，返回 ``COMPREPLY`` 元素列表（保持输出顺序）。"""
        script = _build_script(commands, words, cword)
        with tempfile.TemporaryDirectory() as tmp_dir:
            script_path = os.path.join(tmp_dir, "complete_case.sh")
            with open(script_path, "w", encoding="utf-8") as handle:
                handle.write(script)
            proc = subprocess.run(
                ["bash", script_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                timeout=30,
            )
        if proc.returncode != 0:
            self.fail("补全脚本执行失败（rc=%d）：%s" % (proc.returncode, proc.stderr.strip()))
        return proc.stdout.splitlines()

    def test_top_level_empty_prefix_lists_all_commands(self):
        """顶层空前缀应给出整张命令表，外加 --help / --json。"""
        result = self._complete(["xhm", ""], 1)
        expected = [*STUB_COMMANDS.split(), "--help", "--json"]
        self.assertEqual(sorted(result), sorted(expected))

    def test_top_level_prefix_filters_commands(self):
        """顶层前缀过滤：输入 rem 只应补出 remote。"""
        self.assertEqual(self._complete(["xhm", "rem"], 1), ["remote"])

    def test_remote_subcommands(self):
        """xhm remote <TAB> 补全 remote 的子命令集合。"""
        result = self._complete(["xhm", "remote", ""], 2)
        self.assertEqual(
            sorted(result),
            sorted(["cmd", "cfg", "fetch", "copy", "clean", "archive"]),
        )

    def test_remote_clean_options(self):
        """xhm remote clean <TAB> 补全 clean 的选项 --yes / -y。"""
        result = self._complete(["xhm", "remote", "clean", ""], 3)
        self.assertEqual(sorted(result), sorted(["--yes", "-y"]))

    def test_search_options(self):
        """xhm search <TAB> 补全 --recent / --json。"""
        result = self._complete(["xhm", "search", ""], 2)
        self.assertEqual(sorted(result), sorted(["--recent", "--json"]))

    def test_monitor_options(self):
        """xhm monitor <TAB> 补全 8 个监控选项。"""
        result = self._complete(["xhm", "monitor", ""], 2)
        self.assertEqual(
            sorted(result),
            sorted(
                [
                    "--all",
                    "--no-console",
                    "--with-log",
                    "--json",
                    "-jar",
                    "-nginx",
                    "-redis",
                    "-nacos",
                ]
            ),
        )
        self.assertEqual(len(result), 8)

    def test_help_options(self):
        """xhm help <TAB> 补全 --help / --json。"""
        result = self._complete(["xhm", "help", ""], 2)
        self.assertEqual(sorted(result), sorted(["--help", "--json"]))

    def test_falls_back_when_command_catalog_empty(self):
        """xhm help --commands 为空时回退 help version，不让补全空转。"""
        result = self._complete(["xhm", ""], 1, commands=None)
        self.assertEqual(sorted(result), sorted(["help", "version", "--help", "--json"]))


if __name__ == "__main__":
    unittest.main()
