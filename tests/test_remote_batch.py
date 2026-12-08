# -*- coding: utf-8 -*-
"""remote_batch（文件巡检远程批量执行）关键路径测试。

全部远程执行 mock，不连接任何主机：
- 远程命令构造与分段标记；
- Ansible 输出清洗与转义还原；
- 存在 / 不存在 / 目录不可达 / find 失败 / 缺分段 的结果映射。
"""

import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from modules.monitor.file_check_monitor import remote_batch as rb


class RemoteRuleCmdTest(unittest.TestCase):
    def test_rule_cmd_contains_marks_and_quoted_paths(self):
        cmd = rb.remote_rule_cmd(2, "/data/my dir", "*.log")
        self.assertIn("@@XHM_RULE_2@@", cmd)
        self.assertIn("@@XHM_FILE@@", cmd)
        self.assertIn("@@XHM_NODIR@@", cmd)
        self.assertIn("@@XHM_ERR@@", cmd)
        self.assertIn("'/data/my dir'", cmd)
        self.assertIn("'*.log'", cmd)
        # find 的退出码必须被检查，避免把权限错误当成「0 个文件」
        self.assertIn("$?", cmd)

    def test_build_batch_cmd_joins_rules(self):
        cmd = rb.build_batch_cmd([(0, "/a", "*"), (1, "/b", "x*")])
        self.assertEqual(cmd.count("@@XHM_RULE_0@@"), 1)
        self.assertEqual(cmd.count("@@XHM_RULE_1@@"), 1)
        self.assertIn(" ; ", cmd)


class CleanOutputLineTest(unittest.TestCase):
    def test_strips_ansible_list_prefix_quotes_and_trailing_comma(self):
        self.assertEqual(
            rb._clean_output_line('- "@@XHM_FILE@@/tmp/a.log",'), "@@XHM_FILE@@/tmp/a.log"
        )
        self.assertEqual(rb._clean_output_line('  "@@XHM_RULE_0@@"  '), "@@XHM_RULE_0@@")
        self.assertEqual(rb._clean_output_line(""), "")


class ParseBatchOutputTest(unittest.TestCase):
    def test_parses_files_nodir_and_error(self):
        out = "\n".join(
            [
                "@@XHM_RULE_0@@",
                "@@XHM_FILE@@/data/a.log",
                "@@XHM_FILE@@/data/b.log",
                "@@XHM_RULE_1@@",
                "@@XHM_NODIR@@",
                "@@XHM_RULE_2@@",
                "@@XHM_ERR@@find: permission denied",
            ]
        )
        result = rb.parse_batch_output(out)
        self.assertEqual(result[0]["files"], ["/data/a.log", "/data/b.log"])
        self.assertTrue(result[1]["nodir"])
        self.assertIn("permission denied", result[2]["error"])

    def test_restores_escaped_newlines_and_keeps_backslash_paths(self):
        # Ansible debug 把换行转成字面 \\n，反斜杠路径会被写成 \\\\ 序列
        out = "@@XHM_RULE_0@@\\n@@XHM_FILE@@/data/foo\\\\name.log\\n@@XHM_FILE@@/data/b.log"
        result = rb.parse_batch_output(out)
        self.assertEqual(result[0]["files"], ["/data/foo\\name.log", "/data/b.log"])

    def test_lines_before_first_mark_are_ignored(self):
        result = rb.parse_batch_output(
            "noise\n@@XHM_FILE@@/ignored\n@@XHM_RULE_3@@\n@@XHM_FILE@@/ok"
        )
        self.assertEqual(list(result), [3])
        self.assertEqual(result[3]["files"], ["/ok"])

    def test_empty_output_returns_empty_mapping(self):
        self.assertEqual(rb.parse_batch_output(""), {})
        self.assertEqual(rb.parse_batch_output("just noise"), {})


class CheckRemoteBatchTest(unittest.TestCase):
    def setUp(self):
        self.items = [
            (0, {"check_dir": "/data", "pattern": "*.log"}),
            (1, {"check_dir": "/data", "pattern": "*.txt"}),
        ]

    def test_failure_maps_every_rule_to_error(self):
        with mock.patch.object(rb, "run_command_on", return_value=(False, "ssh down")):
            result = rb.check_remote_batch("host1", self.items)
        self.assertEqual(set(result), {0, 1})
        for _index, (_files, err) in result.items():
            self.assertIsNotNone(err)
            self.assertIn("ssh down", err)

    def test_empty_sections_reports_marker_missing(self):
        with mock.patch.object(rb, "run_command_on", return_value=(True, "PLAY RECAP ok=1")):
            result = rb.check_remote_batch("host1", self.items)
        self.assertIn("未出现分段标记", result[0][1])

    def test_maps_each_rule_result(self):
        out = "\n".join(
            [
                "@@XHM_RULE_0@@",
                "@@XHM_FILE@@/data/a.log",
                "@@XHM_RULE_1@@",
                "@@XHM_NODIR@@",
            ]
        )
        with mock.patch.object(rb, "run_command_on", return_value=(True, out)) as runner:
            result = rb.check_remote_batch("host1", self.items, quiet=True)
        self.assertEqual(result[0], (["/data/a.log"], None))
        self.assertIn("目录不可达", result[1][1])
        runner.assert_called_once()
        self.assertTrue(runner.call_args.kwargs["quiet"])

    def test_missing_section_reports_rule_without_output(self):
        out = "@@XHM_RULE_0@@\n@@XHM_FILE@@/data/a.log"
        with mock.patch.object(rb, "run_command_on", return_value=(True, out)):
            result = rb.check_remote_batch("host1", self.items)
        self.assertEqual(result[1][0], [])
        self.assertIn("未获取到远程输出", result[1][1])

    def test_find_error_in_section_maps_to_error(self):
        out = "@@XHM_RULE_0@@\n@@XHM_ERR@@find: no permission\n@@XHM_RULE_1@@\n@@XHM_NODIR@@"
        with mock.patch.object(rb, "run_command_on", return_value=(True, out)):
            result = rb.check_remote_batch("host1", self.items)
        self.assertIn("远程 find 执行失败", result[0][1])
        self.assertIn("no permission", result[0][1])


if __name__ == "__main__":
    unittest.main()
