# -*- coding: utf-8 -*-
"""操作符 + 空白目标（``& jara1`` / ``! web1``）的 CLI 与 playbook 广播判定对齐。

背景
----
CLI 侧 ``common/remote_ops.is_broadcast_target`` 与 5 个 remote playbook 的
``_target_broadcast`` / ``_limit_broadcast`` 应保持同一口径。操作符与主体之间
带空白时，Ansible ``split_host_pattern`` 会把 ``& jara1`` 切成 ``['&', 'jara1']``
（``! web1`` 同），``jara1`` 被当成普通选中段，CLI 因此误判为非广播；playbook 的
``_target_prefixed_tokens`` 用 ``\\s*[!&]?\\s*[^,:&!\\s\\]]+`` 把 ``& jara1`` 粘成
一个带前缀 token，判为广播。

实测 ``ansible-playbook --list-hosts -l '& jara1'`` 会让 Ansible 直接崩溃
（rc=250，``IndexError``），两种判定都无害，但对齐方向必须是 **CLI 对齐
playbook**（fail-closed，判广播、要求 ``--yes``），绝不能放宽 playbook。

本文件锁定：

1. 缺陷复现：``is_broadcast_target('& jara1')`` / ``('! web1')`` 为 True；
2. 合法并集/排除（``jara1 jara2``、``jara1 & jara2``、``web1 &jara2`` 等）
   仍为 False，已一致的前缀形态（``&jara1``、``! !web1`` 等）仍为 True；
3. 纯分隔符（``,`` / ``&&`` / ``!``）的既有 CLI 判定（True）与 playbook 的
   「目标分隔符校验」路径都不变；
4. 与 playbook 四个判定表达式的 Python 逐字复刻做差分比对。
"""

import glob
import os
import re
import sys
import unittest

import yaml

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common.remote_ops import is_broadcast_target

_PLAYBOOK_DIR = os.path.join(_ROOT, "ansible", "playbook")

#: playbook ``_target_tokens`` / ``*_tokens`` 的正则：``regex_findall('[^,:&!\\s\\]]+')``。
_TOKEN_PATTERN = r"[^,:&!\s\]]+"
#: playbook ``*_prefixed_tokens`` 的正则：
#: ``regex_findall('\\s*[!&]?\\s*[^,:&!\\s\\]]+')``。
_PREFIXED_PATTERN = r"\s*[!&]?\s*[^,:&!\s\]]+"
#: playbook 通配符判定：``regex_search('[*?[]')``。
_WILDCARD_PATTERN = r"[*?[]"
#: playbook 段首 ``~`` 判定：``regex_search('(^|[,:&!\\s\\]])\\s*~')``。
_TILDE_PATTERN = r"(^|[,:&!\s\]])\s*~"

_TOKEN_RE = re.compile(_TOKEN_PATTERN)
_PREFIXED_RE = re.compile(_PREFIXED_PATTERN)
_WILDCARD_RE = re.compile(_WILDCARD_PATTERN)
_TILDE_RE = re.compile(_TILDE_PATTERN)
_OPERATOR_MATCH_RE = re.compile(r"[!&]")


def _playbook_target_tokens(text):
    """逐字复刻 playbook：``regex_findall(_TOKEN_PATTERN) | map('trim') | list``。"""
    return [token.strip() for token in _TOKEN_RE.findall(text)]


def _playbook_target_prefixed_tokens(text):
    """逐字复刻 playbook：``regex_findall(_PREFIXED_PATTERN) | map('trim') | select | list``。"""
    return [token for token in (raw.strip() for raw in _PREFIXED_RE.findall(text)) if token]


def _playbook_target_broadcast(text):
    """逐字复刻 ``remote_{command,config,clean,archive,copy}.yml`` 的广播判定。

    playbook 的 ``_target_text`` 是 ``target | default('') | string | trim``，
    故先 trim 再套四个判定表达式。
    """
    text = text.strip()
    tokens = _playbook_target_tokens(text)
    prefixed_tokens = _playbook_target_prefixed_tokens(text)
    return (
        len(text) == 0
        or "all" in [token.lower() for token in tokens]
        or _WILDCARD_RE.search(text) is not None
        or _TILDE_RE.search(text) is not None
        or (
            len(prefixed_tokens) > 0
            and len([token for token in prefixed_tokens if not _OPERATOR_MATCH_RE.match(token)])
            == 0
        )
    )


