#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工具链版本一致性测试：防止 pre-commit / requirements / CI 三处漂移。

背景：仓库里 ruff、mypy、bandit、detect-secrets、shellcheck-py、types-PyYAML 的版本同时出现
在 ``requirements-dev.txt``、``.pre-commit-config.yaml``、``.secrets.baseline``
与 ``.github/workflows/ci.yml`` 中。目前这些「须手动同步」的约定只写在注释里，
没有任何测试或门禁强制；只要有一处漏改（例如 requirements-dev 升了 ruff 但
pre-commit 的 ``rev`` 没动），本地 hook 与 CI 直接调用就会给出不同结果。

本文件只读仓库内的配置文件，不联网、不执行任何工具、不修改文件，断言：

a. ruff-pre-commit 的 ``rev``（去掉前导 ``v``）== requirements-dev 的 ruff 版本；
b. mirrors-mypy 的 ``rev``（去 ``v``）== mypy 版本；
c. bandit 的 ``rev`` == requirements-dev 的 bandit 版本；
d. detect-secrets 的 ``rev``（去 ``v``）== ``.secrets.baseline`` 的 ``version``；
e. mirrors-mypy hook 的 ``additional_dependencies`` 里 types-PyYAML 版本
   == requirements-dev 的 types-PyYAML 版本；
f. ``ci.yml`` 的 Mypy type check 命令去掉 ``python3 -m mypy`` 后的参数集合
   == mirrors-mypy hook 的 ``args`` 集合，且六个目标目录都在；
g. shellcheck-py hook 的 ``rev``（去 ``v``）== requirements-dev 的
   shellcheck-py 版本。
