# -*- coding: utf-8 -*-
"""终端 UI、MySQL 字符集、路径与模块入口的关键路径测试。"""

import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import entrypoint, mysql_charset, paths, terminal_ui


class TerminalUiTest(unittest.TestCase):
    def _capture(self, func, *args, **kwargs):
        out = io.StringIO()
        with redirect_stdout(out):
            func(*args, **kwargs)
        return out.getvalue()

    def test_display_width_and_strip(self):
        self.assertEqual(terminal_ui.strip_ansi("\033[32m红\033[0m"), "红")
        self.assertEqual(terminal_ui.display_width("abc"), 3)
        self.assertEqual(terminal_ui.display_width("中文"), 4)
        self.assertEqual(terminal_ui.display_width("\033[31m中\033[0m"), 2)
        self.assertEqual(terminal_ui.display_width("é"), 1)

    def test_pad_text(self):
        self.assertEqual(terminal_ui.pad_text("中", 4), "中  ")
        self.assertEqual(terminal_ui.pad_text("abcdef", 2), "abcdef")

    def test_print_table_rows(self):
        text = self._capture(terminal_ui.print_table, [["a", "中"], ["b"]], ["h1", "h2"])
        self.assertIn("| h1 | h2 |", text)
        self.assertIn("| a  | 中 |", text)
        self.assertIn("| b  |    |", text)

    def test_print_table_empty(self):
        text = self._capture(terminal_ui.print_table, [], ["h1", "h2"], empty_text="空")
        self.assertIn("空", text)
        self.assertIn("| h1 | h2 |", text)

    def test_truncate_to_width(self):
        self.assertEqual(terminal_ui.truncate_to_width("abc", 0), "")
        self.assertEqual(terminal_ui.truncate_to_width("abc", 5), "abc")
        self.assertEqual(terminal_ui.truncate_to_width("abcdef", 5), "ab...")
        self.assertEqual(terminal_ui.truncate_to_width("abcdef", 2), "ab")

    def test_truncate_keeps_ansi_sequences(self):
        text = "\033[32mabcdef\033[0m"
        result = terminal_ui.truncate_to_width(text, 5)
        self.assertTrue(result.startswith("\033[32m"))
        self.assertNotIn("\x1b[3", result[5:])

    def test_clear_screen(self):
        self.assertEqual(self._capture(terminal_ui.clear_screen), "\033[2J\033[H")

    def test_safe_input_interrupt_exits(self):
        out = io.StringIO()
        with mock.patch("builtins.input", side_effect=EOFError), redirect_stdout(out):
            with self.assertRaises(SystemExit) as ctx:
                terminal_ui.safe_input("x: ")
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("收到中断信号", out.getvalue())

    def test_ask_str_default_and_required(self):
        with mock.patch("builtins.input", return_value="  ") as reader:
            self.assertEqual(terminal_ui.ask_str("q", default="d", example="e"), "d")
            self.assertEqual(terminal_ui.ask_str("q"), "")
        self.assertIn("q（例如 e）（默认 d）", reader.call_args_list[0].args[0])
        with mock.patch("builtins.input", side_effect=["", "value"]):
            self.assertEqual(terminal_ui.ask_str("q", required=True), "value")

    def test_ask_int_variants(self):
        with mock.patch("builtins.input", return_value="12"):
            self.assertEqual(terminal_ui.ask_int("n"), 12)
        with mock.patch("builtins.input", return_value=""):
            self.assertIsNone(terminal_ui.ask_int("n"))
        out = io.StringIO()
        with mock.patch("builtins.input", return_value="abc"), redirect_stdout(out):
            self.assertIsNone(terminal_ui.ask_int("n"))
        self.assertIn("请输入整数", out.getvalue())

    def test_confirm_yes(self):
        with mock.patch("builtins.input", return_value=" yes "):
            self.assertTrue(terminal_ui.confirm_yes("sure"))
        with mock.patch("builtins.input", return_value="no"):
            self.assertFalse(terminal_ui.confirm_yes("sure"))


class _FakeProc:
    def __init__(self, stdout=b"", stderr=b"", rc=0, wait_error=None):
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = rc
        self.pid = 4242
        self.wait_error = wait_error

    def communicate(self, input=None, timeout=None):
        return self._stdout, self._stderr

    def wait(self, timeout=None):
        if self.wait_error is not None:
            raise self.wait_error
        return self.returncode

    def poll(self):
        return self.returncode