#: 差分探针（>=25）：覆盖操作符 + 空白、合法并集/排除、前缀形态、广播主体、
#: 正则/通配符、空段/分隔符边界等。全部探针在两端必须判定一致。
DIFFERENTIAL_PROBES = (
    # 本次对齐的操作符 + 空白形态（修复前 CLI 均漏判为 False）。
    "& jara1",
    "! web1",
    "&\tjara1",
    "!\tweb1",
    # 合法并集 / 排除 / 交集：必须放行（False）。
    "jara1 jara2",
    "web1 web2",
    "jara1,!web1",
    "jara1, !web1",
    "jara1 & jara2",
    "web1 &jara2",
    "!web1 jara1",
    # 已一致的前缀形态（True）。
    "&jara1",
    "!web1",
    "!jara1",
    ", !web1",
    "! !web1",
    "& &jara1",
    "!jara1 !jara2",
    "&jara1 &jara2",
    # 广播主体 / 通配符 / 正则 / all。
    "all",
    "ALL",
    "*",
    "~.",
    "~^jara",
    "jar*",
    "web?",
    "web1[2:3]",
    "web1,all",
    "jara1,!all",
    "web1 ~jara",
    "!~_grp",
    "jar_a:~.+",
    # 普通目标 / 非段首 ~ / 段内 &!。
    "jara1",
    "jar_a",
    "jar~a",
    "jara1:web2",
    "jara1, web2",
    "web1]jara",
    "!web1&web2",
    "jara1&!web1",
    "!local1&local2",
    "local1&local2,local3",
    "z_jara1",
)

#: 已知且记录在案的类别差：空 target 与纯分隔符由两端更早的守卫拒绝。
#: CLI 对空 target 判 False（缺失 target 校验单独拒绝），对纯分隔符 fail-closed
#: 判 True；playbook 对空 target 的 ``_target_broadcast`` 为 True（由缺失 target
#: 校验把关），对纯分隔符广播判定为 False 但「目标分隔符校验」单独拒绝。
KNOWN_CATEGORY_PROBES = ("", "   ", ",", "&&", "!")


