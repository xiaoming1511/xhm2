#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ClickHouse 客户端链路的端到端契约测试（真实拉起子进程，不连数据库）。

背景：现有 ``test_clickhouse_client_paths.py`` / ``test_ch_query.py`` /
``test_ch_cmd.py`` 全部把 ``run_ch_streaming`` 或 ``Popen`` mock 掉，
没有任何用例真正执行过一个 clickhouse-client 进程。于是「SQL 走 stdin、
口令走环境变量、argv 只放连接参数、输出经临时文件原子落位、失败清理临时
文件」这些链路契约只停留在阅读代码层面，重构时容易静默破坏。

本模块在 ``tempfile.TemporaryDirectory()`` 里生成一个可执行的
``clickhouse-client`` 桩脚本（``os.chmod(0o755)``），并用
``patch.object(clickhouse_client, "get_ch_cmd", ...)`` 指向它，从而让
``run_ch_streaming`` 真实走完 ``subprocess.Popen`` -> 管道读写 -> 临时文件
-> ``os.replace`` 全流程。测试完全 hermetic：不联网、不连真实 ClickHouse、
不裸 sleep。

桩脚本只依赖 ``PATH`` / ``HOME``（``_start_proc`` 只透传这两个变量），
因此记录文件路径在生成脚本时以源码常量的形式烧进脚本，不靠环境变量传参。
"""

import glob
import json
import os
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import common.clickhouse_client as clickhouse_client
from menus.ch_query import ch_runner
from menus.ch_query.ch_commands import QueryRequest

#: 桩输出的列名（中文，顺带验证 UTF-8 在整条链路上不被破坏）
COLUMNS = ["接口名称", "调用次数", "最近调用时间"]

#: 桩输出的数据行（TabSeparatedWithNames 语义：首行列名，其后数据行）
DATA = [
    ["/carry/reApply", "3", "2026-11-23 14:59:58"],
    ["/pay/notify", "7", "2026-11-23 14:59:59"],
]

#: 成功用例的 SQL：含中文、换行与分号，覆盖「多语句 + UTF-8 + stdin 字节保真」
SQL_TEXT = "-- 端到端契约：中文注释\nSELECT '中文接口名', 1;\nSELECT '多语句', 2;\n"

#: 桩脚本模板。占位符在生成时替换为字面量（路径/数据/退出码/错误文本）。
#: 注意：桩内部不用三引号 docstring，避免与外层模板引号冲突。
STUB_TEMPLATE = """#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# 端到端测试用 clickhouse-client 桩（由 tests/test_clickhouse_client_e2e.py 生成）。
# 行为：记录 argv/stdin/CLICKHOUSE_PASSWORD，按 --format 输出数据；可按需非零退出。

import os
import sys

ARGV_FILE = __ARGV_FILE__
STDIN_FILE = __STDIN_FILE__
PASSWORD_FILE = __PASSWORD_FILE__
EXIT_CODE = __EXIT_CODE__
COLUMNS = __COLUMNS__
DATA = __DATA__
STDERR_TEXT = __STDERR_TEXT__


