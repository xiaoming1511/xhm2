#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""`is_sensitive_key` 分词命中的回归：仅靠完整分词命中、不靠后缀的键。

``_is_sensitive_key_lower`` 的判断顺序是 精确 → 分词 → 后缀 → 复合词。
``secret_xyz`` / ``credential_foo`` / ``token_abc`` 这类键既不是精确集合成员，
也不以长敏感后缀结尾，只能靠分词命中；固定这些样例可防止分词分支被
后续重构无声吞掉（打码漏判）。
"""

import os
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common.framework_config import is_sensitive_key


class SensitiveTokenMatchTest(unittest.TestCase):
    def test_token_only_matches_are_sensitive(self):
        for key in ("secret_xyz", "credential_foo", "token_abc"):
            self.assertTrue(is_sensitive_key(key), key)

    def test_non_sensitive_token_lookalikes_stay_public(self):
        for key in ("access_key_xyz", "table", "output_dir"):
            self.assertFalse(is_sensitive_key(key), key)


if __name__ == "__main__":
    unittest.main()
