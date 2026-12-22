# -*- coding: utf-8 -*-
"""5 个 remote playbook 广播判定表达式跨文件逐字比对测试。

``ansible/playbook/remote_command.yml`` / ``remote_config.yml`` /
``remote_clean.yml`` / ``remote_archive.yml`` / ``remote_copy.yml`` 里的广播判定
（token 切分正则、prefixed 切分、段首 ``~``、``all``、全排除段）是手工复制的：
每次只改一处就会造成「两侧口径冲突」，#130 一次改了 5 个文件 38 处全靠人工保证
一致。本文件做三件事，防止口径漂移：

1. 归一化变量名前缀（``_target_`` / ``_scope_`` / ``_src_host_`` /
   ``_dest_host_`` / ``_transfer_to_`` / ``_limit_``）后，断言 ``*_broadcast``
   只落进固定的等价类，且每个等价类的成员清单固定；
2. 断言三组 token 切分表达式（``*_tokens`` / ``*_prefixed_tokens``）在所有
   playbook 间逐字一致；
3. 对每一份表达式断言关键正则片段存在（用不含 ``]`` 的宽松前缀，兼容在途 PR
   把字符类扩成 ``[^,:&!\\s\\]]+`` / ``(^|[,:&!\\s\\]])\\s*~`` 的写法）。

只读 YAML，不改任何 playbook。
"""

import glob
import os
import re
import sys
import unittest
from collections import Counter

import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

_PLAYBOOK_DIR = os.path.join(REPO_ROOT, "ansible", "playbook")

#: 变量名前缀归一化：``_target_tokens`` -> ``_X_tokens``，用于跨文件逐字比较。
_PREFIX_RE = re.compile(r"_(?:target|scope|src_host|dest_host|transfer_to|limit)_")

#: token 切分字符类的宽松前缀：旧版 ``[^,:&!\s]+`` 与 #138 的
#: ``[^,:&!\s\]]+`` 都以此开头，避免硬编码是否转义 ``]``。
_TOKEN_CHAR_CLASS_PREFIX = "[^,:&!\\s"

#: 段首 ``~`` 段边界字符类的宽松前缀：旧版 ``(^|[,:&!\s])\s*~`` 与 #138 的
#: ``(^|[,:&!\s\]])\s*~`` 都以此开头。
_SEGMENT_TILDE_BOUNDARY_PREFIX = "(^|[,:&!\\s"

#: 广播判定（不含仅作 CLI 放行标记的 ``_allow_broadcast``）必须都含有的片段。
_BROADCAST_REQUIRED_FRAGMENTS = (
    (
        _SEGMENT_TILDE_BOUNDARY_PREFIX,
        "段首 ~ 的段边界字符类（前缀 %r）" % _SEGMENT_TILDE_BOUNDARY_PREFIX,
    ),
    ("'all' in (", "all 判定"),
    ("reject('match', '[!&]')", "全排除段判定"),
)

#: 按变量名划分的 7 个广播判定类：类名 -> 必须出现的 playbook（不含 .yml）。
EXPECTED_BROADCAST_VAR_CLASSES = {
    "_allow_broadcast": (
        "remote_archive",
        "remote_clean",
        "remote_command",
        "remote_config",
        "remote_copy",
    ),
    "_target_broadcast": (
        "remote_archive",
        "remote_command",
        "remote_config",
    ),
    "_limit_broadcast": (
        "remote_archive",
        "remote_clean",
        "remote_command",
        "remote_config",
        "remote_copy",
    ),
    "_scope_broadcast": ("remote_clean",),
    "_transfer_to_broadcast": ("remote_archive",),
    "_src_host_broadcast": ("remote_copy",),
    "_dest_host_broadcast": ("remote_copy",),
}

#: 归一化表达式后的等价类：类名 -> 成员（``playbook:变量``）。
#: 三个出站广播（transfer_to / src_host / dest_host）在归一化前缀后逐字同一模板，
#: 必须同组；单侧多改任何一处都会拆散该类，测试即变红。
EXPECTED_BROADCAST_EXPR_CLASSES = {
    "allow_broadcast": (
        "remote_archive:_allow_broadcast",
        "remote_clean:_allow_broadcast",
        "remote_command:_allow_broadcast",
        "remote_config:_allow_broadcast",
        "remote_copy:_allow_broadcast",
    ),
    "target_broadcast": (
        "remote_archive:_target_broadcast",
        "remote_command:_target_broadcast",
        "remote_config:_target_broadcast",
    ),
    "limit_broadcast": (
        "remote_archive:_limit_broadcast",
        "remote_clean:_limit_broadcast",
        "remote_command:_limit_broadcast",
        "remote_config:_limit_broadcast",
        "remote_copy:_limit_broadcast",
    ),
    "scope_broadcast": ("remote_clean:_scope_broadcast",),
    "outbound_broadcast": (
        "remote_archive:_transfer_to_broadcast",
        "remote_copy:_dest_host_broadcast",
        "remote_copy:_src_host_broadcast",
    ),
}

