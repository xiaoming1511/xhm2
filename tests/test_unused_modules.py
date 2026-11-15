#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""零引用模块守卫。

`common/` 下有 8 个模块（合计约 2000 行）从未被任何代码 import —— 它们是早期
设计的框架骨架（日志、重试、性能采样、进度条、插件、告警抽象），后来实际
用的是另一套实现。留着有两个真实代价：

1. 误导：新人看到 `common/logger.py`、`common/error_handler.py` 会以为框架
   自带日志与重试能力，照着写了才发现根本没生效；
2. 继续增长：没有守卫的话，下一个"先写好放着"的模块也会这样沉淀下来。

这里不删文件（仓库外可能有脚本 import，删除不可逆），只做两件事：
- 把清单固定下来（谁、多少行、为什么没用），让"死代码"从不知情变成知情；
- 一旦某个模块**被引用**了，或出现**新的**零引用模块，测试就失败，逼着做决定。
"""
import os
import re
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

# 已知零引用模块：模块名 -> 说明（为什么留着 / 何时可以删）
#
# 2026-11-15：monitoring / profiler / error_handler / performance / logger /
# progress / alerting / base_exec / plugin 这 9 个模块（约 2452 行）经
# Open Code Review 全量扫描 + 引用复核，确认零引用，已整体移入
# archive/unused_modules/ 存档。此处清空但保留机制：
# 以后再出现「刻意留着但暂时没人用」的骨架模块时，按同样格式登记。
KNOWN_UNUSED = {}

_SKIP_DIRS = {".git", ".venv", "__pycache__", "archive", "node_modules"}


def _iter_py_files():
    for current, dirs, files in os.walk(REPO_ROOT):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in files:
            if name.endswith(".py"):
                yield os.path.join(current, name)


def _read(path):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as handle:
            return handle.read()
    except OSError:
        return ""


def _common_modules():
    directory = os.path.join(REPO_ROOT, "common")
    return [f[:-3] for f in sorted(os.listdir(directory))
            if f.endswith(".py") and f != "__init__.py"]


def _referenced(module, blobs, self_path):
    """判断某模块是否被 `common/<module>.py` 之外的文件引用。

    不能只靠一个宽松正则：`from common import inventory_monitoring as monitoring`
    里的别名会让 `\\bmonitoring\\b` 误命中，把零引用的 monitoring.py 认成「有人用」。
    这里把 `from common import ...` 拆成名字列表逐个比对，别名不参与比较。
    """
    dotted = re.compile(r"\bcommon\.%s\b" % re.escape(module))
    direct = re.compile(r"\bimport\s+common\.%s\b" % re.escape(module))
    from_common = re.compile(r"from\s+common\s+import\s+([^\n#]+)")

    for path, text in blobs.items():
        if path == self_path:
            continue
        if dotted.search(text) or direct.search(text):
            return True
        for match in from_common.finditer(text):
            names = [item.split(" as ")[0].strip()
                     for item in match.group(1).split(",")]
            if module in names:
                return True
    return False


class UnusedModuleGuardTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.blobs = {path: _read(path) for path in _iter_py_files()}

    def test_known_unused_modules_are_still_unused(self):
        """白名单里的模块一旦被引用，就该从清单里摘掉（说明它活了）。"""
        for module, reason in KNOWN_UNUSED.items():
            path = os.path.join(REPO_ROOT, "common", module + ".py")
            self.assertTrue(os.path.isfile(path), "白名单模块不存在: {}".format(path))
            self.assertFalse(
                _referenced(module, self.blobs, path),
                "common/{}.py 现在被引用了（{}），请从 KNOWN_UNUSED 中移除，"
                "并确认它真的接进了主链路。".format(module, reason))

    def test_no_new_unused_modules(self):
        """新增 common 模块必须真的被用到，否则会又沉淀一批死代码。"""
        offenders = []
        for module in _common_modules():
            if module in KNOWN_UNUSED:
                continue
            path = os.path.join(REPO_ROOT, "common", module + ".py")
            if not _referenced(module, self.blobs, path):
                offenders.append("common/{}.py".format(module))
        self.assertEqual(
            offenders, [],
            "以下 common 模块没有任何引用：{}\n"
            "请把它们接入主链路、删除，或（若是刻意保留的骨架）"
            "连同理由加入 KNOWN_UNUSED。".format(", ".join(offenders)))

    def test_whitelist_has_reason(self):
        for module, reason in KNOWN_UNUSED.items():
            self.assertTrue(reason and len(reason) >= 8,
                            "{} 需要写明保留理由".format(module))


if __name__ == "__main__":
    unittest.main(verbosity=2)
