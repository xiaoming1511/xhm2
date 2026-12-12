#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第六轮评审的回归用例（配置×白名单一致性 / shell 加固 / 回滚三态 / 性能项）。

用例只做**文本与纯函数**校验，不执行 ssh/scp/ansible：CI 与开发机上没有
生产主机，执行类断言放在手工冒烟（见 .workbuddy/memory 的当日记录）。
"""

import argparse
import datetime
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


def _read(rel_path):
    with open(os.path.join(REPO_ROOT, rel_path), "r", encoding="utf-8") as handle:
        return handle.read()


def _code_only(text):
    """去掉整行注释，避免注释里引用的旧写法被断言误伤。"""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


class ConfigWhitelistConsistencyTest(unittest.TestCase):
    """P1-1：任务 output_path 必须通过白名单，且写侧与告警读侧指向同一处。"""

    def setUp(self):
        from modules.sql.execute_sql import task_preparer

        self.prep = task_preparer
        self.params = {
            "today": "2026-11-15",
            "tomorrow": "2026-11-16",
            "now": "2026-11-15_0900",
            "month_first_day": "2026-11-01",
        }

    def _all_tasks(self):
        import json

        paths = [
            "modules/sql/execute_sql/clickhouse/clickhoust_config.json",
            "modules/sql/execute_sql/gongdan.json",
        ]
        for rel in paths:
            with open(os.path.join(REPO_ROOT, rel), encoding="utf-8") as handle:
                tasks = json.load(handle)
            for index, task in enumerate(tasks if isinstance(tasks, list) else [tasks]):
                yield rel, index, task

    def test_every_task_output_passes_whitelist(self):
        """仓库自带配置不能被自己的白名单拒绝（原状态：3 条全被拒）。"""
        from common.path_validator import validate_path_whitelist
        from modules.sql.execute_sql.config import ALLOWED_OUTPUT_DIRS

        for rel, index, task in self._all_tasks():
            rendered = self.prep._render_output_path(index, task, self.params)
            self.assertTrue(
                validate_path_whitelist(rendered, ALLOWED_OUTPUT_DIRS, "test"),
                "{} 任务 #{} 的 output_path 未通过白名单: {}".format(rel, index + 1, rendered),
            )

    def test_config_has_no_legacy_project_path(self):
        """/projects/xhm（旧部署名）不能再出现在任务配置里。"""
        for rel, _index, task in self._all_tasks():
            self.assertNotIn("/projects/xhm/", str(task.get("output_path")), rel)

    def test_ato_write_and_read_are_same_file(self):
        """ClickHouse 任务写 ato.txt，告警 ato_fail 读它 —— 必须是同一路径。"""
        import json

        from common.paths import get_repo_root

        tasks = json.loads(_read("modules/sql/execute_sql/clickhouse/clickhoust_config.json"))
        written = self.prep._render_output_path(0, tasks[0], self.params)
        config = json.loads(_read("modules/alert/sendsms/config.json"))
        read_side = os.path.join(get_repo_root(), config["alert_rules"]["ato_fail"]["log_path"])
        self.assertEqual(
            os.path.normcase(os.path.abspath(written)), os.path.normcase(os.path.abspath(read_side))
        )


class ShellScriptHardeningTest(unittest.TestCase):
    """P1-2 / P3-14：脚本不再写死部署名、失败不静默、编码统一 UTF-8。"""

    HARDENED = [
        "modules/monitor/gonghao/cpLog4week.sh",
        "modules/monitor/gonghao/cpftp.sh",
        "modules/monitor/nginx_max/nginx_max.sh",
        "modules/sql/execute_sql/temp.sh",
    ]

    def test_no_legacy_project_path(self):
        for rel in self.HARDENED:
            self.assertNotIn("/projects/xhm/", _read(rel), rel)

    def test_derives_repo_root_from_script_location(self):
        for rel in self.HARDENED:
            text = _read(rel)
            self.assertIn('dirname "${BASH_SOURCE[0]}"', text, rel)

    def test_no_silent_failure(self):
        """至少启用 -u 与 pipefail；需要容错单台主机的脚本不许用 -e。"""
        for rel in self.HARDENED:
            text = _code_only(_read(rel))
            self.assertRegex(text, r"(?m)^set -[a-z]*u[a-z]*\s", rel)
            self.assertRegex(text, r"(?m)^set -[a-z]*\s+pipefail", rel)

    def test_nginx_does_not_use_set_e(self):
        """nginx 告警必须容忍单台 ssh 失败，加 -e 会让整轮告警消失。"""
        text = _code_only(_read("modules/monitor/nginx_max/nginx_max.sh"))
        self.assertNotRegex(text, r"(?m)^set -[a-z]*e")

    def test_script_files_are_utf8(self):
        for rel in [*self.HARDENED, "bin/ansible-global/install.sh"]:
            with open(os.path.join(REPO_ROOT, rel), "rb") as handle:
                handle.read().decode("utf-8")  # 抛 UnicodeDecodeError 即失败

    def test_upload_guards_empty_output(self):
        """cpLog4week：7 天全缺时不许上传空文件。

        OCR 批次二十七：批次二十六把聚合改为临时文件 + mv 原子替换，
        空文件守卫相应从 output_file 前移到 tmp_file（语义等价：上传
        前聚合结果为空即 exit 1），断言同步更新。
        """
        text = _read("modules/monitor/gonghao/cpLog4week.sh")
        self.assertIn('[ ! -s "${tmp_file}" ]', text)
        self.assertIn("exit 1", text)
        self.assertIn("BatchMode=yes", text)

    def test_cpftp_fails_when_source_missing(self):
        text = _read("modules/monitor/gonghao/cpftp.sh")
        self.assertIn('[ ! -f "${src}" ]', text)
        self.assertIn("exit 1", text)

    def test_temp_sh_keeps_password_out_of_argv(self):
        """ClickHouse 口令只走 CLICKHOUSE_PASSWORD env，不再用 --password。"""
        text = _code_only(_read("modules/sql/execute_sql/temp.sh"))
        self.assertNotIn("--password", text)
        self.assertIn('CLICKHOUSE_PASSWORD="${CH_PASSWORD}"', text)

    def test_temp_sh_writes_atomically(self):
        """两条 SQL 都成功才替换正式文件。"""
        text = _read("modules/sql/execute_sql/temp.sh")
        self.assertIn("TMP_OUT=", text)
        self.assertIn('mv -f "${TMP_OUT}" "${OUTPUT_FILE}"', text)


class RollbackTriStateTest(unittest.TestCase):
    """P2-7：回滚失败不能再伪装成「本来没有备份」。"""

    def test_three_states(self):
        from modules.deploy.beifen import beifen_deploy as beifen

        cases = {
            (True, "NO_BACKUP\n"): "NO_BACKUP",
            (True, "OK\n"): "OK",
            (True, "RESTORE_FAILED\n"): "RESTORE_FAILED",
            (False, ""): "RESTORE_FAILED",  # SSH 不可达按最坏情况报
        }
        for result, expected in cases.items():
            with mock.patch.object(beifen, "run_remote_command", return_value=result):
                self.assertEqual(
                    beifen._restore_from_backup("10.0.0.1", "/b", "/t", "u"),
                    expected,
                    "返回值 {} 应判为 {}".format(result, expected),
                )

    def test_remote_command_uses_if_elif_else(self):
        from modules.deploy.beifen import beifen_deploy as beifen

        with mock.patch.object(beifen, "run_remote_command", return_value=(True, "OK")) as patched:
            beifen._restore_from_backup("h", "/b.jar", "/t.jar", "u")
        cmd = patched.call_args[0][1]
        self.assertIn("if [ ! -f", cmd)
        self.assertIn("elif cp -f", cmd)
        self.assertIn("else echo RESTORE_FAILED", cmd)
        # 旧写法 && / || 无法区分「无备份」与「恢复失败」
        self.assertNotIn("|| echo", cmd)

    def test_failure_message_points_to_right_cause(self):
        source = _read("modules/deploy/beifen/beifen_deploy.py")
        self.assertIn("备份存在但回滚失败", source)
        self.assertIn("备份文件不存在", source)


class NacosResultAtomicWriteTest(unittest.TestCase):
    """P2-5：巡检结果改原子写，避免下游读到半截 JSON。"""

    def test_atomic_and_parseable(self):
        import json

        from modules.monitor.check_nacos import check_nacos as nacos

        work = tempfile.mkdtemp(prefix="xhm_test_r6_nacos_")
        self.addCleanup(shutil.rmtree, work, True)
        original = nacos.LOG_DIR
        nacos.LOG_DIR = work
        try:
            nacos.write_results(
                [
                    ("2026-11-15 09:00:00", "a", "10.0.0.1", 1),
                    ("2026-11-15 09:00:00", "b", "10.0.0.2", 0),
                ]
            )
        finally:
            nacos.LOG_DIR = original

        path = os.path.join(work, "check_nacos_server_temp.txt")
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            json.loads(line)  # 半截 JSON 会在这里抛
        leftovers = [n for n in os.listdir(work) if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])


class InventoryCacheTest(unittest.TestCase):
    """P2-3：清单在进程内只解析一次，且清单改动后缓存失效。"""

    def test_cache_hits_and_invalidates(self):
        from common import inventory_parser as parser

        work = tempfile.mkdtemp(prefix="xhm_test_r6_inv_")
        self.addCleanup(shutil.rmtree, work, True)
        path = os.path.join(work, "hosts.yml")

        def write(group):
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(
                    "all:\n  children:\n    {g}:\n      hosts:\n"
                    "        h1:\n          ansible_host: 1.1.1.1\n".format(g=group)
                )

        write("g1")
        cached_stat = os.stat(path)
        self.assertEqual(list(parser._yaml_group_nodes(path)), ["g1"])
        self.assertEqual(list(parser._yaml_group_nodes(path)), ["g1"])  # 命中缓存

        write("g2")
        # 显式把 mtime 设到首次解析之后 2 秒：CI 文件系统时钟粒度较粗时，
        # write 后紧跟 os.utime(path, None) 可能落在同一刻度，缓存键
        # (st_mtime_ns, st_size) 不变，会误命中旧缓存（PR #6 偶发失败）。
        os.utime(path, ns=(cached_stat.st_atime_ns, cached_stat.st_mtime_ns + 2_000_000_000))
        self.assertEqual(list(parser._yaml_group_nodes(path)), ["g2"])

    def test_missing_file_returns_empty(self):
        from common import inventory_parser as parser

        self.assertEqual(parser._yaml_group_nodes("/no/such/hosts.yml"), {})


class DeployWorkerAlignmentTest(unittest.TestCase):
    """P2-6：上传并发度必须取配置，不能再硬编码。"""

    def test_no_hardcoded_workers(self):
        source = _read("modules/deploy/beifen/beifen_deploy.py")
        self.assertNotIn("ThreadPoolExecutor(max_workers=4)", source)
        self.assertIn("max_workers=_get_parallel_max_workers()", source)


class ExitCodePassthroughTest(unittest.TestCase):
    """P3-10：run_command_rc 透传真实退出码，ansible 侧不再压成 1。"""

    def test_rc_passthrough(self):
        from common import utils

        rc, _out, _err = utils.run_command_rc([sys.executable, "-c", "raise SystemExit(3)"])
        self.assertEqual(rc, 3)

        ok, _out, _err = utils.run_command([sys.executable, "-c", "raise SystemExit(3)"])
        self.assertFalse(ok)

    def test_missing_binary_is_minus_one(self):
        from common import utils

        rc, _out, _err = utils.run_command_rc(["/nonexistent/xhm_bin_xyz"])
        self.assertEqual(rc, -1)

    def test_ansible_ops_passes_rc_through(self):
        self.assertIn("run_command_rc", _read("common/ansible_ops.py"))
        self.assertNotIn("return 0 if ok else 1", _read("common/ansible_ops.py"))


class ProcessNameQuoteTest(unittest.TestCase):
    """P3-8：进程名用 shlex.quote，不再用黑名单过滤。"""

    def _build(self, process_name):
        from common import inventory_monitoring as monitoring
        from common import utils

        captured = {}

        def fake(host, cmd, user=None):
            captured["cmd"] = cmd
            return True, "1234\n"

        with mock.patch.object(utils, "run_remote_command", side_effect=fake):
            monitoring.check_remote_process("10.0.0.1", process_name, user="w")
        return captured["cmd"]

    def test_metacharacters_are_quoted(self):
        cmd = self._build("nginx; rm -rf /tmp/x")
        self.assertEqual(cmd, "pgrep -f 'nginx; rm -rf /tmp/x'")

    def test_single_quote_is_escaped(self):
        cmd = self._build("it's a proc")
        self.assertIn("'\"'\"'", cmd)  # shlex 的标准单引号转义

    def test_newline_cannot_break_out(self):
        cmd = self._build("nginx\nrm -rf /tmp/x")
        self.assertTrue(cmd.startswith("pgrep -f '"))
        # 换行必须落在单引号内部（在 shell 里是字面量，不构成新命令）
        body = cmd[len("pgrep -f '") :]
        self.assertNotIn("'", body.rstrip("'"))

    def test_no_blacklist_regex(self):
        source = _code_only(_read("common/inventory_monitoring.py"))
        self.assertNotIn("re.sub(", source)


class PasswordFingerprintTest(unittest.TestCase):
    """P3-9：口令指纹不再输出（可离线验证的 oracle）。"""

    def test_no_sha256_in_log(self):
        from modules.tools import del_redis

        with mock.patch.object(del_redis, "safe_print") as printer:
            del_redis._log_password_source("3", "XHM_REDIS_PASSWORD", "s3cret-value")
        message = " ".join(str(call[0][0]) for call in printer.call_args_list)
        self.assertNotIn("sha256", message)
        self.assertIn("长度=12", message)

    def test_hashlib_import_removed(self):
        self.assertNotIn("import hashlib", _read("modules/tools/del_redis.py"))


class AuditDirPermissionTest(unittest.TestCase):
    """P3-12：审计目录 0700。"""

    @unittest.skipIf(os.name == "nt", "Windows 的 chmod 只切换只读位")
    def test_dir_is_0700(self):
        import common.audit as audit

        work = tempfile.mkdtemp(prefix="xhm_test_r6_audit_")
        self.addCleanup(shutil.rmtree, work, True)
        target = os.path.join(work, "audit")
        with mock.patch.object(audit, "audit_dir", return_value=target):
            path = audit._audit_file()
        mode = stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode)
        self.assertEqual(mode, 0o700)


class InteractiveModeGuardTest(unittest.TestCase):
    """P3-11：非 TTY 拒绝交互模式，避免 EOFError 死循环。"""

    def test_rejects_non_tty(self):
        from common.exceptions import ValidationError
        from modules.deploy.run_ansible import run_ansible

        original = sys.stdin
        sys.stdin = io.StringIO("1\n")
        try:
            with self.assertRaises(ValidationError):
                run_ansible._run_interactive_mode({})
        finally:
            sys.stdin = original

    def test_eof_error_no_longer_swallowed(self):
        source = _read("modules/deploy/run_ansible/run_ansible.py")
        self.assertIn("except (KeyboardInterrupt, EOFError)", source)


class RuntimeArtifactIgnoredTest(unittest.TestCase):
    """运行态产物（含真实业务数据）不得留在 Git 索引里。"""

    def test_gitignore_covers_monitor_outputs(self):
        text = _read(".gitignore")
        self.assertIn("modules/monitor/ato_monitor/ato.txt", text)
        self.assertIn("modules/monitor/gonghao/**/gaopin*.txt", text)


class EmptyRulesFailClosedTest(unittest.TestCase):
    """第七轮：0 条启用规则不能报成功（会覆盖当天结果并让 cron 认为通过）。"""

    def _run_with(self, rules):
        import json
        from unittest import mock

        from modules.monitor.file_check_monitor import check_files

        work = tempfile.mkdtemp(prefix="xhm_test_r7_rules_")
        self.addCleanup(shutil.rmtree, work, True)
        cfg = os.path.join(work, "config.json")
        with open(cfg, "w", encoding="utf-8") as handle:
            json.dump(rules, handle, ensure_ascii=False)

        with (
            mock.patch.object(sys, "argv", ["check_files.py", cfg, "--json"]),
            mock.patch("modules.monitor.file_check_monitor.output_store.write_results") as writer,
        ):
            with self.assertRaises(SystemExit) as ctx:
                check_files.main()
        return ctx.exception.code, writer

    def test_empty_array_exits_nonzero_and_skips_write(self):
        code, writer = self._run_with([])
        self.assertEqual(code, 2)
        writer.assert_not_called()  # 不覆盖当天已有结果

    def test_all_disabled_exits_nonzero(self):
        code, writer = self._run_with([{"enabled": False, "name": "x"}])
        self.assertEqual(code, 2)
        writer.assert_not_called()

    def test_normal_rule_still_runs(self):
        """有启用规则时不能误伤：应正常走到写结果。"""
        import json
        from unittest import mock

        from modules.monitor.file_check_monitor import check_files

        work = tempfile.mkdtemp(prefix="xhm_test_r7_ok_")
        self.addCleanup(shutil.rmtree, work, True)
        cfg = os.path.join(work, "config.json")
        with open(cfg, "w", encoding="utf-8") as handle:
            json.dump(
                [
                    {
                        "enabled": True,
                        "name": "t",
                        "app_name": "T",
                        "target": "",
                        "check_dir": work,
                        "pattern": "NOPE_{date}*.dat",
                        "date_days_ago": 0,
                        "expected": 0,
                        "operator": "==",
                    }
                ],
                handle,
                ensure_ascii=False,
            )

        with (
            mock.patch.object(sys, "argv", ["check_files.py", cfg, "--json"]),
            mock.patch(
                "modules.monitor.file_check_monitor.output_store.write_results",
                return_value=os.path.join(work, "out.txt"),
            ) as writer,
        ):
            with self.assertRaises(SystemExit):
                check_files.main()
        writer.assert_called_once()


class DmlAuditFailClosedTest(unittest.TestCase):
    """第七轮：审计日志不可用时拒绝执行 DML（不做无留痕的数据变更）。"""

    def test_write_returns_bool_and_sets_0600(self):
        from modules.sql.sql_dml import dml_runner

        work = tempfile.mkdtemp(prefix="xhm_test_r7_audit_")
        self.addCleanup(shutil.rmtree, work, True)
        path = os.path.join(work, "sql_dml.log")
        ok = dml_runner.write_audit_log(
            path,
            "b",
            1,
            1,
            "a.sql",
            "LOW",
            True,
            1,
            2,
            0.1,
            "",
            False,
            False,
            "DELETE FROM t WHERE id=1",
        )
        self.assertTrue(ok)
        self.assertTrue(os.path.isfile(path))
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_ensure_writable_ok(self):
        from modules.sql.sql_dml import dml_runner

        work = tempfile.mkdtemp(prefix="xhm_test_r7_audit2_")
        self.addCleanup(shutil.rmtree, work, True)
        ok, err = dml_runner.ensure_audit_writable(os.path.join(work, "x.log"))
        self.assertTrue(ok, err)

    def test_ensure_writable_reports_reason(self):
        from modules.sql.sql_dml import dml_runner

        with mock.patch("os.makedirs", side_effect=PermissionError("denied")):
            ok, err = dml_runner.ensure_audit_writable("/root/blocked/x.log")
        self.assertFalse(ok)
        self.assertIn("denied", err)

    def test_main_refuses_when_audit_unavailable(self):
        """main() 在审计不可写时必须中止（exit 2），而不是继续删数据。"""
        from modules.sql.sql_dml import __main__ as cli

        with (
            mock.patch.object(cli, "parse_args") as parser,
            mock.patch.object(cli, "collect_sql_files", return_value=["/tmp/a.sql"]),
            mock.patch.object(cli, "acquire_lock", return_value="/tmp/lock"),
            mock.patch.object(
                cli, "ensure_audit_writable", return_value=(False, "审计目录不可写: /tmp")
            ),
            mock.patch.object(cli, "print_header"),
            mock.patch.object(cli, "_process_files") as processor,
            mock.patch.object(cli, "safe_print"),
        ):
            parser.return_value = mock.MagicMock(
                paths=["/tmp"],
                login_path="p",
                database="d",
                charset="utf8mb4",
                json=True,
                no_transaction=False,
            )
            # main 被 @safe_main 包装：内部抛 ValidationError，对外表现为 exit 2
            with self.assertRaises(SystemExit) as ctx:
                cli.main()
        self.assertEqual(ctx.exception.code, 2)
        processor.assert_not_called()  # 关键：没有走到执行阶段


class ConfigCandidateTrustTest(unittest.TestCase):
    """第七轮：可被他人写入的目录里，他人放的配置不得被采用。"""

    def test_permission_matrix(self):
        from common.config_path import _trust_by_mode

        me, other = 1000, 2000
        cases = [
            # (目录 mode, 文件 mode, 文件 uid, 期望)
            # OCR 批次十五：语义收紧——文件属主非本人一律不可信（属主
            # 仍可改写自己的文件）；组写位(0o020)与其他写位同档。
            (0o40755, 0o100644, other, False),  # 私有目录 + 他人的文件
            (0o40755, 0o100644, me, True),  # 私有目录 + 我的文件
            (0o41777, 0o100644, me, True),  # 共享目录 + 我自己的文件
            (0o41777, 0o100644, other, False),  # 共享目录 + 他人的文件
            (0o41777, 0o100666, me, False),  # 我的文件但他人可改写
            (0o41777, 0o100600, me, True),  # 我的文件且不可被他人写
            (0o40770, 0o100666, other, False),  # 组可写：不再放行
            (0o40770, 0o100600, me, False),  # 组可写目录：我的文件也不信任
        ]
        for dir_mode, file_mode, uid, expected in cases:
            self.assertEqual(
                _trust_by_mode(dir_mode, file_mode, uid, me),
                expected,
                "dir={:o} file={:o} uid={}".format(dir_mode, file_mode, uid),
            )

    def test_dir_owner_check(self):
        """OCR：目录属主是他人（私有 0755）时，属主可预置同名文件 → 拒绝。"""
        from common.config_path import _trust_by_mode

        me, other = 1000, 2000
        # 他人私有目录（无组/他人写位）里我的文件：目录属主不可信 → 拒绝
        self.assertFalse(_trust_by_mode(0o40755, 0o100644, me, me, dir_uid=other))
        # root 目录 / 本人目录 → 信任
        self.assertTrue(_trust_by_mode(0o40755, 0o100644, me, me, dir_uid=0))
        self.assertTrue(_trust_by_mode(0o40755, 0o100644, me, me, dir_uid=me))
        # dir_uid 未知（None）时跳过目录属主检查，保持旧行为兼容
        self.assertTrue(_trust_by_mode(0o40755, 0o100644, me, me, dir_uid=None))

    def test_resolve_skips_untrusted_candidate(self):
        """候选存在但不可信时，要回退到下一个目录而不是采用它。"""
        from common import config_path

        work = tempfile.mkdtemp(prefix="xhm_test_r7_cfg_")
        self.addCleanup(shutil.rmtree, work, True)
        name = "only_here.json"
        with open(os.path.join(work, name), "w", encoding="utf-8") as handle:
            handle.write("{}")

        with (
            mock.patch.object(config_path, "config_search_dirs", return_value=[work]),
            mock.patch.object(config_path, "_candidate_is_trusted", return_value=False),
        ):
            from common.exceptions import FileOperationError

            with self.assertRaises(FileOperationError):
                config_path.resolve_config_path(name, label="测试配置")


class AlertTemplateMissingTest(unittest.TestCase):
    """第七轮：规则缺模板时不能 exit 0（cron 会误认为告警正常）。"""

    def test_missing_template_exits_nonzero(self):
        import json

        from modules.alert.sendsms import alert

        work = tempfile.mkdtemp(prefix="xhm_test_r7_tpl_")
        self.addCleanup(shutil.rmtree, work, True)
        cfg = os.path.join(work, "config.json")
        with open(cfg, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "channel": "c",
                    "code": "1",
                    "alert_rules": {
                        "jar_fail": {
                            "log_path": "nothing.txt",
                            "check_field": "status",
                            "operator": "==",
                            "threshold": "0",
                        }
                    },
                    "templates": {},
                },
                handle,
                ensure_ascii=False,
            )

        with mock.patch.object(sys, "argv", ["alert", "-rule", "jar_fail", "-config", cfg]):
            with self.assertRaises(SystemExit) as ctx:
                alert.main()
        self.assertEqual(ctx.exception.code, 2)

    def test_repo_config_has_template_for_every_rule(self):
        """仓库自带配置不能踩到上面那条断言。"""
        import json

        config = json.loads(_read("modules/alert/sendsms/config.json"))
        rules = set(config.get("alert_rules", {}))
        templates = set(config.get("templates", {}))
        self.assertEqual(sorted(rules - templates), [])


class FormatterSuccessTest(unittest.TestCase):
    """第八轮：有错误时 success() 不能把 JSON 翻回 success=true。"""

    def test_success_does_not_mask_error(self):
        from common.output import create_formatter

        fmt = create_formatter(json_mode=True, command="t")
        fmt.error("登录失败")
        fmt.success("巡检完成", data={"x": 1})
        payload = fmt.output_result.__self__._data
        self.assertFalse(payload["success"], "有 errors 时 success 必须是 False")
        self.assertEqual(fmt.output_result(), 1)

    def test_success_without_error_is_success(self):
        from common.output import create_formatter

        fmt = create_formatter(json_mode=True, command="t")
        fmt.success("完成", data={"x": 1})
        self.assertTrue(fmt.output_result.__self__._data["success"])
        self.assertEqual(fmt.output_result(), 0)

    def test_check_nginx_missing_group_exits_nonzero(self):
        # create_formatter 是 main 内的局部导入，只能从 common.output 侧打桩
        from modules.monitor.check_nginx import check_nginx as module

        fmt = mock.MagicMock()
        fmt.output_result.return_value = 1
        with (
            mock.patch.object(module, "_collect_nginx_hosts", return_value=[]),
            mock.patch("common.output.create_formatter", return_value=fmt),
            mock.patch.object(sys, "argv", ["check_nginx.py"]),
        ):
            with self.assertRaises(SystemExit) as ctx:
                module.main()
        self.assertEqual(ctx.exception.code, 1)
        self.assertTrue(fmt.error.called)


class ExitCodePropagationTest(unittest.TestCase):
    """第八轮：失败必须反映在退出码上（多个命令原实现恒返回 0）。"""

    def test_send_sms_failure_exits_nonzero(self):
        from modules.alert.sendsms import send_sms as module

        with (
            mock.patch.object(module, "send_sms", return_value=(False, "gateway down")),
            mock.patch.object(sys, "argv", ["sendsms", "hello", "hsh", "10086123"]),
        ):
            with self.assertRaises(SystemExit) as ctx:
                module.main()
        self.assertNotEqual(ctx.exception.code, 0)

    def test_send_sms_success_exits_zero(self):
        from modules.alert.sendsms import send_sms as module

        with (
            mock.patch.object(module, "send_sms", return_value=(True, "ok")),
            mock.patch.object(sys, "argv", ["sendsms", "hello", "hsh", "10086123"]),
        ):
            with self.assertRaises(SystemExit) as ctx:
                module.main()
        self.assertEqual(ctx.exception.code, 0)

    def test_manage_service_failure_exits_nonzero(self):
        from modules.tools import manage_service

        args = argparse.Namespace(service="jar", action="start", target="a", cluster=None)
        formatter = mock.MagicMock()
        formatter.json_mode = False
        formatter.output_result.return_value = 1
        with (
            mock.patch.object(manage_service, "parse_target_input", return_value="a"),
            mock.patch.object(manage_service, "_execute_ansible", return_value=(False, "err")),
        ):
            with self.assertRaises(SystemExit) as ctx:
                manage_service._run_batch_mode(args, formatter, {})
        self.assertEqual(ctx.exception.code, 1)
        self.assertTrue(formatter.add_error.called)

    def test_manage_service_success_exits_zero(self):
        from modules.tools import manage_service

        args = argparse.Namespace(service="jar", action="status", target="a", cluster=None)
        formatter = mock.MagicMock()
        formatter.json_mode = False
        formatter.output_result.return_value = 0
        with (
            mock.patch.object(manage_service, "parse_target_input", return_value="a"),
            mock.patch.object(manage_service, "_execute_ansible", return_value=(True, "ok")),
        ):
            try:
                manage_service._run_batch_mode(args, formatter, {})
            except SystemExit as exc:
                self.assertEqual(exc.code, 0)
        self.assertFalse(formatter.add_error.called)

    def test_deploy_partial_failure_exits_nonzero(self):
        from modules.deploy.beifen import beifen

        formatter = mock.MagicMock()
        formatter.json_mode = True
        formatter.output_result.return_value = 1
        with self.assertRaises(SystemExit) as ctx:
            beifen._output_deploy_result(
                formatter, (8, 2, 3), datetime.datetime.now(), {"a.jar": ["10.0.0.1"]}
            )
        self.assertEqual(ctx.exception.code, 1)
        self.assertTrue(formatter.add_error.called)

    def test_deploy_full_success_exits_zero(self):
        from modules.deploy.beifen import beifen

        formatter = mock.MagicMock()
        formatter.json_mode = True
        formatter.output_result.return_value = 0
        try:
            beifen._output_deploy_result(
                formatter, (10, 0, 0), datetime.datetime.now(), {"a.jar": ["10.0.0.1"]}
            )
        except SystemExit as exc:
            self.assertEqual(exc.code, 0)
        self.assertFalse(formatter.add_error.called)


class RollbackExitCodeTest(unittest.TestCase):
    """第八轮：回滚的每个分支都要体现在退出码上（原实现恒为 0）。"""

    def _run(self, rollback_result=(0, 0), jar_groups=True, ips=("10.0.0.1",), list_only=False):
        from modules.deploy.beifen import beifen

        raw = {"group_vars": {"jar": {"deploy_base": "/opt/app"}} if jar_groups else {}}
        with (
            mock.patch.object(beifen, "get_raw_inventory", return_value=raw),
            mock.patch.object(beifen, "_resolve_target_ips", return_value=list(ips)),
            mock.patch.object(beifen, "_remote_user", return_value="wasadmin"),
            mock.patch.object(beifen, "acquire_lock", return_value="/tmp/lock"),
            mock.patch.object(beifen, "release_lock"),
            mock.patch.object(beifen, "_get_rollback") as rollback,
        ):
            rollback.return_value.rollback_execute.return_value = rollback_result
            try:
                beifen._main_rollback("jar", True, list_only, None)
                return 0
            except SystemExit as exc:
                return exc.code

    def test_all_restored_is_success(self):
        self.assertEqual(self._run((2, 0)), 0)

    def test_partial_failure_is_error(self):
        self.assertEqual(self._run((1, 3)), 1)

    def test_nothing_restored_is_error(self):
        # 一个都没恢复：主机不可达 / 无备份 / target 不匹配，不能算成功
        self.assertEqual(self._run((0, 0)), 1)

    def test_missing_group_vars_is_error(self):
        self.assertEqual(self._run(jar_groups=False), 1)

    def test_no_targets_is_error(self):
        self.assertEqual(self._run(ips=()), 1)

    def test_list_only_does_not_require_restore(self):
        self.assertEqual(self._run((0, 0), list_only=True), 0)

    def test_rollback_execute_returns_counts(self):
        """rollback_execute 必须把 (restored, fail) 交回调用方。"""
        from modules.deploy.beifen import beifen_rollback as rb

        raw = {"hosts_addr_map": {}, "group_vars": {"jar": {"deploy_base": "/opt"}}}
        with (
            mock.patch.object(rb, "_deploy_mod") as deploy_mod,
            mock.patch.object(rb, "_restore_all", return_value=(2, 1)),
        ):
            deploy_mod._check_ssh_batch.return_value = {"10.0.0.1": True}
            restored, fail = rb.rollback_execute(["10.0.0.1"], raw, "u", list_only=False)
        self.assertEqual((restored, fail), (2, 1))

    def test_no_active_hosts_returns_zero_zero(self):
        from modules.deploy.beifen import beifen_rollback as rb

        raw = {"hosts_addr_map": {}, "group_vars": {"jar": {"deploy_base": "/opt"}}}
        with mock.patch.object(rb, "_deploy_mod") as deploy_mod:
            deploy_mod._check_ssh_batch.return_value = {"10.0.0.1": False}
            self.assertEqual(rb.rollback_execute(["10.0.0.1"], raw, "u"), (0, 0))


class MonitorNoTargetTest(unittest.TestCase):
    """第七轮：监控「一台主机都没监控」不能 exit 0。"""

    def test_returns_message_for_both_branches(self):
        from modules.monitor.process_monitor import monitor as mon

        class FakeFmt:
            def __init__(self):
                self.warnings = []

            def warning(self, message):
                self.warnings.append(message)

        fmt = FakeFmt()
        msg_cluster = mon._warn_nothing_selected(fmt, mock.MagicMock(cluster="nosuch", all=False))
        msg_none = mon._warn_nothing_selected(fmt, mock.MagicMock(cluster=None, all=True))
        self.assertTrue(msg_cluster)
        self.assertTrue(msg_none)
        self.assertEqual(len(fmt.warnings), 2)  # 仍然打印给用户看

    def test_main_raises_after_cleanup(self):
        """报错必须在 _write_temp_results / _close_cluster_loggers 之后。"""
        source = _read("modules/monitor/process_monitor/monitor.py")
        tail = source.split("_close_cluster_loggers()\n", 1)[1]
        self.assertIn("raise utils.ValidationError(nothing_selected)", tail[:400])

    def test_all_branch_without_match_raises(self):
        """--all 但清单没有匹配分组时也要报错（原实现 exit 0）。"""
        import common.utils as utils
        from modules.monitor.process_monitor import monitor as mon

        with self.assertRaises(utils.ValidationError):
            mon._monitor_all_services({}, {"jar_a": []}, {}, "u", {}, False, False)

        with self.assertRaises(utils.ValidationError):
            mon._monitor_all_services(
                {"jar": {"prefix": "jar_"}}, {"web_a": []}, {}, "u", {}, False, False
            )

    def test_all_branch_with_match_still_runs(self):
        """正常匹配不能被误伤。"""
        from modules.monitor.process_monitor import monitor as mon

        calls = []
        with mock.patch.object(
            mon, "monitor_generic_cluster", side_effect=lambda *a, **k: calls.append(a[:2])
        ):
            mon._monitor_all_services(
                {"jar": {"prefix": "jar_"}}, {"jar_a": [{"name": "h1"}]}, {}, "u", {}, False, False
            )
        self.assertEqual(calls, [("jar", "jar_a")])


def _safe_rmtree(path):
    """删除临时目录（Windows 上偶发「句柄未及时释放」，重试几次）。

    告警模块会缓存状态文件路径并建 ``<state>.lock``；若进程内还有句柄未回收，
    ``rmtree`` 会静默失败并留下目录。这里先断开模块缓存，再重试删除。
    """
    import time as _time

    for _ in range(6):
        if not os.path.exists(path):
            return
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            return
        _time.sleep(0.02)


class AlertSendFailureTest(unittest.TestCase):
    """告警末端：短信发不出去必须非零退出，且去重键要撤销以便下一轮重试。"""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_test_sendfail_")
        # addCleanup 后进先出：还原常量 → 断模块缓存 → 删目录
        self.addCleanup(_safe_rmtree, self.work)
        self.addCleanup(self._reset_alert_caches)

        # 直接改 config.STATE_FILE 而不是设环境变量：它是导入期就固化下来的
        # 模块常量（懒加载属性），设 env 对当前进程无效，会导致后面的用例
        # 仍然写第一个用例的目录（表现为「清理后目录又出现」）。
        from modules.alert.sendsms import config as alert_config

        self._old_state_file = getattr(alert_config, "STATE_FILE", None)
        self.state_path = os.path.join(self.work, "state.json")
        alert_config.STATE_FILE = self.state_path
        self.addCleanup(self._restore_state_file)

    @staticmethod
    def _reset_alert_caches():
        """断开告警模块对状态文件的缓存，避免残留句柄/路径指向已删目录。"""
        try:
            from modules.alert.sendsms import alert as A
        except ImportError:
            return
        A._state_cache = None
        A._state_path_cache = None
        A._send_failures.clear()

    def _restore_state_file(self):
        from modules.alert.sendsms import config as alert_config

        alert_config.STATE_FILE = self._old_state_file

    def _prepare(self, template="应用 {app_name} 异常"):
        import time as _time

        from modules.alert.sendsms import alert as A

        A._state_cache = None
        A._state_path_cache = None
        A._send_failures.clear()

        log = os.path.join(self.work, "jar_a.txt")
        with open(log, "w", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "event_time": _time.strftime("%Y-%m-%d %H:%M:%S"),
                        "app_name": "order",
                        "ip": "10.0.0.1",
                        "status": "0",
                    }
                )
                + "\n"
            )
        cfg = {
            "channel": "c",
            "code": "1",
            "fields": [],
            "alert_rules": {
                "jar_fail": {
                    "log_path": log,
                    "check_field": "status",
                    "operator": "==",
                    "threshold": "0",
                }
            },
            "templates": {"jar_fail": template},
        }
        path = os.path.join(self.work, "config.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(cfg, handle)
        return A, path

    def _run_main(self, A, path):
        import sys as _sys

        buffer = io.StringIO()
        with (
            mock.patch.object(
                _sys, "argv", ["alert", "-rule", "jar_fail", "-config", path, "--json"]
            ),
            mock.patch.object(_sys, "stdout", buffer),
        ):
            try:
                A.main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        text = buffer.getvalue()
        payload = json.loads(text[text.find("{") :]) if "{" in text else {}
        return code, payload

    def test_channel_failure_exits_nonzero(self):
        """短信通道挂掉时退出码必须非 0，否则 cron 认为告警已送达。"""
        A, path = self._prepare()
        A.call_send_sms = lambda msg, ch, code: (False, "gateway timeout")
        code, payload = self._run_main(A, path)
        self.assertEqual(code, 1)
        self.assertFalse(payload.get("success"))
        self.assertTrue(payload.get("errors"))

    def test_channel_ok_exits_zero(self):
        A, path = self._prepare()
        A.call_send_sms = lambda msg, ch, code: (True, "ok")
        code, payload = self._run_main(A, path)
        self.assertEqual(code, 0)
        self.assertTrue(payload.get("success"))

    def test_failed_send_drops_dedup_key(self):
        """发送失败不能把键留在状态里，否则本周期内重试全被抑制。"""
        A, path = self._prepare()
        A.call_send_sms = lambda msg, ch, code: (False, "timeout")
        self._run_main(A, path)

        state_path = self.state_path
        saved = {}
        if os.path.exists(state_path):
            with open(state_path, encoding="utf-8") as handle:
                saved = json.load(handle)
        self.assertEqual([k for k in saved if "jar_fail" in k], [])

    def test_template_render_failure_is_recorded(self):
        """模板缺字段同样算「未送达」，不能只打一行日志。"""
        A, path = self._prepare(template="应用 {missing_field} 异常")
        A.call_send_sms = lambda msg, ch, code: (True, "ok")
        code, payload = self._run_main(A, path)
        self.assertEqual(code, 1)
        self.assertTrue(payload.get("errors"))


class DmlFailedExitCodeTest(unittest.TestCase):
    """DML 有失败文件时必须以非零退出（改的是生产数据，不能静默）。"""

    def _summary(self, failed):
        from modules.sql.sql_dml import __main__ as cli

        results = [{"status": "success", "idx": 1, "total": 1, "file": "a.sql"}]
        if failed:
            results.append(
                {"status": "failed", "idx": 2, "total": 2, "file": "b.sql", "error": "boom"}
            )
        fmt = mock.MagicMock()
        fmt.output_result.return_value = 1 if failed else 0
        args = mock.MagicMock(json=True)
        with mock.patch.object(cli, "print_summary"):
            try:
                cli._output_summary(results, 1.0, "/tmp/x.log", "b1", args, fmt)
                return 0, fmt
            except SystemExit as exc:
                return exc.code, fmt

    def test_all_success_exits_zero(self):
        code, fmt = self._summary(False)
        self.assertEqual(code, 0)
        self.assertFalse(fmt.add_error.called)

    def test_partial_failure_exits_nonzero(self):
        code, fmt = self._summary(True)
        self.assertEqual(code, 1)
        self.assertTrue(fmt.add_error.called)


class ExportGuardTest(unittest.TestCase):
    """导出守卫的三条中止路径都要报错，不能 return 后 exit 0。"""

    def setUp(self):
        from common.exceptions import ValidationError
        from modules.sql.execute_sql import execute_sql

        self.module = execute_sql
        self.error = ValidationError

    def test_lock_unavailable_raises(self):
        with self.assertRaises(self.error):
            self.module._guard_export_run(None, "/tmp/x.json", 4, None)

    def test_empty_tasks_raises(self):
        with mock.patch.object(self.module, "_load_tasks", return_value=[]):
            with self.assertRaises(self.error):
                self.module._guard_export_run("/tmp/lock", "/tmp/x.json", 4, None)

    def test_too_many_tasks_raises(self):
        from modules.sql.execute_sql import config as sql_config

        with (
            mock.patch.object(self.module, "_load_tasks", return_value=[{"sql": "SELECT 1"}] * 5),
            mock.patch.object(sql_config, "MAX_TASKS", 2),
            self.assertRaises(self.error),
        ):
            self.module._guard_export_run("/tmp/lock", "/tmp/x.json", 4, None)


class AnsibleBatchExitCodeTest(unittest.TestCase):
    """批量 ansible 失败必须非零退出（原实现无论成败都走 success()）。"""

    def _run(self, ok):
        from modules.deploy.run_ansible import run_ansible as R

        fmt = mock.MagicMock()
        fmt.output_result.return_value = 0 if ok else 1
        args = mock.MagicMock(action="deploy", target="a", jars=None, yes=True)
        with (
            mock.patch.object(R, "parse_ip_input", return_value="a"),
            mock.patch.object(R, "_validate_jars"),
            mock.patch.object(R, "_execute_ansible", return_value=(ok, "line1\nboom")),
        ):
            try:
                R._run_batch_mode(args, {}, fmt)
                return 0, fmt
            except SystemExit as exc:
                return exc.code, fmt

    def test_success_exits_zero(self):
        code, fmt = self._run(True)
        self.assertEqual(code, 0)
        self.assertFalse(fmt.error.called)
        self.assertTrue(fmt.success.called)

    def test_failure_exits_nonzero(self):
        code, fmt = self._run(False)
        self.assertEqual(code, 1)
        # OCR 批次九：失败原因必须可见——fmt.error 在文本模式写 stderr、
        # JSON 模式记入 errors；且失败时不再调用 success()（原 add_error
        # 文本模式下静默，随后 success 打「[+] 执行完成」自相矛盾）。
        self.assertTrue(fmt.error.called)
        self.assertFalse(fmt.success.called)


if __name__ == "__main__":
    unittest.main(verbosity=2)