def main():
    with open(ARGV_FILE, "w", encoding="utf-8", newline="") as handle:
        for arg in sys.argv[1:]:
            handle.write(arg + "\\n")

    stdin_bytes = sys.stdin.buffer.read()
    with open(STDIN_FILE, "wb") as handle:
        handle.write(stdin_bytes)

    with open(PASSWORD_FILE, "w", encoding="utf-8", newline="") as handle:
        handle.write(os.environ.get("CLICKHOUSE_PASSWORD", ""))

    output_format = ""
    for arg in sys.argv[1:]:
        if arg.startswith("--format="):
            output_format = arg.split("=", 1)[1]

    if EXIT_CODE != 0:
        sys.stderr.buffer.write(STDERR_TEXT.encode("utf-8"))
        sys.stderr.buffer.flush()
        return EXIT_CODE

    lines = []
    if output_format == "TabSeparatedWithNames":
        lines.append("\\t".join(COLUMNS))
    for row in DATA:
        lines.append("\\t".join(row))
    if lines:
        sys.stdout.buffer.write(("\\n".join(lines) + "\\n").encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
"""


def _memory_config(**overrides):
    """构造 patch 用 get_config：不读真实 framework.yaml。

    同时可喂给 ``clickhouse_client.get_config`` 与 ``ch_runner.get_config``：
    未知键返回调用方的 default，``ch_query`` 段整体返回空字典即可。
    """

    values = {
        "default_host": "127.0.0.1",
        "default_port": 9000,
        "default_user": "e2e_user",
        "default_database": "e2e_db",
        "default_password": "",
        "encrypted_password": "",
        "decrypt_tool": "",
        "decrypt_stdin": False,
        "client_paths": [],
    }
    values.update(overrides)

    def _fake(section, key=None, default=None):
        """fake get_config"""
        if key is None:
            return values if section == "clickhouse" else {}
        return values.get(key, default)

    return _fake


def _write_stub(
    directory,
    records_dir,
    *,
    columns=None,
    data=None,
    exit_code=0,
    stderr_text="",
):
    """生成可执行桩脚本并返回 (stub 路径, argv/stdin/口令记录文件路径)。"""
    os.makedirs(records_dir, exist_ok=True)
    argv_file = os.path.join(records_dir, "argv.txt")
    stdin_file = os.path.join(records_dir, "stdin.bin")
    password_file = os.path.join(records_dir, "password.txt")

    replacements = (
        ("__ARGV_FILE__", json.dumps(argv_file)),
        ("__STDIN_FILE__", json.dumps(stdin_file)),
        ("__PASSWORD_FILE__", json.dumps(password_file)),
        ("__EXIT_CODE__", str(int(exit_code))),
        ("__COLUMNS__", json.dumps(COLUMNS if columns is None else list(columns))),
        ("__DATA__", json.dumps(DATA if data is None else [list(row) for row in data])),
        ("__STDERR_TEXT__", json.dumps(stderr_text)),
    )
    source = STUB_TEMPLATE
    for token, literal in replacements:
        source = source.replace(token, literal)

    stub_path = os.path.join(directory, "clickhouse-client")
    with open(stub_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(source)
    os.chmod(stub_path, 0o755)
    return stub_path, argv_file, stdin_file, password_file


def _read_text(path):
    """读取文本记录文件（不存在时返回空串，便于断言失败路径）。"""
    if not os.path.exists(path):
        return ""
    with open(path, "r", encoding="utf-8", newline="") as handle:
        return handle.read()


def _read_bytes(path):
    """读取二进制记录文件（不存在时返回空字节）。"""
    if not os.path.exists(path):
        return b""
    with open(path, "rb") as handle:
        return handle.read()


def _read_argv(path):
    """读取桩记录的 argv（每行一个参数）。"""
    text = _read_text(path)
    return text.splitlines()


class ClickHouseClientE2ETest(unittest.TestCase):
    """真实执行 stub clickhouse-client 的链路契约。"""

    def setUp(self):
        """每个用例独立临时目录；并保证 stub 的 env python3 指向当前解释器。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.records_dir = os.path.join(self.root, "records")
        self.out_dir = os.path.join(self.root, "out")

        # 桩脚本 shebang 是 `#!/usr/bin/env python3`，而 _start_proc 只透传
        # PATH/HOME。把当前解释器目录放到 PATH 最前，避免本机 /usr/bin/python3
        # 版本过旧或 CI 上解析到非预期解释器。
        self._path_patch = patch.dict(
            os.environ,
            {"PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", "")},
        )
        self._path_patch.start()
        self.addCleanup(self._path_patch.stop)

    def _run_streaming(
        self,
        task,
        *,
        sql=SQL_TEXT,
        exit_code=0,
        stderr_text="",
        password=None,
        out_dir=None,
        columns=None,
        data=None,
    ):
        """生成桩并真实调用 run_ch_streaming，返回全部可断言物料。"""
        stub_path, argv_file, stdin_file, password_file = _write_stub(
            self.root,
            self.records_dir,
            columns=columns,
            data=data,
            exit_code=exit_code,
            stderr_text=stderr_text,
        )
        output_dir = self.out_dir if out_dir is None else out_dir
        output_path = os.path.join(output_dir, "result.tsv")

        env_patch = {}
        if password is not None:
            env_patch["XHM_CH_E2E_PASSWORD"] = password

        with (
            patch.object(clickhouse_client, "get_config", side_effect=_memory_config()),
            patch.object(clickhouse_client, "get_ch_cmd", return_value=stub_path),
            patch.dict(os.environ, env_patch),
        ):
            result = clickhouse_client.run_ch_streaming(task, sql, output_path, "\t", 10, "e2e")
        return {
            "result": result,
            "output_path": output_path,
            "output_dir": output_dir,
            "argv_file": argv_file,
            "stdin_file": stdin_file,
            "password_file": password_file,
        }

    def test_success_contract(self):
        """A. 成功路径：stdin 传 SQL、argv 只放连接参数、输出原子落位。"""
        # 仅测试用的随机口令，用完即弃；detect-secrets 按关键词误报，故豁免。
        password = "XHM_CH_" + uuid.uuid4().hex  # pragma: allowlist secret
        task = {
            "host": "10.20.30.40",
            "port": 9440,
            "user": "contract_user",
            "database": "contract_db",
            "format": "TabSeparatedWithNames",
            # 按生产约定，任务级口令只写 ${ENV} 占位符（真实值由 patch.dict 注入）；
            # detect-secrets 仅因 "password" 关键词误报，故标记为该工具的豁免。
            "password": "${XHM_CH_E2E_PASSWORD}",  # pragma: allowlist secret
        }
        real_replace = os.replace
        replace_observations = []

        def _spy_replace(src, dst):
            """记录 os.replace 调用现场后再执行真实替换。"""
            replace_observations.append(
                {
                    "src": src,
                    "dst": dst,
                    "src_exists": os.path.exists(src),
                    "dst_exists": os.path.exists(dst),
                }
            )
            return real_replace(src, dst)

        with patch("common.clickhouse_client.os.replace", side_effect=_spy_replace) as replace_mock:
            run = self._run_streaming(task, password=password)

        # 原子落位的直接证据：恰好一次 os.replace(tmp, final)，且同目录（同文件系统）
        replace_mock.assert_called_once()
        replace_src, replace_dst = replace_mock.call_args.args
        self.assertEqual(replace_dst, run["output_path"])
        self.assertEqual(os.path.dirname(replace_src), os.path.dirname(run["output_path"]))
        self.assertEqual(len(replace_observations), 1)
        observation = replace_observations[0]
        self.assertEqual((observation["src"], observation["dst"]), (replace_src, replace_dst))
        # 调用当下 tmp 存在、最终文件尚不存在（否则就不是原子替换）
        self.assertTrue(observation["src_exists"])
        self.assertFalse(observation["dst_exists"])
        # 临时文件名来自 create_secure_tmp 的 "<final>.tmp_" 前缀
        self.assertTrue(
            os.path.basename(replace_src).startswith("result.tsv.tmp_"),
            os.path.basename(replace_src),
        )
        # 调用后 tmp 消失；最终文件内容由下方原有断言校验
        self.assertFalse(os.path.exists(replace_src))

        ok, rows, stderr = run["result"]
        self.assertTrue(ok)
        # 行数按 stdout 输出行计：TabSeparatedWithNames 含 1 行列名 + len(DATA) 行数据
        self.assertEqual(rows, 1 + len(DATA))
        self.assertEqual(stderr, "")

        expected_lines = ["\t".join(COLUMNS)] + ["\t".join(row) for row in DATA]
        expected_bytes = ("\n".join(expected_lines) + "\n").encode("utf-8")
        self.assertEqual(_read_bytes(run["output_path"]), expected_bytes)

        argv = _read_argv(run["argv_file"])
        for expected_arg in (
            "--host=10.20.30.40",
            "--port=9440",
            "--user=contract_user",
            "--format=TabSeparatedWithNames",
            "--database=contract_db",
            "--multiquery",
        ):
            self.assertIn(expected_arg, argv)

        # 连接参数一律 `--key=value` 形式，值不会被 clickhouse-client 再解释
        for arg in argv:
            self.assertTrue(arg.startswith("--"), "argv 中不应出现裸位置参数: {!r}".format(arg))
            if arg != "--multiquery":
                self.assertIn("=", arg, "连接参数应为 = 形式: {!r}".format(arg))

        # SQL 与口令都不得出现在 argv（避免 ps aux 泄露）
        joined_argv = "\n".join(argv)
        self.assertNotIn(SQL_TEXT, joined_argv)
        self.assertNotIn("中文接口名", joined_argv)
        self.assertNotIn(password, joined_argv)

        # SQL 经 stdin 逐字节透传
        self.assertEqual(_read_bytes(run["stdin_file"]), SQL_TEXT.encode("utf-8"))
        # 口令经 CLICKHOUSE_PASSWORD 环境变量交给子进程
        self.assertEqual(_read_text(run["password_file"]), password)

        # 成功时输出目录里只有最终文件：随机临时文件已被 os.replace 消化
        self.assertEqual(os.listdir(run["output_dir"]), ["result.tsv"])

    def test_nonzero_exit_is_failure_and_cleans_temp(self):
        """B. 非零退出：返回失败、错误含 stderr、输出与临时文件都不残留。"""
        error_text = "模拟失败：ClickHouse 认证失败\n"
        task = {"format": "TabSeparatedWithNames"}
        run = self._run_streaming(task, exit_code=3, stderr_text=error_text)

        ok, rows, stderr = run["result"]
        self.assertFalse(ok)
        self.assertEqual(rows, 0)
        self.assertIn("模拟失败", stderr)
        self.assertIn("ClickHouse 认证失败", stderr)

        self.assertFalse(os.path.exists(run["output_path"]))
        # create_secure_tmp 生成的随机临时文件必须在失败路径被删除
        self.assertEqual(os.listdir(run["output_dir"]), [])
        self.assertEqual(glob.glob(os.path.join(run["output_dir"], "*.tmp_*")), [])

    def test_password_never_leaks_into_argv_or_stdin(self):
        """C. 口令只走环境变量：argv 与 stdin 都搜不到该值。"""
        # 同上：测试专用随机值，非真实凭据，detect-secrets 误报豁免。
        password = "XHM_CH_" + uuid.uuid4().hex  # pragma: allowlist secret
        task = {
            "host": "127.0.0.1",
            "format": "TabSeparated",
            # 同上：值只是环境变量占位符，不含任何真实凭据。
            "password": "${XHM_CH_E2E_PASSWORD}",  # pragma: allowlist secret
        }
        run = self._run_streaming(task, password=password)

        ok, rows, _stderr = run["result"]
        self.assertTrue(ok)
        # TabSeparated 只输出数据行
        self.assertEqual(rows, len(DATA))

        self.assertNotIn(password, _read_text(run["argv_file"]))
        self.assertNotIn(password.encode("utf-8"), _read_bytes(run["stdin_file"]))
        self.assertNotIn(password, _read_text(run["stdin_file"]))
        # 反向确认口令确实经环境变量到达了桩进程
        self.assertEqual(_read_text(run["password_file"]), password)

    def test_ch_runner_run_query_end_to_end(self):
        """D. ch_runner.run_query 端到端：列名/行数/总行数正确且临时文件被删。"""
        # ch_runner._output_path 会 ensure_dir(<repo>/temp)：只清理本用例新建且仍为
        # 空目录的 temp/，原本已存在（或含内容）的目录绝不删除。
        temp_dir = os.path.join(REPO_ROOT, "temp")
        if not os.path.isdir(temp_dir):

            def _cleanup_created_temp_dir():
                """仅当 temp/ 是本用例新建且为空时才删除。"""
                if os.path.isdir(temp_dir) and not os.listdir(temp_dir):
                    os.rmdir(temp_dir)

            self.addCleanup(_cleanup_created_temp_dir)

        request = QueryRequest(
            vid="nycx_5min",
            command="nycx",
            title="端到端查询",
            params={"start_time": "2026-11-23 14:55:00", "end_time": "2026-11-23 15:00:00"},
        )
        stub_path, argv_file, stdin_file, password_file = _write_stub(self.root, self.records_dir)
        temp_pattern = os.path.join(REPO_ROOT, "temp", "ch_query_*.tsv")
        before = set(glob.glob(temp_pattern))

        with (
            patch.object(clickhouse_client, "get_config", side_effect=_memory_config()),
            patch.object(clickhouse_client, "get_ch_cmd", return_value=stub_path),
            patch.object(ch_runner, "get_config", side_effect=_memory_config()),
            # 模板尚未接入，绕过渲染但保留真实执行链路（不 mock run_ch_streaming）
            patch.object(ch_runner, "render_sql", return_value="SELECT 1"),
        ):
            result = ch_runner.run_query(request)

        after = set(glob.glob(temp_pattern))
        self.assertEqual(after - before, set(), "run_query 的 finally 应删除输出文件")

        self.assertEqual(result.headers, COLUMNS)
        self.assertEqual(result.rows, DATA)
        self.assertEqual(result.total_rows, len(DATA))
        self.assertFalse(result.truncated)
        self.assertEqual(result.sql, "SELECT 1")
        # 渲染后的 SQL 同样经 stdin 传入
        self.assertEqual(_read_bytes(stdin_file), b"SELECT 1")
        self.assertIn("--format=TabSeparatedWithNames", _read_argv(argv_file))
        self.assertEqual(_read_text(password_file), "")

    def test_temp_file_semantics(self):
        """E. 临时文件语义：成功仅留最终文件，失败目录为空。"""
        success_dir = os.path.join(self.root, "out_success")
        failure_dir = os.path.join(self.root, "out_failure")

        task = {"format": "TabSeparatedWithNames"}
        success = self._run_streaming(task, out_dir=success_dir)
        self.assertTrue(success["result"][0])
        self.assertEqual(os.listdir(success_dir), ["result.tsv"])

        failure = self._run_streaming(task, out_dir=failure_dir, exit_code=5, stderr_text="boom")
        self.assertFalse(failure["result"][0])
        self.assertEqual(os.listdir(failure_dir), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
