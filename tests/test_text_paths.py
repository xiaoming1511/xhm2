# -*- coding: utf-8 -*-
"""``common.text`` 关键路径测试：编码探测、读取失败文案、文件打开与终端对齐。

断言精确返回值/异常文案，不依赖本机默认编码：每个用例显式给出候选编码，
临时文件用 ``tempfile`` 创建并在结束后删除。
"""

import os
import sys
import tempfile
import types
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import text


class NormalizeEncodingNameTest(unittest.TestCase):
    def test_common_spellings_normalize_to_utf8(self):
        for name in ("UTF8", "utf_8", "utf-8", " UTF-8 ", "Utf_8"):
            with self.subTest(name=name):
                self.assertEqual(text._normalize_encoding_name(name), "utf-8")

    def test_other_names_are_lowercased_and_underscore_to_dash(self):
        self.assertEqual(text._normalize_encoding_name("GB_18030"), "gb-18030")
        self.assertEqual(text._normalize_encoding_name("  GBK "), "gbk")

    def test_blank_name_becomes_empty(self):
        self.assertEqual(text._normalize_encoding_name("   "), "")


class AlignStdioEncodingTest(unittest.TestCase):
    """终端编码对齐：目标编码、跳过条件与非法编码的 best-effort 抑制。"""

    @staticmethod
    def _stream(encoding, reconfigure):
        return types.SimpleNamespace(encoding=encoding, reconfigure=reconfigure)

    def _patch_streams(self, stdout, stderr):
        for name, stream in (("stdout", stdout), ("stderr", stderr)):
            patcher = mock.patch.object(sys, name, stream)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_reconfigures_both_streams_with_replace(self):
        out_reconf = mock.Mock()
        err_reconf = mock.Mock()
        self._patch_streams(self._stream("cp936", out_reconf), self._stream("cp936", err_reconf))

        text.align_stdio_encoding("UTF_8")

        out_reconf.assert_called_once_with(encoding="utf-8", errors="replace")
        err_reconf.assert_called_once_with(encoding="utf-8", errors="replace")

    def test_stream_already_at_target_is_skipped(self):
        out_reconf = mock.Mock()
        err_reconf = mock.Mock()
        self._patch_streams(self._stream("utf-8", out_reconf), self._stream("cp936", err_reconf))

        text.align_stdio_encoding("utf-8")

        out_reconf.assert_not_called()
        err_reconf.assert_called_once_with(encoding="utf-8", errors="replace")

    def test_blank_encoding_returns_without_touching_streams(self):
        out_reconf = mock.Mock()
        err_reconf = mock.Mock()
        self._patch_streams(self._stream("cp936", out_reconf), self._stream("cp936", err_reconf))

        text.align_stdio_encoding("   ")

        out_reconf.assert_not_called()
        err_reconf.assert_not_called()

    def test_stream_without_reconfigure_is_skipped(self):
        err_reconf = mock.Mock()
        self._patch_streams(self._stream("cp936", None), self._stream("cp936", err_reconf))

        text.align_stdio_encoding("gbk")

        err_reconf.assert_called_once_with(encoding="gbk", errors="replace")

    def test_invalid_encoding_name_is_suppressed(self):
        out_reconf = mock.Mock(side_effect=LookupError("unknown encoding"))
        err_reconf = mock.Mock(side_effect=LookupError("unknown encoding"))
        self._patch_streams(self._stream("cp936", out_reconf), self._stream("cp936", err_reconf))

        text.align_stdio_encoding("gb2312x")

        out_reconf.assert_called_once_with(encoding="gb2312x", errors="replace")

    def test_environment_variable_is_used_when_encoding_is_none(self):
        out_reconf = mock.Mock()
        err_reconf = mock.Mock()
        self._patch_streams(self._stream("cp936", out_reconf), self._stream("cp936", err_reconf))
        with mock.patch.dict(os.environ, {text.STDIO_ENCODING_ENV: "utf-8"}):
            text.align_stdio_encoding()

        out_reconf.assert_called_once_with(encoding="utf-8", errors="replace")


class DecodeBytesTest(unittest.TestCase):
    def test_empty_bytes_return_empty_string(self):
        self.assertEqual(text.decode_bytes(b""), "")

    def test_utf8_bytes_decode_exactly(self):
        self.assertEqual(text.decode_bytes("中文abc".encode()), "中文abc")

    def test_gbk_bytes_fall_through_to_gbk(self):
        self.assertEqual(text.decode_bytes("中文abc".encode("gbk")), "中文abc")

    def test_empty_candidate_list_uses_defaults(self):
        # b"\xff" 对 utf-8/gbk/gb18030 都非法，默认列表最后落在 latin-1
        self.assertEqual(text.decode_bytes(b"\xff", encodings=[]), "ÿ")

    def test_all_candidates_fail_falls_back_to_utf8_replace(self):
        self.assertEqual(text.decode_bytes(b"caf\xe9", encodings=["ascii"]), "caf�")


class ReadTextAutoTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_text_")
        self.addCleanup(self._cleanup)
        self.path = os.path.join(self.work, "sample.txt")

    def _cleanup(self):
        import shutil

        shutil.rmtree(self.work, ignore_errors=True)

    def _write(self, data):
        with open(self.path, "wb") as handle:
            handle.write(data)

    def test_reads_utf8_content_exactly(self):
        self._write("﻿line1\n中文\n".encode())

        self.assertEqual(text.read_text_auto(self.path), "﻿line1\n中文\n")

    def test_strip_removes_surrounding_whitespace(self):
        self._write("  hi \n".encode())

        self.assertEqual(text.read_text_auto(self.path, strip=True), "hi")
        self.assertEqual(text.read_text_auto(self.path), "  hi \n")

    def test_gbk_file_is_detected(self):
        self._write("数据库\n".encode("gbk"))

        self.assertEqual(text.read_text_auto(self.path), "数据库\n")

    def test_empty_file_returns_empty_string(self):
        self._write(b"")

        self.assertEqual(text.read_text_auto(self.path), "")

    def test_missing_file_raises_oserror(self):
        with self.assertRaises(FileNotFoundError):
            text.read_text_auto(os.path.join(self.work, "absent.txt"))

    def test_all_candidates_unsupported_raises_ioerror_with_encodings(self):
        self._write(b"\xff\xfe\xfa")

        with self.assertRaises(IOError) as ctx:
            text.read_text_auto(self.path, encodings=["utf-8", "ascii"])

        self.assertEqual(
            str(ctx.exception),
            "无法识别文件编码（已尝试 utf-8, ascii）: {}".format(self.path),
        )

    def test_empty_candidate_iterator_raises_generic_message(self):
        self._write(b"content")

        with self.assertRaises(IOError) as ctx:
            text.read_text_auto(self.path, encodings=iter(()))

        self.assertEqual(str(ctx.exception), "failed to read file: {}".format(self.path))


class OpenFileWithEncodingTest(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="xhm_text_open_")
        self.addCleanup(self._cleanup)
        self.path = os.path.join(self.work, "sample.txt")

    def _cleanup(self):
        import shutil

        shutil.rmtree(self.work, ignore_errors=True)

    def _write(self, data):
        with open(self.path, "wb") as handle:
            handle.write(data)

    def _read_and_close(self, handle):
        try:
            return handle.read()
        finally:
            handle.close()

    def test_utf8_file_returns_handle_at_start(self):
        self._write("hello 中文".encode())

        handle, encoding = text.open_file_with_encoding(self.path)

        self.assertEqual(encoding, "utf-8")
        self.assertEqual(handle.tell(), 0)
        self.assertEqual(self._read_and_close(handle), "hello 中文")

    def test_gbk_file_falls_back_and_reopens(self):
        self._write("数据库内容".encode("gbk"))

        handle, encoding = text.open_file_with_encoding(self.path, encodings=["utf-8", "gbk"])

        self.assertEqual(encoding, "gbk")
        self.assertEqual(self._read_and_close(handle), "数据库内容")

    def test_rt_mode_also_validates_encoding(self):
        """OCR 回归：``rt`` 不能跳过编码校验，否则 GBK 文件会被当成 UTF-8 返回。"""
        self._write("数据库".encode("gbk"))

        handle, encoding = text.open_file_with_encoding(
            self.path, mode="rt", encodings=["utf-8", "gbk"]
        )

        self.assertEqual(encoding, "gbk")
        self.assertEqual(self._read_and_close(handle), "数据库")

    def test_binary_mode_is_rejected(self):
        self._write(b"data")

        with self.assertRaises(ValueError) as ctx:
            text.open_file_with_encoding(self.path, mode="rb")

        self.assertEqual(str(ctx.exception), "二进制模式 rb 不需要编码探测，请直接 open()")

    def test_all_candidates_fail_raises_ioerror(self):
        self._write(b"\xff\xfe\xfa")

        with self.assertRaises(IOError) as ctx:
            text.open_file_with_encoding(self.path, encodings=["utf-8", "ascii"])

        self.assertEqual(str(ctx.exception), "无法识别文件编码: {}".format(self.path))

    def test_missing_file_raises_oserror(self):
        with self.assertRaises(FileNotFoundError):
            text.open_file_with_encoding(os.path.join(self.work, "absent.txt"))

    def test_read_failure_closes_handle_and_propagates(self):
        fake = mock.Mock()
        fake.read.side_effect = OSError("disk gone")
        with mock.patch("builtins.open", return_value=fake):
            with self.assertRaises(OSError) as ctx:
                text.open_file_with_encoding(self.path)

        self.assertEqual(str(ctx.exception), "disk gone")
        fake.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