#: 期望的普通 token 切分变量（13 份）。
EXPECTED_TOKEN_VARS = (
    "remote_archive:_limit_tokens",
    "remote_archive:_target_tokens",
    "remote_archive:_transfer_to_tokens",
    "remote_clean:_limit_tokens",
    "remote_clean:_scope_tokens",
    "remote_clean:_target_tokens",
    "remote_command:_limit_tokens",
    "remote_command:_target_tokens",
    "remote_config:_limit_tokens",
    "remote_config:_target_tokens",
    "remote_copy:_dest_host_tokens",
    "remote_copy:_limit_tokens",
    "remote_copy:_src_host_tokens",
)

#: 期望的带前缀 token 切分变量（13 份）。
EXPECTED_PREFIXED_TOKEN_VARS = tuple(
    name.replace("_tokens", "_prefixed_tokens") for name in EXPECTED_TOKEN_VARS
)


def _load_preflight_vars():
    """读取每个 playbook 的 preflight play ``vars``：{playbook名: vars字典}。"""
    result = {}
    pattern = os.path.join(_PLAYBOOK_DIR, "*.yml")
    for path in sorted(glob.glob(pattern)):
        name = os.path.splitext(os.path.basename(path))[0]
        with open(path, encoding="utf-8") as handle:
            docs = list(yaml.safe_load_all(handle))
        for doc in docs:
            if not isinstance(doc, list):
                continue
            for play in doc:
                if not isinstance(play, dict):
                    continue
                play_vars = play.get("vars")
                if not isinstance(play_vars, dict):
                    continue
                if any(
                    isinstance(key, str)
                    and (
                        key == "_allow_broadcast"
                        or key.endswith("_broadcast")
                        or key.endswith("_tokens")
                    )
                    for key in play_vars
                ):
                    result[name] = play_vars
                    break
            if name in result:
                break
    return result


def _collect_definitions():
    """收集所有 playbook 的广播判定 / token 切分表达式。"""
    broadcasts = {}
    tokens = {}
    prefixed_tokens = {}
    for playbook, play_vars in sorted(_load_preflight_vars().items()):
        for var, expr in play_vars.items():
            if not isinstance(var, str) or not isinstance(expr, str):
                continue
            qualified = "%s:%s" % (playbook, var)
            if var.endswith("_prefixed_tokens"):
                prefixed_tokens[qualified] = expr
            elif var.endswith("_tokens"):
                tokens[qualified] = expr
            elif var.endswith("_broadcast"):
                broadcasts[qualified] = expr
    return broadcasts, tokens, prefixed_tokens


def _normalize(expr):
    """去掉 playbook 变量名前缀差异，保留表达式原文（仅压缩首尾空白）。"""
    return _PREFIX_RE.sub("_X_", expr.strip())


def _describe_members(members):
    return "、".join(sorted(members)) if members else "（无）"


def _find_expression_outliers(members, expressions):
    """在待比对成员中找出偏离多数口径的成员：返回 (少数派, 多数派)。"""
    normalized = {member: _normalize(expressions[member]) for member in members}
    counts = Counter(normalized.values())
    if len(counts) <= 1:
        return [], []
    reference = counts.most_common(1)[0][0]
    outliers = [m for m in sorted(members) if normalized[m] != reference]
    consistent = [m for m in sorted(members) if normalized[m] == reference]
    return outliers, consistent


class PlaybookBroadcastVerbatimTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.broadcasts, cls.tokens, cls.prefixed_tokens = _collect_definitions()

    def test_broadcast_variable_classes_are_fixed(self):
        """7 个广播判定变量各自的归属 playbook 必须与预期清单完全一致。"""
        discovered = {}
        for qualified in sorted(self.broadcasts):
            playbook, var = qualified.split(":", 1)
            discovered.setdefault(var, set()).add(playbook)

        problems = []
        expected_vars = set(EXPECTED_BROADCAST_VAR_CLASSES)
        for var in sorted(set(discovered) - expected_vars):
            problems.append(
                "出现预期之外的广播变量类 %s：成员 %s" % (var, _describe_members(discovered[var]))
            )
        for var in sorted(expected_vars - set(discovered)):
            problems.append(
                "缺少广播变量类 %s：预期成员 %s" % (var, EXPECTED_BROADCAST_VAR_CLASSES[var])
            )
        for var in sorted(expected_vars & set(discovered)):
            expected = set(EXPECTED_BROADCAST_VAR_CLASSES[var])
            actual = discovered[var]
            for playbook in sorted(expected - actual):
                problems.append(
                    "%s:%s 缺失：该变量应与 %s 同列 %s 类"
                    % (playbook, var, _describe_members(expected), var)
                )
            for playbook in sorted(actual - expected):
                problems.append(
                    "%s:%s 多出：该变量不属于预期的 %s 类（预期成员 %s）"
                    % (playbook, var, var, _describe_members(expected))
                )
        if problems:
            self.fail("广播变量类成员与预期不一致：\n" + "\n".join(problems))

    def test_broadcast_expressions_fall_into_expected_equivalence_classes(self):
        """归一化前缀后，每类广播表达式必须逐字一致，且等价类划分固定。"""
        expected_members = set()
        member_to_class = {}
        for class_name, members in EXPECTED_BROADCAST_EXPR_CLASSES.items():
            for member in members:
                member_to_class[member] = class_name
                expected_members.add(member)

        problems = []
        actual_members = set(self.broadcasts)
        for member in sorted(expected_members - actual_members):
            problems.append("%s 缺失：预期属于等价类「%s」" % (member, member_to_class[member]))
        for member in sorted(actual_members - expected_members):
            problems.append("%s 多出：未列入任何预期广播等价类" % member)

        for class_name, members in EXPECTED_BROADCAST_EXPR_CLASSES.items():
            present = [m for m in members if m in self.broadcasts]
            if len(present) != len(members):
                continue
            outliers, consistent = _find_expression_outliers(present, self.broadcasts)
            if outliers:
                problems.append(
                    "等价类「%s」内表达式不再逐字一致：%s 与 %s 不同"
                    % (class_name, "、".join(outliers), "、".join(consistent))
                )

        # 等价类划分必须与预期完全相同：防止两类漂移成同一表达式（合并）或
        # 某一类被拆开却恰好各自内部一致。
        actual_groups = {}
        for member, expr in sorted(self.broadcasts.items()):
            actual_groups.setdefault(_normalize(expr), set()).add(member)
        expected_groups = {
            frozenset(members) for members in EXPECTED_BROADCAST_EXPR_CLASSES.values()
        }
        actual_group_sets = {frozenset(members) for members in actual_groups.values()}
        for group in sorted(actual_group_sets - expected_groups, key=sorted):
            class_names = {member_to_class.get(member, "未预期") for member in group}
            problems.append(
                "实际等价类 %s 与预期划分不符：成员分属预期类 %s"
                % (_describe_members(group), _describe_members(class_names))
            )
        for group in sorted(expected_groups - actual_group_sets, key=sorted):
            problems.append(
                "预期等价类 %s 未保持逐字一致（类内被拆分或成员缺失）" % _describe_members(group)
            )

        if problems:
            self.fail("广播判定表达式等价类校验失败：\n" + "\n".join(problems))

    def test_token_split_expressions_are_verbatim_identical(self):
        """13 份 ``*_tokens`` 与 13 份 ``*_prefixed_tokens`` 归一化后必须逐字一致。"""
        problems = []
        cases = (
            ("*_tokens", self.tokens, set(EXPECTED_TOKEN_VARS)),
            ("*_prefixed_tokens", self.prefixed_tokens, set(EXPECTED_PREFIXED_TOKEN_VARS)),
        )
        for label, actual, expected in cases:
            for member in sorted(expected - set(actual)):
                problems.append("%s 缺失：预期名为 %s 的切分表达式" % (member, label))
            for member in sorted(set(actual) - expected):
                problems.append("%s 多出：未列入预期 %s 清单" % (member, label))
            present = sorted(expected & set(actual))
            if not present:
                continue
            outliers, consistent = _find_expression_outliers(present, actual)
            if outliers:
                problems.append(
                    "%s 切分表达式不逐字一致：%s 与其余 %d 份（如 %s）不同"
                    % (label, "、".join(outliers), len(consistent), consistent[0])
                )
        if problems:
            self.fail("token 切分表达式跨文件比对失败：\n" + "\n".join(problems))

    def test_key_subexpressions_present_in_every_definition(self):
        """每份切分 / 广播判定都必须含关键正则片段（宽松前缀，兼容 #138）。"""
        problems = []
        for label, mapping in (
            ("*_tokens", self.tokens),
            ("*_prefixed_tokens", self.prefixed_tokens),
        ):
            for member, expr in sorted(mapping.items()):
                if _TOKEN_CHAR_CLASS_PREFIX not in expr:
                    problems.append(
                        "%s（%s）缺少 token 切分字符类前缀 %r"
                        % (member, label, _TOKEN_CHAR_CLASS_PREFIX)
                    )
        for member, expr in sorted(self.broadcasts.items()):
            _, var = member.split(":", 1)
            if var == "_allow_broadcast":
                # 仅承载 CLI 显式放行标记，不是广播判定本身。
                continue
            for fragment, description in _BROADCAST_REQUIRED_FRAGMENTS:
                if fragment not in expr:
                    problems.append("%s 缺少关键片段：%s（%r）" % (member, description, fragment))
        if problems:
            self.fail("关键子表达式缺失：\n" + "\n".join(problems))


if __name__ == "__main__":
    unittest.main()