class OperatorWhitespaceBroadcastAlignmentTest(unittest.TestCase):
    """缺陷复现与行为锁定。"""

    def test_operator_whitespace_targets_are_broadcast(self):
        """操作符与主体之间有空白时，CLI 必须与 playbook 同口径判广播。"""
        for target in ("& jara1", "! web1", "&\tjara1", "!\tweb1"):
            with self.subTest(target=target):
                self.assertTrue(is_broadcast_target(target))

    def test_legal_union_and_exclusion_targets_are_not_broadcast(self):
        """合法的并集 / 排除 / 交集（含混合写法）仍按普通列表放行。"""
        for target in (
            "jara1 jara2",
            "web1 web2",
            "jara1,!web1",
            "jara1, !web1",
            "jara1 & jara2",
            "web1 &jara2",
            "!web1 jara1",
        ):
            with self.subTest(target=target):
                self.assertFalse(is_broadcast_target(target))

    def test_existing_prefixed_forms_stay_broadcast(self):
        """已一致的前缀形态不得被新规则放宽。"""
        for target in ("&jara1", "!web1", "!jara1", ", !web1", "! !web1", "& &jara1"):
            with self.subTest(target=target):
                self.assertTrue(is_broadcast_target(target))

    def test_broadcast_bodies_unchanged(self):
        """all / 通配符 / 正则主体仍判广播，普通单主机仍放行。"""
        for target in ("all", "*", "~.", "jar*", "web1,all"):
            with self.subTest(target=target):
                self.assertTrue(is_broadcast_target(target))
        self.assertFalse(is_broadcast_target("jara1"))

    def test_separator_only_behavior_unchanged(self):
        """纯分隔符：CLI 维持 fail-closed 判广播；playbook 广播判定为 False，
        但「目标分隔符校验」（``_target_tokens | select | list | length > 0``）
        单独拒绝，两侧都不许为了「一致」而放宽。
        """
        for target in (",", "&&", "!"):
            with self.subTest(target=target):
                self.assertTrue(is_broadcast_target(target))
                self.assertFalse(_playbook_target_broadcast(target))
                # playbook 目标分隔符校验：切得出非空 token 才放行。
                self.assertEqual([t for t in _playbook_target_tokens(target) if t], [])

    def test_replica_patterns_match_playbook_definitions(self):
        """Python 复刻的正则与各 playbook 变量定义逐字一致（防止复刻漂移）。"""
        seen = {"tokens": 0, "prefixed": 0, "broadcast": 0}
        for path in sorted(glob.glob(os.path.join(_PLAYBOOK_DIR, "*.yml"))):
            with open(path, encoding="utf-8") as handle:
                docs = list(yaml.safe_load_all(handle))
            for doc in docs:
                if not isinstance(doc, list):
                    continue
                for play in doc:
                    if not isinstance(play, dict) or not isinstance(play.get("vars"), dict):
                        continue
                    for key, expr in play["vars"].items():
                        if not isinstance(key, str) or not isinstance(expr, str):
                            continue
                        if key.endswith("_prefixed_tokens"):
                            self.assertIn(_PREFIXED_PATTERN, expr, "%s:%s" % (path, key))
                            seen["prefixed"] += 1
                        elif key.endswith("_tokens"):
                            self.assertIn(_TOKEN_PATTERN, expr, "%s:%s" % (path, key))
                            seen["tokens"] += 1
                        elif key.endswith("_broadcast") and key != "_allow_broadcast":
                            self.assertIn("'all' in (", expr, "%s:%s" % (path, key))
                            self.assertIn(_WILDCARD_PATTERN, expr, "%s:%s" % (path, key))
                            self.assertIn(_TILDE_PATTERN, expr, "%s:%s" % (path, key))
                            self.assertIn("reject('match', '[!&]')", expr, "%s:%s" % (path, key))
                            seen["broadcast"] += 1
        self.assertGreaterEqual(seen["tokens"], 13)
        self.assertGreaterEqual(seen["prefixed"], 13)
        self.assertGreaterEqual(seen["broadcast"], 8)

    def test_differential_against_playbook_replica(self):
        """至少 25 个探针与 playbook 广播判定逐字复刻比对，除已知类别差外零分歧。"""
        self.assertGreaterEqual(len(DIFFERENTIAL_PROBES), 25)
        diffs = []
        for probe in DIFFERENTIAL_PROBES:
            cli = is_broadcast_target(probe)
            playbook = _playbook_target_broadcast(probe)
            if cli != playbook:
                diffs.append((probe, cli, playbook))
        self.assertEqual(diffs, [], "CLI 与 playbook 广播判定仍有分歧：%r" % (diffs,))
        # 本次修复的两处操作符 + 空白形态必须归零（两端均判广播）。
        for probe in ("& jara1", "! web1"):
            self.assertTrue(is_broadcast_target(probe), probe)
            self.assertEqual(is_broadcast_target(probe), _playbook_target_broadcast(probe), probe)

    def test_documented_category_differences_are_stable(self):
        """空串/纯空白与纯分隔符的类别差已被两端更早的守卫拦截，且保持不变。"""
        for target in ("", "   "):
            with self.subTest(target=target):
                self.assertFalse(is_broadcast_target(target))
                self.assertTrue(_playbook_target_broadcast(target))
        for target in (",", "&&", "!"):
            with self.subTest(target=target):
                self.assertTrue(is_broadcast_target(target))
                self.assertFalse(_playbook_target_broadcast(target))
                self.assertEqual([t for t in _playbook_target_tokens(target) if t], [])


if __name__ == "__main__":
    unittest.main()
