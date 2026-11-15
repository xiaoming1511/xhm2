# Python 代码规范（xhm 框架）

本文件是本仓 Python 代码风格的**唯一约定来源**。工具配置在
[`pyproject.toml`](../pyproject.toml)，编辑器行为在 [`.editorconfig`](../.editorconfig)，
提交钩子在 [`.pre-commit-config.yaml`](../.pre-commit-config.yaml)。

## 1. 依据与工具

| 项目 | 取值 |
|---|---|
| 规范依据 | PEP 8（风格）、PEP 257（文档字符串）、PEP 585/604（类型注解，待迁移） |
| 检查/格式化工具 | **ruff**（Lint + Format 一体，当前 Python 生态事实标准） |
| 行宽 | 100（现有代码 99.9% 的行不超过 100，取此值避免大规模重排） |
| 目标 Python | 3.8+（与 `requirements.txt` 声明一致） |
| 编码/换行 | UTF-8 / LF |
| 缩进 | 4 空格（YAML/JSON 2 空格） |

## 2. 启用与关闭的规则

启用的规则族（见 `pyproject.toml` 的 `select`）：

```
E W     pycodestyle —— PEP 8 风格
F       pyflakes    —— 未使用导入/变量、重复定义
I       isort       —— 导入分组与排序
N       pep8-naming —— 命名规范
B       flake8-bugbear        —— 常见逻辑陷阱
C4      flake8-comprehensions —— 推导式写法
SIM     flake8-simplify       —— 可简化写法
RUF     ruff 自有规则
```

显式关闭的规则，以及**为什么**：

| 规则 | 关闭原因 |
|---|---|
| `RUF001/002/003` | 本项目注释、告警文案是中文，全角标点（，。：（））是预期写法，不是「易混淆 Unicode 字符」。开启会产生 5798 条纯噪声。 |
| `E501`（行长） | ruff 官方说明：使用 `ruff format` 时 E501 与之职责重叠，行长应由格式化器负责；剩余超长行基本是不可拆分的中文字符串与注释。现状 83 行超 100 字符，随分批 `ruff format` 收敛。 |

按目录放宽（`per-file-ignores`）：

| 范围 | 放宽项 | 原因 |
|---|---|---|
| `tests/**` | `N806 N812 N803` | 测试夹具里用小写化后的类名/常量作参数名更直观 |
| `tests/**` | `E402` | 测试需先布置 `sys.path` 再导入被测模块 |
| `tests/**` | `RUF012` | 用类属性存放用例数据列表，测试不做原地修改 |
| `tests/**` | `SIM117` | 嵌套 `with` 便于分段断言与定位失败点 |
| `**/__init__.py` | `F401` | 包入口按惯例显式导入做重导出 |

**特别注意**：`common/utils.py`、`common/ansible_ops.py` 等是**兼容门面**，
用 `# noqa: E402,F401  门面再导出，勿删` 标注的导入块**不得**被
`ruff check --fix` 自动删除（历史上曾误删 `ConfigParseError` 导致全仓
`ImportError`）。新增再导出时同样要加这行注释。

## 3. 日常用法

```bash
# 检查（CI 门禁就是这一条）
python -m ruff check .

# 自动修复可安全修复的问题
python -m ruff check --fix .

# 查看统计
python -m ruff check --statistics .

# 格式化（本仓尚未全量执行，见第 5 节）
python -m ruff format .
```

`ruff` 未加入 PATH 时用 `python -m ruff`；也可 `pip install ruff` 后直接用 `ruff`。

## 4. 提交前门禁

```bash
pip install pre-commit
pre-commit install          # 之后每次 git commit 自动检查
pre-commit run --all-files  # 手动跑全仓
```

CI 里等价于一条命令：`python -m ruff check .`（返回非 0 即阻断合并）。

## 5. 尚未完成的迁移（已登记，非「已达标」）

| 项 | 现状 | 计划 |
|---|---|---|
| PEP 585/604 类型注解（`Dict` → `dict`、`Optional[X]` → `X \| None`） | 未迁移，约 1500 处 | 按模块分批，配合 `ruff check --select UP006,UP045 --fix`；需确认目标环境 ≥3.9 或已启用 `from __future__ import annotations` |
| `ruff format` 全量格式化 | 未执行 | 单独一次「纯格式化」提交，避免与逻辑改动混在同一 diff |
| `E501` 存量 83 行 | 已忽略 | 随上一条一并收敛后，可从 `ignore` 移除 |

## 6. 与既有评审结论的关系

本仓已通过多轮代码评审（安全、退出码、fail-closed 等），相关约束散落在代码
注释的「评审 P1-x / P2-x」标记中。**风格问题按本文件处理，行为约束按那些
注释与 `tests/` 里的回归用例处理**，两者不互相替代。