class MysqlCharsetTest(unittest.TestCase):
    def setUp(self):
        mysql_charset._charset_cache.clear()
        self.addCleanup(mysql_charset._charset_cache.clear)

    def test_explicit_charset_wins(self):
        self.assertEqual(mysql_charset._get_task_charset({"charset": "latin1"}), "latin1")

    def test_cached_value_returned(self):
        mysql_charset._charset_cache[("lp", "db")] = "gbk"
        with mock.patch.object(mysql_charset, "get_config", side_effect=lambda s, k, d: d):
            self.assertEqual(
                mysql_charset._get_task_charset({"login_path": "lp", "database": "db"}), "gbk"
            )

    def test_probe_success_cached_failure_not(self):
        with (
            mock.patch.object(mysql_charset, "get_config", side_effect=lambda s, k, d: d),
            mock.patch.object(
                mysql_charset, "_probe_db_charset", return_value=("gbk", True)
            ) as probe,
        ):
            self.assertEqual(mysql_charset._get_task_charset({"database": "d1"}), "gbk")
            self.assertEqual(mysql_charset._get_task_charset({"database": "d1"}), "gbk")
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(mysql_charset._charset_cache[("default", "d1")], "gbk")

        with (
            mock.patch.object(mysql_charset, "get_config", side_effect=lambda s, k, d: d),
            mock.patch.object(mysql_charset, "_probe_db_charset", return_value=("utf8mb4", False)),
        ):
            mysql_charset._get_task_charset({"database": "d2"})
        self.assertNotIn(("default", "d2"), mysql_charset._charset_cache)

    def test_codec_mapping_and_unknown_warning(self):
        self.assertEqual(mysql_charset._mysql_charset_to_codec("UTF8MB4"), "utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(mysql_charset._mysql_charset_to_codec("sjis"), "utf-8")
        self.assertIn("未知 MySQL 字符集", out.getvalue())

    def test_terminate_process_tree(self):
        proc = _FakeProc()
        with (
            mock.patch.object(mysql_charset.os, "getpgid", return_value=9),
            mock.patch.object(mysql_charset.os, "killpg") as killpg,
        ):
            mysql_charset._terminate_process_tree(proc)
        killpg.assert_called_once()

    def test_execute_probe_success_and_variants(self):
        probe = mysql_charset._execute_charset_probe
        with mock.patch.object(
            mysql_charset.subprocess, "Popen", return_value=_FakeProc(b"utf8mb4\n")
        ):
            self.assertEqual(probe(["x"], b"sql", "utf8mb4"), ("utf8mb4", True))
        with mock.patch.object(
            mysql_charset.subprocess, "Popen", return_value=_FakeProc(b"utf8mb3\n")
        ):
            self.assertEqual(probe(["x"], b"sql", "utf8mb4"), ("utf8", True))
        with mock.patch.object(
            mysql_charset.subprocess, "Popen", return_value=_FakeProc(b"weird\n")
        ):
            self.assertEqual(probe(["x"], b"sql", "utf8mb4"), ("utf8mb4", False))

    def test_execute_probe_nonzero_and_errors(self):
        out = io.StringIO()
        with (
            mock.patch.object(
                mysql_charset.subprocess, "Popen", return_value=_FakeProc(b"", b"denied", rc=2)
            ),
            redirect_stdout(out),
        ):
            self.assertEqual(
                mysql_charset._execute_charset_probe(["x"], b"sql", "utf8mb4"), ("utf8mb4", False)
            )
        self.assertIn("退出码 2", out.getvalue())

        with mock.patch.object(mysql_charset.subprocess, "Popen", side_effect=OSError("nope")):
            self.assertEqual(
                mysql_charset._execute_charset_probe(["x"], b"sql", "utf8mb4"), ("utf8mb4", False)
            )

    def test_execute_probe_timeout_terminates_tree(self):
        proc = _FakeProc()
        proc.communicate = mock.Mock(side_effect=subprocess.TimeoutExpired("x", 1))
        with (
            mock.patch.object(mysql_charset.subprocess, "Popen", return_value=proc),
            mock.patch.object(mysql_charset, "_terminate_process_tree") as terminate,
        ):
            self.assertEqual(
                mysql_charset._execute_charset_probe(["x"], b"sql", "utf8mb4"), ("utf8mb4", False)
            )
        terminate.assert_called_once_with(proc)

    def test_execute_probe_communicate_oserror(self):
        proc = _FakeProc()
        proc.communicate = mock.Mock(side_effect=OSError("pipe"))
        proc.poll = mock.Mock(return_value=None)
        with (
            mock.patch.object(mysql_charset.subprocess, "Popen", return_value=proc),
            mock.patch.object(mysql_charset, "_terminate_process_tree") as terminate,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(
                mysql_charset._execute_charset_probe(["x"], b"sql", "utf8mb4"), ("utf8mb4", False)
            )
        terminate.assert_called_once()

    def test_probe_db_charset_guards(self):
        with mock.patch("common.mysql_client.get_mysql_cmd") as get_cmd:
            self.assertEqual(
                mysql_charset._probe_db_charset({"database": "bad;name"}, "utf8mb4"),
                ("utf8mb4", False),
            )
        get_cmd.assert_not_called()

        captured = {}

        def fake_probe(cmd, sql_bytes, default):
            captured["cmd"] = cmd
            return default, True

        with (
            mock.patch("common.mysql_client.get_mysql_cmd", return_value="/bin/mysql"),
            mock.patch.object(mysql_charset, "_execute_charset_probe", side_effect=fake_probe),
            mock.patch.object(mysql_charset, "get_config", side_effect=lambda s, k, d: d),
        ):
            result, _ok = mysql_charset._probe_db_charset({"database": "hsh"}, "utf8mb4")
        self.assertTrue(_ok)
        self.assertEqual(result, "utf8mb4")
        self.assertIn("--login-path=default", captured["cmd"])

    def test_probe_db_charset_reports_change(self):
        out = io.StringIO()
        with (
            mock.patch("common.mysql_client.get_mysql_cmd", return_value="/bin/mysql"),
            mock.patch.object(mysql_charset, "_execute_charset_probe", return_value=("gbk", True)),
            mock.patch.object(mysql_charset, "get_config", side_effect=lambda s, k, d: d),
            redirect_stdout(out),
        ):
            result, _ok = mysql_charset._probe_db_charset({"database": "hsh"}, "utf8mb4")
        self.assertEqual(result, "gbk")
        self.assertIn("自动探测数据库字符集", out.getvalue())


class PathsTest(unittest.TestCase):
    def setUp(self):
        paths.get_package_root.cache_clear()
        paths.get_repo_root.cache_clear()
        self.work = tempfile.mkdtemp(prefix="xhm_test_paths_")
        self.addCleanup(shutil.rmtree, self.work, True)

    def tearDown(self):
        paths.get_package_root.cache_clear()
        paths.get_repo_root.cache_clear()

    def test_roots(self):
        self.assertTrue(os.path.isdir(paths.get_package_root()))
        self.assertTrue(os.path.isfile(os.path.join(paths.get_repo_root(), "framework.yaml")))

    def test_config_get(self):
        with mock.patch("common.framework_config.get", return_value=" /x "):
            self.assertEqual(paths._config_get("a", "b", "d"), "/x")
        with mock.patch("common.framework_config.get", return_value=" "):
            self.assertEqual(paths._config_get("a", "b", "d"), "d")
        with mock.patch("common.framework_config.get", side_effect=ValueError("bad")):
            self.assertEqual(paths._config_get("a", "b", "d"), "d")
        with mock.patch("common.framework_config.get", side_effect=ImportError("nope")):
            self.assertEqual(paths._config_get("a", "b", "d"), "d")

    def test_inventory_base_env_wins(self):
        with mock.patch.dict(os.environ, {"ANSIBLE_INVENTORY_BASE": "/env/inv"}):
            self.assertEqual(paths.get_inventory_base(), "/env/inv")

    def test_inventory_base_prefers_existing_local(self):
        os.makedirs(os.path.join(self.work, "ansible", "inventory"))
        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(paths, "get_repo_root", return_value=self.work),
        ):
            os.environ.pop("ANSIBLE_INVENTORY_BASE", None)
            self.assertEqual(
                paths.get_inventory_base(), os.path.join(self.work, "ansible", "inventory")
            )

    def test_playbook_dir_env_and_configured(self):
        with mock.patch.dict(os.environ, {"XHM_PLAYBOOK_DIR": "/pb"}):
            self.assertEqual(paths.get_playbook_dir(), "/pb")
        with mock.patch.dict(os.environ, {"ANSIBLE_PLAYBOOK_DIR": "/pb2"}, clear=False):
            os.environ.pop("XHM_PLAYBOOK_DIR", None)
            self.assertEqual(paths.get_playbook_dir(), "/pb2")
        os.environ.pop("ANSIBLE_PLAYBOOK_DIR", None)
        with (
            mock.patch.object(paths, "get_repo_root", return_value=self.work),
            mock.patch.object(paths, "_config_get", return_value="/configured/pb"),
        ):
            self.assertEqual(paths.get_playbook_dir(), "/configured/pb")

    def test_path_helpers(self):
        with mock.patch.object(paths, "get_playbook_dir", return_value="/pb"):
            self.assertEqual(paths.get_playbook_path("x.yml"), os.path.join("/pb", "x.yml"))
        with mock.patch.object(paths, "get_package_root", return_value="/pkg"):
            self.assertEqual(paths.get_module_script_path("a", "b.py"), "/pkg/a/b.py")

    def test_with_pythonpath_merges_environment(self):
        with mock.patch.dict(os.environ, {"PATH": "/bin", "PYTHONPATH": "/old"}):
            env = paths.with_pythonpath({"XHM_DEBUG": "1"})
            self.assertEqual(env["PATH"], "/bin")
            self.assertEqual(env["XHM_DEBUG"], "1")
            self.assertEqual(env["PYTHONPATH"], os.pathsep.join([paths.get_package_root(), "/old"]))
            env2 = paths.with_pythonpath()
            self.assertNotIn("XHM_DEBUG", env2)


class EntrypointTest(unittest.TestCase):
    def setUp(self):
        self._saved = dict(entrypoint._loaded)
        entrypoint._loaded.clear()

    def tearDown(self):
        entrypoint._loaded.clear()
        entrypoint._loaded.update(self._saved)

    def test_load_module_caches(self):
        module = entrypoint._load_module("json")
        self.assertIs(entrypoint._load_module("json"), module)

    def test_make_entry_invokes_main_and_restores_argv(self):
        fake = mock.Mock()
        fake.__file__ = "/tmp/mod.py"
        fake.main.return_value = 7
        entrypoint._loaded["fake_mod"] = fake
        old_argv = sys.argv
        handler = entrypoint._make_entry("fake_mod")
        self.assertEqual(handler(["--a"]), 7)
        self.assertIs(sys.argv, old_argv)
        fake.main.assert_called_once()

    def test_make_entry_missing_main_exits(self):
        fake = mock.Mock(spec=["__file__"])
        fake.__file__ = "/tmp/mod.py"
        entrypoint._loaded["no_main"] = fake
        err = io.StringIO()
        with redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                entrypoint._make_entry("no_main")([])
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("缺少 main()", err.getvalue())

    def test_register_requires_known_module_path(self):
        with mock.patch("common.command_catalog.get_command_spec", return_value=None):
            with self.assertRaises(ValueError):
                entrypoint.register_module_entry("unknown")

    def test_register_uses_catalog_spec(self):
        spec = mock.Mock(module="pkg.mod", aliases=["al"], help_text="help")
        registered = {}

        def fake_register(name, aliases, help_text):
            registered.update(name=name, aliases=aliases, help_text=help_text)
            return lambda handler: "decorated"

        with (
            mock.patch("common.command_catalog.get_command_spec", return_value=spec),
            mock.patch.object(entrypoint, "_register_command", side_effect=fake_register),
        ):
            self.assertEqual(entrypoint.register_module_entry("cmd"), "decorated")
        self.assertEqual(registered, {"name": "cmd", "aliases": ["al"], "help_text": "help"})

    def test_register_rejects_alias_owned_by_other_command(self):
        spec = mock.Mock(module="pkg.mod", aliases=[], help_text="h")
        other = mock.Mock(name="other", name_attr="other")
        other.name = "other"

        def lookup(name):
            if name == "cmd":
                return spec
            return other

        with mock.patch("common.command_catalog.get_command_spec", side_effect=lookup):
            with self.assertRaises(ValueError):
                entrypoint.register_module_entry("cmd", aliases=["clash"])

    def test_register_explicit_values(self):
        registered = {}

        def fake_register(name, aliases, help_text):
            registered.update(name=name, aliases=aliases, help_text=help_text)
            return lambda handler: handler

        with (
            mock.patch("common.command_catalog.get_command_spec", return_value=None),
            mock.patch.object(entrypoint, "_register_command", side_effect=fake_register),
        ):
            entrypoint.register_module_entry("cmd", module_import="m", aliases=[], help_text="hi")
        self.assertEqual(registered, {"name": "cmd", "aliases": [], "help_text": "hi"})


if __name__ == "__main__":
    unittest.main()
