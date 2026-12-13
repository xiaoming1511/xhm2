#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lightweight in-repo code quality checks."""

from __future__ import annotations

import ast
import os
from dataclasses import dataclass
from typing import Any, Iterable, Union

from common.utils import safe_print

_EXCLUDED_DIRS = {
    "__pycache__",
    ".git",
    ".idea",
    ".venv",
    ".pytest_cache",
    ".mypy_cache",
    "build",
    "backup",
    "archive",
    "dist",
    "docs",
    "runtime",
    "temp",
}

_EXCLUDED_FILE_NAMES = {
    "temp.py",
}


_ANNOTATION_CORE_FILES = {
    "common/ansible_ops.py",
    "common/audit.py",
    "common/clickhouse_client.py",
    "common/cli.py",
    "common/file_lock.py",
    "common/framework_config.py",
    "common/mysql_client.py",
    "common/output.py",
    "common/parallel_utils.py",
    "common/path_validator.py",
    "common/secret_tool.py",
    "common/ssh_utils.py",
    "menus/hshyj/hshyj.py",
    "menus/menu_tools.py",
    "modules/alert/sendsms/alert.py",
    "modules/alert/sendsms/send_sms.py",
    "modules/deploy/beifen/beifen.py",
    "modules/deploy/beifen/beifen_checksum.py",
    "modules/deploy/beifen/beifen_deploy.py",
    "modules/deploy/beifen/beifen_rollback.py",
    "modules/deploy/deploy_sync/deploy_sync.py",
    "modules/monitor/check_nacos/check_nacos.py",
    "modules/monitor/dispatch_monitor/dispatch_monitor.py",
    "modules/monitor/process_monitor/monitor.py",
    "modules/sql/sql_dml/__main__.py",
    "modules/sql/sql_dml/dml_safety.py",
    "modules/tools/del_redis.py",
    "modules/tools/manage_service.py",
    "xhm/__main__.py",
    "xhm/remote_cmd.py",
}

#: 仓库根（用于把白名单路径解析成真实文件，判断名单是否还可信）
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def annotation_core_files(repo_root: str | None = None) -> list[str]:
    """返回白名单中**当前真实存在**的文件（相对仓库根，排序）。

    白名单是手写的，模块改名/删除后会留下失效条目。以前这种失效是「静默
    不匹配」，规则看起来在生效、实际漏检；这里显式过滤，并让
    :func:`stale_annotation_core_files` 把失效条目报出来。

    Args:
        repo_root: 仓库根，默认本模块所在的仓库

    Returns:
        存在的白名单文件相对路径列表
    """
    root = repo_root or _REPO_ROOT
    return sorted(rel for rel in _ANNOTATION_CORE_FILES if os.path.isfile(os.path.join(root, rel)))


def stale_annotation_core_files(repo_root: str | None = None) -> list[str]:
    """返回白名单里已不存在于仓库中的条目（应当删除或改名）。"""
    root = repo_root or _REPO_ROOT
    return sorted(
        rel for rel in _ANNOTATION_CORE_FILES if not os.path.isfile(os.path.join(root, rel))
    )


# 函数节点（普通函数 + 异步函数）
# OCR：isinstance 第二参必须是类元组——typing.Union 别名在
# Python<3.10 上抛 TypeError（本模块仍带 pre-3.8 fallback，不能假设
# 3.10+）。保留 Union 别名供类型标注，另备 tuple 供 isinstance。
_FuncNode = Union[ast.FunctionDef, ast.AsyncFunctionDef]
_FUNC_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass
class QualityIssue:
    """A single code quality issue."""

    file: str
    line: int
    rule: str
    message: str
    severity: str = "warning"