"""

import json
import os
import re
import shlex
import unittest

import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REQUIREMENTS_PATH = os.path.join(REPO_ROOT, "requirements-dev.txt")
PRECOMMIT_PATH = os.path.join(REPO_ROOT, ".pre-commit-config.yaml")
SECRETS_BASELINE_PATH = os.path.join(REPO_ROOT, ".secrets.baseline")
CI_PATH = os.path.join(REPO_ROOT, ".github", "workflows", "ci.yml")

# 只匹配固定版本（==）的依赖行；兼容 extra 之外的项目名常见字符。
_REQUIREMENT_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;#]+)")

# mypy 必须覆盖的六个目标目录（与 CI 命令、hook args 保持一致）。
MYPY_TARGETS = ("common", "modules", "menus", "xhm", "benchmarks", "ansible")


def _parse_requirement_entries(lines):
    """把一组依赖声明解析为 {小写包名: 版本}。

    忽略空行、注释（``#`` 之后）、``-r``/``-c`` 等选项行，以及环境标记
    （``;`` 之后）。无法匹配 ``name==version`` 的行跳过。
    """
    entries = {}
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        spec = line.split(";", 1)[0].strip()
        match = _REQUIREMENT_RE.match(spec)
        if match is None:
            continue
        name, version = match.groups()
        entries[name.lower()] = version
    return entries


def _load_requirements():
    with open(REQUIREMENTS_PATH, encoding="utf-8") as handle:
        return _parse_requirement_entries(handle)


def _load_precommit():
    with open(PRECOMMIT_PATH, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _load_secrets_baseline():
    with open(SECRETS_BASELINE_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def _load_ci():
    with open(CI_PATH, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _find_repo(config, marker):
    """按 repo URL 中的标识（如 ``ruff-pre-commit``）查找 pre-commit 仓库。"""
    for repo in (config or {}).get("repos", []):
        if marker in str(repo.get("repo", "")):
            return repo
    return None


def _find_hook(repo, hook_id):
    for hook in repo.get("hooks", []):
        if hook.get("id") == hook_id:
            return hook
    return None


def _strip_leading_v(rev):
    """``v0.17.5`` -> ``0.17.5``；没有前导 v 时原样返回。"""
    text = str(rev)
    return text[1:] if text.startswith("v") else text


def _ci_mypy_step():
    data = _load_ci() or {}
    steps = data.get("jobs", {}).get("quality", {}).get("steps", [])
    for step in steps:
        if step.get("name") == "Mypy type check":
            return step
    return None


class ToolingSyncTest(unittest.TestCase):
    """requirements-dev / pre-commit / CI / secrets 基线的版本与参数对齐。"""

    def _repo(self, marker):
        repo = _find_repo(_load_precommit(), marker)
        self.assertIsNotNone(
            repo,
            "未在 .pre-commit-config.yaml 的 repos 中找到 %r 对应的仓库" % marker,
        )
        return repo

    def test_requirements_contain_expected_tools(self):
        """解析结果必须包含后续断言依赖的工具，防止解析逻辑静默失效。"""
        versions = _load_requirements()
        for name in ("ruff", "mypy", "bandit", "shellcheck-py", "types-pyyaml"):
            self.assertIn(
                name,
                versions,
                "requirements-dev.txt 未解析到 %s==<version>；"
                "请检查该行格式是否仍为 name==version" % name,
            )

    def test_precommit_repos_present(self):
        """四个需要对齐的 hook 仓库必须都在 .pre-commit-config.yaml 中。"""
        config = _load_precommit()
        for marker in (
            "ruff-pre-commit",
            "mirrors-mypy",
            "detect-secrets",
            "PyCQA/bandit",
        ):
            self.assertIsNotNone(
                _find_repo(config, marker),
                "未在 .pre-commit-config.yaml 的 repos 中找到 %r" % marker,
            )

    def test_ci_mypy_step_present(self):
        """ci.yml 的 quality job 必须仍有 Mypy type check 步骤。"""
        step = _ci_mypy_step()
        self.assertIsNotNone(
            step,
            "未在 .github/workflows/ci.yml 的 jobs.quality.steps 中找到 "
            "name 为 'Mypy type check' 的步骤",
        )
        self.assertTrue(
            step.get("run"),
            ".github/workflows/ci.yml 的 Mypy type check 步骤缺少 run 命令",
        )

    def test_ruff_rev_matches_requirements(self):
        """ruff-pre-commit rev（去 v）必须等于 requirements-dev 的 ruff 版本。"""
        versions = _load_requirements()
        ruff_rev = _strip_leading_v(self._repo("ruff-pre-commit").get("rev", ""))
        self.assertEqual(
            ruff_rev,
            versions["ruff"],
            "版本漂移：.pre-commit-config.yaml 的 ruff-pre-commit rev=%r，"
            "requirements-dev.txt 的 ruff==%r；升级时两处必须同步" % (ruff_rev, versions["ruff"]),
        )

    def test_mypy_rev_matches_requirements(self):
        """mirrors-mypy rev（去 v）必须等于 requirements-dev 的 mypy 版本。"""
        versions = _load_requirements()
        mypy_rev = _strip_leading_v(self._repo("mirrors-mypy").get("rev", ""))
        self.assertEqual(
            mypy_rev,
            versions["mypy"],
            "版本漂移：.pre-commit-config.yaml 的 mirrors-mypy rev=%r，"
            "requirements-dev.txt 的 mypy==%r；升级时两处必须同步" % (mypy_rev, versions["mypy"]),
        )

    def test_bandit_rev_matches_requirements(self):
        """bandit hook 的 rev 必须等于 requirements-dev 的 bandit 版本。"""
        versions = _load_requirements()
        bandit_rev = str(self._repo("PyCQA/bandit").get("rev", ""))
        self.assertEqual(
            bandit_rev,
            versions["bandit"],
            "版本漂移：.pre-commit-config.yaml 的 bandit rev=%r，"
            "requirements-dev.txt 的 bandit==%r；升级时两处必须同步"
            % (bandit_rev, versions["bandit"]),
        )

    def test_shellcheck_rev_matches_requirements(self):
        """shellcheck hook 的 rev（去 v）必须等于 requirements-dev 的 shellcheck-py 版本。"""
        versions = _load_requirements()
        shellcheck_rev = _strip_leading_v(self._repo("shellcheck-py").get("rev", ""))
        self.assertEqual(
            shellcheck_rev,
            versions["shellcheck-py"],
            "版本漂移：.pre-commit-config.yaml 的 shellcheck-py rev=%r，"
            "requirements-dev.txt 的 shellcheck-py==%r；升级时两处必须同步"
            % (shellcheck_rev, versions["shellcheck-py"]),
        )

    def test_detect_secrets_rev_matches_baseline(self):
        """detect-secrets rev（去 v）必须等于 .secrets.baseline 的 version。"""
        baseline_version = str(_load_secrets_baseline().get("version", ""))
        secrets_rev = _strip_leading_v(self._repo("detect-secrets").get("rev", ""))
        self.assertEqual(
            secrets_rev,
            baseline_version,
            "版本漂移：.pre-commit-config.yaml 的 detect-secrets rev=%r，"
            ".secrets.baseline 的 version=%r；升级 hook 时必须重新生成基线"
            % (secrets_rev, baseline_version),
        )

    def test_types_pyyaml_dependency_matches_requirements(self):
        """mypy hook 的 types-PyYAML 版本必须等于 requirements-dev 中的版本。"""
        versions = _load_requirements()
        mypy_hook = _find_hook(self._repo("mirrors-mypy"), "mypy")
        self.assertIsNotNone(
            mypy_hook,
            ".pre-commit-config.yaml 的 mirrors-mypy 仓库缺少 id 为 'mypy' 的 hook",
        )
        dependencies = _parse_requirement_entries(mypy_hook.get("additional_dependencies", []))
        self.assertIn(
            "types-pyyaml",
            dependencies,
            ".pre-commit-config.yaml 的 mypy hook 的 additional_dependencies "
            "未找到 types-PyYAML==<version>",
        )
        self.assertEqual(
            dependencies["types-pyyaml"],
            versions["types-pyyaml"],
            "版本漂移：.pre-commit-config.yaml 的 mypy hook 依赖 "
            "types-PyYAML==%r，requirements-dev.txt 的 types-PyYAML==%r；"
            "升级时两处必须同步" % (dependencies["types-pyyaml"], versions["types-pyyaml"]),
        )

    def test_ci_mypy_tokens_match_precommit_args(self):
        """CI 的 mypy 参数集合必须与 pre-commit 的 mypy hook args 完全一致。"""
        step = _ci_mypy_step()
        self.assertIsNotNone(step, "ci.yml 缺少 Mypy type check 步骤")
        tokens = shlex.split(step.get("run") or "")
        self.assertGreaterEqual(
            len(tokens),
            3,
            "ci.yml 的 Mypy type check 命令过短，无法解析：%r" % (step.get("run"),),
        )
        self.assertEqual(
            tokens[:3],
            ["python3", "-m", "mypy"],
            "ci.yml 的 Mypy type check 命令前缀应为 'python3 -m mypy'，实际为 %r"
            % (" ".join(tokens[:3]),),
        )
        ci_args = tokens[3:]

        mypy_hook = _find_hook(self._repo("mirrors-mypy"), "mypy")
        self.assertIsNotNone(
            mypy_hook,
            ".pre-commit-config.yaml 的 mirrors-mypy 仓库缺少 id 为 'mypy' 的 hook",
        )
        hook_args = [str(arg) for arg in mypy_hook.get("args", [])]

        self.assertEqual(
            set(ci_args),
            set(hook_args),
            "mypy 参数漂移：.github/workflows/ci.yml 的 Mypy type check 命令为 %r，"
            ".pre-commit-config.yaml 的 mirrors-mypy hook args 为 %r；"
            "两处参数与目标目录必须逐项一致" % (ci_args, hook_args),
        )
        for directory in MYPY_TARGETS:
            self.assertIn(
                directory,
                ci_args,
                "mypy 参数漂移：ci.yml 的 Mypy type check 命令缺少目标目录 %r" % directory,
            )
            self.assertIn(
                directory,
                hook_args,
                "mypy 参数漂移：.pre-commit-config.yaml 的 mypy hook args "
                "缺少目标目录 %r" % directory,
            )


if __name__ == "__main__":
    unittest.main()