class CodeQualityChecker:
    """Run simple AST-based code quality checks."""

    def __init__(self, project_dir: str | None = None):
        """Initialize the checker."""
        self._project_dir = project_dir or os.getcwd()
        self._base_dir = os.path.abspath(self._project_dir)
        # 评审（性能）：同一文件在 run_all_checks 里会被 8~10 个检查项反复解析，
        # 这里按路径缓存 AST，避免重复 IO + 解析。
        self._tree_cache: dict[str, ast.Module | None] = {}
        # 父指针表按 tree 缓存：原来每个 ImportFrom 节点都重建一次全树映射（O(k×N)）
        self._parent_map_cache: dict[int, dict[ast.AST, ast.AST]] = {}

    def _iter_python_files(self, path: str | None = None) -> Iterable[str]:
        """Yield Python source files that belong to the active quality scope."""
        target = os.path.abspath(path or self._project_dir)
        # OCR：os.walk 对单文件路径产出为空——传单个 .py 文件会静默得到
        # 空报告（看起来像"全部通过"）。显式处理文件目标（非 .py 跳过）。
        if os.path.isfile(target):
            if target.endswith(".py") and not self._should_exclude_file(target):
                yield target
            return
        for root, dirs, files in os.walk(target):
            dirs[:] = [d for d in dirs if d not in _EXCLUDED_DIRS]
            for filename in files:
                if not filename.endswith(".py"):
                    continue
                filepath = os.path.join(root, filename)
                if self._should_exclude_file(filepath):
                    continue
                yield filepath

    def _parse_file(self, filepath: str) -> ast.Module | None:
        """Parse one Python source file, returning None on failure.

        AST 结果按路径缓存（评审：性能），同一轮检查内只解析一次。
        """
        key = os.path.abspath(filepath)
        if key in self._tree_cache:
            return self._tree_cache[key]
        try:
            with open(filepath, "r", encoding="utf-8") as handle:
                tree = ast.parse(handle.read(), filename=filepath)
        except (SyntaxError, OSError) as exc:
            # OCR：质量门不能对解析失败/不可读文件静默放行——
            # tree=None 会让所有检查"无话可说"。至少留下痕迹。
            tree = None
            safe_print("[!] 代码质量检查跳过无法解析的文件 {}: {}".format(filepath, exc))
        self._tree_cache[key] = tree
        return tree

    def _relpath(self, filepath: str) -> str:
        """Return a normalized relative path for exclusion checks."""
        return os.path.relpath(filepath, self._base_dir).replace("\\", "/")

    def _should_exclude_file(self, filepath: str) -> bool:
        """Return whether one file should be excluded from quality checks."""
        relpath = self._relpath(filepath)
        basename = os.path.basename(filepath)
        if basename in _EXCLUDED_FILE_NAMES:
            return True
        if relpath.startswith((".agents/", ".codex/")):
            return True

        tree = self._parse_file(filepath)
        if tree is None:
            return False
        return self._is_compat_reexport(tree)

    def _is_compat_reexport(self, tree: ast.AST) -> bool:
        """Detect compatibility shims that only re-export another module."""
        body = list(getattr(tree, "body", []))
        if body:
            first = body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                body = body[1:]
        if not body:
            return False
        return all(
            isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names)
            for node in body
        )

    def _iter_functions(
        self,
        path: str | None = None,
    ) -> Iterable[tuple[str, ast.AST, _FuncNode]]:
        """Yield parsed function nodes together with their source file path."""
        for filepath in self._iter_python_files(path):
            tree = self._parse_file(filepath)
            if tree is None:
                continue
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield filepath, tree, node

    def check_function_length(
        self,
        path: str | None = None,
        max_lines: int = 50,
    ) -> list[QualityIssue]:
        """Check functions for line count."""
        issues: list[QualityIssue] = []
        for filepath, _, node in self._iter_functions(path):
            # end_lineno 需 3.8+；旧解释器按子节点最大行号推算，避免 AttributeError
            end = getattr(node, "end_lineno", None) or max(
                (getattr(child, "lineno", 0) or 0 for child in ast.walk(node)), default=node.lineno
            )
            func_lines = end - node.lineno + 1
            if func_lines > max_lines:
                issues.append(
                    QualityIssue(
                        file=filepath,
                        line=node.lineno,
                        rule="function_length",
                        message="函数 {} 长度为 {} 行，超过限制 {} 行".format(
                            node.name, func_lines, max_lines
                        ),
                    )
                )
        return issues

    def check_file_length(
        self,
        path: str | None = None,
        max_lines: int = 500,
    ) -> list[QualityIssue]:
        """Check files for line count."""
        issues: list[QualityIssue] = []
        for filepath in self._iter_python_files(path):
            try:
                with open(filepath, "r", encoding="utf-8") as handle:
                    line_count = sum(1 for _ in handle)
            except (OSError, UnicodeDecodeError) as exc:
                # OCR：与 _parse_file 同口径——质量门不能对不可读文件静默放行，
                # 否则「无法检查」会被报告成「通过」。
                safe_print("[!] 代码质量检查跳过无法读取的文件 {}: {}".format(filepath, exc))
                continue
            if line_count > max_lines:
                issues.append(
                    QualityIssue(
                        file=filepath,
                        line=0,
                        rule="file_length",
                        message="文件长度为 {} 行，超过限制 {} 行".format(line_count, max_lines),
                    )
                )
        return issues

    def check_complexity(
        self,
        path: str | None = None,
        max_complexity: int = 10,
    ) -> list[QualityIssue]:
        """Check functions for simple cyclomatic complexity."""
        issues: list[QualityIssue] = []
        for filepath, _, node in self._iter_functions(path):
            complexity = self._calculate_complexity(node)
            if complexity > max_complexity:
                issues.append(
                    QualityIssue(
                        file=filepath,
                        line=node.lineno,
                        rule="complexity",
                        message="函数 {} 复杂度为 {}，超过限制 {}".format(
                            node.name, complexity, max_complexity
                        ),
                    )
                )
        return issues

    def _calculate_complexity(self, node: _FuncNode) -> int:
        """Calculate cyclomatic complexity for one function (评审 P2-7 口径修正).

        复杂度 = 1（基准）
        + 每个 if/for/while/except/with 分支
        + 每个 `and`/`or` 布尔运算符（不计 not，亦不重复计 BoolOp 节点）

        通过 AST 遍历累计，修复原先漏计布尔表达式的问题。
        """
        branch_nodes = (
            # OCR 批次二十五：补 AsyncFor/AsyncWith——async 分支此前漏计
            ast.If,
            ast.For,
            ast.AsyncFor,
            ast.While,
            ast.ExceptHandler,
            ast.With,
            ast.AsyncWith,
        )
        score = 1
        for child in ast.walk(node):
            if isinstance(child, branch_nodes):
                score += 1
            elif isinstance(child, ast.BoolOp):
                # 每个 and/or 运算符 +1（len(values)-1），BoolOp 节点本身不再 +1
                score += len(child.values) - 1
        return score

    def check_missing_docstrings(
        self,
        path: str | None = None,
    ) -> list[QualityIssue]:
        """Check functions for docstrings."""
        issues: list[QualityIssue] = []
        for filepath, _, node in self._iter_functions(path):
            if ast.get_docstring(node):
                continue
            issues.append(
                QualityIssue(
                    file=filepath,
                    line=node.lineno,
                    rule="missing_docstring",
                    message="函数 {} 缺少 docstring".format(node.name),
                )
            )
        return issues

    def check_module_docstrings(
        self,
        path: str | None = None,
    ) -> list[QualityIssue]:
        """Check Python modules for a non-empty module-level docstring.

        评审 P2-7：文件头部应有说明职责的模块级 docstring；
        跳过 ``__init__.py``（作为包标记文件允许空）与仅含占位模板的空洞内容。
        """
        issues: list[QualityIssue] = []
        for filepath in self._iter_python_files(path):
            basename = os.path.basename(filepath)
            if basename == "__init__.py":
                continue
            tree = self._parse_file(filepath)
            if tree is None:
                continue
            body = ast.get_docstring(tree)
            if body and body.strip():
                continue
            issues.append(
                QualityIssue(
                    file=filepath,
                    line=1,
                    rule="module_docstring",
                    message="模块 {} 缺少模块级 docstring".format(filepath),
                )
            )
        return issues

    def check_placeholder_docstrings(
        self,
        path: str | None = None,
    ) -> list[QualityIssue]:
        """Check for template-generated empty docstrings (评审 P2-7).

        识别 add_docstrings.py 模板批量生成的空洞内容：以占位词为主的 docstring
        （如「xx 参数」「返回值说明」「:param」「Args:」但无实质描述）。
        """
        placeholder_markers = ("返回值说明", "参数说明", "TODO 描述", "此处填写")
        low_value_marker = " 参数"
        issues: list[QualityIssue] = []
        for filepath, _, node in self._iter_functions(path):
            doc = ast.get_docstring(node)
            if not doc:
                continue
            stripped = doc.strip()
            if not stripped:
                continue
            # 空洞判定：以占位词为主的短文本（≤40 字）才判为空洞，
            # 避免误伤含有 "参数" 一词的实质描述
            if any(marker in stripped for marker in placeholder_markers) and len(stripped) <= 40:
                issues.append(
                    QualityIssue(
                        file=filepath,
                        line=node.lineno,
                        rule="placeholder_docstring",
                        message="函数 {} 的 docstring 为模板空洞内容".format(node.name),
                    )
                )
            elif low_value_marker in stripped and len(stripped) <= 24:
                issues.append(
                    QualityIssue(
                        file=filepath,
                        line=node.lineno,
                        rule="placeholder_docstring",
                        message="函数 {} 的 docstring 疑似空洞（仅参数占位）".format(node.name),
                    )
                )
        return issues

    def check_missing_annotations(self, path: str | None = None) -> list[QualityIssue]:
        """检查核心模块白名单内的类型注解缺口（评审 P1-15）。

        只对 _ANNOTATION_CORE_FILES 内**存在**的文件生效（失效条目见
        :func:`stale_annotation_core_files`）；规则：顶层/嵌套函数缺少返回注解，
        或任一参数（self/cls 除外）缺少注解。

        Returns:
            问题列表
        """
        issues: list[QualityIssue] = []
        core_files = set(annotation_core_files())
        for filepath in self._iter_python_files(path):
            rel = self._relpath(filepath)
            if rel not in core_files:
                continue
            tree = self._parse_file(filepath)
            if tree is None:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, _FUNC_TYPES):
                    continue
                if node.returns is None:
                    issues.append(
                        QualityIssue(
                            filepath,
                            node.lineno,
                            "missing_annotation",
                            "函数 {} 缺少返回类型注解（核心模块）".format(node.name),
                        )
                    )
                    continue
                # OCR 批次二十五：补齐 posonlyargs/*args/**kwargs——
                # 规则承诺「任一参数缺少注解」，这三类被静默跳过
                params = (
                    list(getattr(node.args, "posonlyargs", []))
                    + list(node.args.args)
                    + list(node.args.kwonlyargs)
                )
                for extra in (node.args.vararg, node.args.kwarg):
                    if extra is not None:
                        params.append(extra)
                for arg in params:
                    if arg.arg in ("self", "cls"):
                        continue
                    if arg.annotation is None:
                        issues.append(
                            QualityIssue(
                                filepath,
                                node.lineno,
                                "missing_annotation",
                                "函数 {} 的参数 {} 缺少类型注解（核心模块）".format(
                                    node.name, arg.arg
                                ),
                            )
                        )
                        break
        return issues

    @staticmethod
    def _is_banned_module(module: str) -> bool:
        """判断模块名是否属于包内绝对导入禁令范围（评审 P2-14）。

        ``modules.xxx`` / ``xhm.modules.xxx`` / ``xhm.common.xxx`` 在脚本
        模式下不可靠；``xhm.version`` 等包自引用不属于禁令。

        Args:
            module: ImportFrom 节点的模块名

        Returns:
            是否属于禁令范围
        """
        return (
            module == "modules"
            or module.startswith("modules.")
            or module == "xhm.modules"
            or module.startswith("xhm.modules.")
            or module == "xhm.common"
            or module.startswith("xhm.common.")
        )

    def check_module_imports(self, path: str | None = None) -> list[QualityIssue]:
        """检查模块级包内绝对导入（评审 P2-14：AGENTS.md 导入规范）。

        ``from modules.xxx`` / ``from xhm.modules.xxx`` 等模块级导入在
        crontab 脚本模式下依赖脆弱的 sys.path 前提；只允许出现在函数体内
        （延迟导入）或经 common.importer 惰性化。``from xhm.version`` 等
        包自引用不属于禁令范围；tests/ 目录的测试文件按惯例允许模块级
        导入被测模块，不参与本规则。

        Returns:
            问题列表
        """
        issues: list[QualityIssue] = []
        for filepath in self._iter_python_files(path):
            rel = self._relpath(filepath)
            # OCR 批次二十五：恢复乱码注释——tests 目录（xhm/tests/... 与
            # 根 tests/... 两种布局）整体跳过注解检查
            if self._is_test_path(rel):
                continue
            tree = self._parse_file(filepath)
            if tree is None:
                continue
            issues.extend(self._tree_import_issues(tree, filepath))
        return issues

    @staticmethod
    def _is_test_path(rel: str) -> bool:
        """判断相对路径是否属于测试文件（tests 目录或 test_ 前缀）。"""
        rel_parts = rel.split("/")
        return "tests" in rel_parts or any(part.startswith("test_") for part in rel_parts)

    def _tree_import_issues(self, tree: ast.Module, filepath: str) -> list[QualityIssue]:
        """遍历单文件 AST，收集模块级包内绝对导入问题。"""
        issues: list[QualityIssue] = []
        for node in ast.walk(tree):
            # OCR：`import modules.foo` 与 `from modules.foo import x`
            # 有完全相同的脚本模式 sys.path 依赖，只查 ImportFrom
            # 会让前者逃过规则。
            if isinstance(node, ast.Import):
                issues.extend(self._import_node_issues(tree, node, filepath))
                continue
            if isinstance(node, ast.ImportFrom):
                issues.extend(self._import_from_node_issues(tree, node, filepath))
        return issues

    def _import_node_issues(
        self, tree: ast.Module, node: ast.Import, filepath: str
    ) -> list[QualityIssue]:
        """收集 ``import modules.foo`` 形式的模块级导入问题。"""
        issues: list[QualityIssue] = []
        for alias in node.names:
            if self._is_banned_module(alias.name) and self._is_at_module_scope(tree, node):
                issues.append(
                    QualityIssue(
                        filepath,
                        node.lineno,
                        "module_import",
                        "模块级导入了包内模块 {}：请改为函数内导入或 common.importer".format(
                            alias.name
                        ),
                    )
                )
        return issues

    def _import_from_node_issues(
        self, tree: ast.Module, node: ast.ImportFrom, filepath: str
    ) -> list[QualityIssue]:
        """收集 ``from modules.foo import x`` 形式的模块级导入问题。"""
        if not node.module:
            return []
        if not self._is_banned_module(node.module):
            return []
        if not self._is_at_module_scope(tree, node):
            return []
        return [
            QualityIssue(
                filepath,
                node.lineno,
                "module_import",
                "模块级导入了包内模块 {}：请改为函数内导入或 common.importer".format(node.module),
            )
        ]

    def _is_at_module_scope(self, tree: ast.AST, node: ast.AST) -> bool:
        """判断 ImportFrom 节点是否处于模块顶层（祖先链上无函数定义）。

        构建父指针表后沿祖先上溯：若途中经过 FunctionDef/AsyncFunctionDef
        则为函数内导入（非模块作用域）；否则视为模块级。

        评审（性能）：父指针表按 tree 缓存，避免每个 ImportFrom 节点都重建
        一次全树映射（原为 O(k×N)）。
        """
        cache_key = id(tree)
        parent_map = self._parent_map_cache.get(cache_key)
        if parent_map is None:
            parent_map = {
                child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)
            }
            self._parent_map_cache[cache_key] = parent_map
        current = node
        while current in parent_map:
            parent = parent_map[current]
            if isinstance(parent, _FUNC_TYPES):
                return False
            current = parent
        return True

    def run_all_checks(self, path: str | None = None) -> dict[str, Any]:
        """Run all quality checks."""
        return {
            "function_length": self.check_function_length(path),
            "file_length": self.check_file_length(path),
            "complexity": self.check_complexity(path),
            "missing_docstring": self.check_missing_docstrings(path),
            "module_docstring": self.check_module_docstrings(path),
            "placeholder_docstring": self.check_placeholder_docstrings(path),
            "missing_annotation": self.check_missing_annotations(path),
            "module_import": self.check_module_imports(path),
        }

    def generate_report(self, results: dict[str, Any]) -> str:
        """Generate a compact text report."""
        lines = ["=" * 60, "代码质量检查报告", "=" * 60, ""]
        total_issues = 0
        for rule_name, issues in results.items():
            lines.append("{}: {}".format(rule_name, len(issues) or "passed"))
            total_issues += len(issues)
            for issue in issues[:5]:
                lines.append("  - {}".format(issue.message))
            if len(issues) > 5:
                lines.append("  ... 还有 {} 个问题".format(len(issues) - 5))
        lines.extend(
            [
                "",
                "=" * 60,
                "总计: {} 个问题".format(total_issues),
                "=" * 60,
            ]
        )
        return "\n".join(lines)


_checker: CodeQualityChecker | None = None


def get_checker(project_dir: str | None = None) -> CodeQualityChecker:
    """Return the global code quality checker."""
    global _checker
    resolved_dir = project_dir or os.getcwd()
    if _checker is None or _checker._project_dir != resolved_dir:
        _checker = CodeQualityChecker(resolved_dir)
    return _checker


def check_code_quality(path: str | None = None) -> dict[str, Any]:
    """Run code quality checks."""
    # OCR：get_checker 以 cwd 为根——传入 cwd 之外的目录时 _relpath 产出
    # ../ 前缀，白名单/tests 过滤/排除目录全部失效。以 path 推导项目根。
    if path:
        base = path if os.path.isdir(path) else os.path.dirname(os.path.abspath(path))
        checker = get_checker(base)
    else:
        checker = get_checker()
    return checker.run_all_checks(path)


def format_quality_report(results: dict[str, Any]) -> str:
    """Format quality check results."""
    checker = get_checker()
    return checker.generate_report(results)
