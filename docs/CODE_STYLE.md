# Python 代码规范（xhm 框架）

本文件是本仓 Python 代码风格的**唯一约定来源**。工具配置在
[`pyproject.toml`](../pyproject.toml)，编辑器行为在 [`.editorconfig`](../.editorconfig)，
提交钩子在 [`.pre-commit-config.yaml`](../.pre-commit-config.yaml)。

## 1. 依据与工具

| 项目 | 取值 |
|---|---|
| 规范依据 | PEP 8（风格）、PEP 257（文档字符串）、PEP 585/604（类型注解，已迁移，见第 5 节） |
| 检查/格式化工具 | **ruff**（Lint + Format 一体，当前 Python 生态事实标准） |
| 类型检查工具 | **mypy**（固定 2.4.1，命令行全局 `--strict --ignore-missing-imports` 是门禁，另在 `pyproject.toml` 用通配 pattern 覆盖五个包与 `ansible/inventory` 两个脚本的全部源文件，见第 4 节；需 Python ≥ 3.10） |
| 行宽 | 100（现有代码 99.9% 的行不超过 100，取此值避免大规模重排） |
| 目标 Python | 3.13.17+（与 `requirements.txt` 声明一致） |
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
| `E501`（行长） | ruff 官方说明：使用 `ruff format` 时 E501 与之职责重叠，行长应由格式化器负责；剩余超长行基本是不可拆分的中文字符串与注释。全量格式化后按 ruff 口径仍余 12 行（中文按双宽计），均为不可拆分的长字符串与注释，故继续忽略。 |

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

# 格式化（已全量执行，见第 5 节）
python -m ruff format .
```

`ruff` 未加入 PATH 时用 `python -m ruff`；也可 `pip install ruff` 后直接用 `ruff`。

改底层函数签名前，先列出全部调用点，避免漏改：

```bash
python -m xhm impact common.ssh_utils.run_remote_command   # 定义 + 导入点 + 调用点
python -m xhm impact run_remote_command --json             # 机器可读，便于脚本核对
python -m xhm impact push_file --all                       # 连 archive/ 一起扫
```

它用 AST 扫描，能同时命中 `from X import f`、`mod.f(...)` 与门面再导出三种形态
（`grep` 只能命中其中一种），输出形如 `common/checksum.py:87  ...`，改完逐条核对即可。

### CI 质量门禁

`.github/workflows/ci.yml` 在 push/PR 上执行：

- lint-and-test（Python 3.13.17/3.14）：ruff check + format check + 单元测试；
- quality（Python 3.13.17）：pre-commit 全仓检查、mypy strict、覆盖率（**分支口径**，
  阈值 98）、Ansible playbook 语法检查、清单应用矩阵自检（E1-E7 阻断）、Ansible lint、
  actionlint（workflow 语义）、zizmor（workflow 供应链安全，auditor 档）、
  pip-audit（依赖漏洞：运行时 lock + dev 直接清单 + 已安装环境）；
- benchmark：性能基准回归；smoke：真实 MySQL/Redis/SSH 最小集成。

覆盖率步骤同时开启「弃用警告即错误」，本地可用同口径复现：

```bash
PYTHONWARNINGS="error::DeprecationWarning,error::PendingDeprecationWarning" \
  coverage run --branch --source=common,menus,modules,xhm -m unittest discover -s tests
coverage report --fail-under=98
```

## 4. 提交前门禁

```bash
pip install pre-commit
pre-commit install          # 之后每次 git commit 自动检查
pre-commit run --all-files  # 手动跑全仓
```

CI 里等价于一条命令：`python -m ruff check .`（返回非 0 即阻断合并）。

### 文件卫生 hooks（pre-commit-hooks）

`pre-commit-hooks` 块补充了四个文件卫生检查，全部只校验、不修改文件。
该 repo 当前钉在 **v6.0.0**（2025-08-09），要求 hook 环境运行在 **Python ≥ 3.9**：
本机与 CI 的 quality job（3.13.17）满足，也满足 mirrors-mypy 的 ≥ 3.10 要求，
本仓不新增约束。

| hook | 拦截内容 |
| --- | --- |
| `check-toml` | TOML 语法错误（本仓唯一 TOML 是 `pyproject.toml`） |
| `check-symlinks` | 断链符号链接（目标不存在） |
| `destroyed-symlinks` | 符号链接被普通文件替换（链接语义被静默破坏） |
| `forbid-submodules` | 引入 git submodule（本仓不使用子模块） |

- **当前基线**：仓库 0 个符号链接、无 `.gitmodules`，`pyproject.toml` 语法合法。
  因此 `check-symlinks` / `forbid-submodules` 无匹配文件时会显示 **Skipped**，
  这是 pre-commit 的正常行为，不是失败。
- **本地命令**：

  ```bash
  pre-commit run check-toml --all-files
  pre-commit run check-symlinks --all-files
  pre-commit run destroyed-symlinks --all-files
  pre-commit run forbid-submodules --all-files
  # 或一次跑全仓
  pre-commit run --all-files
  ```

- **回退方式**：删除 `.pre-commit-config.yaml` 中对应的 `- id: ...` 行即可；
  这些 hook 不修改文件内容，回退不影响其它门禁。

### mypy hook

pre-commit 现已包含 mypy（在 ruff 之后执行），检查范围与 CI 的
`Mypy type check` 步骤逐字对齐：

```bash
python3 -m mypy --strict --ignore-missing-imports common modules menus xhm benchmarks ansible
```

- **版本同步**：`.pre-commit-config.yaml` 的 mirrors-mypy `rev` 必须与
  `requirements-dev.txt` 的 `mypy==2.4.1` 一致（`additional_dependencies`
  里的 `types-PyYAML==6.0.12.20261206` 同样如此），升级时三处一起改。
- **Python 版本要求**：mypy 2.4.1 要求 **Python ≥ 3.10**。本机与 CI 的
  quality job（3.13.17）满足；lint-and-test 矩阵 3.13.17/3.14 也满足。
- hook 使用 `pass_filenames: false` 全量检查六个目录，避免只看改动文件而漏掉
  跨模块错误；hook 环境首次运行会下载 mirrors-mypy 镜像并安装类型 stub，需要网络。
- CI 仍保留独立的 `Mypy type check` 步骤作为兜底：pre-commit 与其重复执行
  是可接受的，任一失败都会阻断合并。

### mypy 严格化范围（per-module strict）

CI 与 pre-commit 自 2026-12-12 起在命令行直接加 `--strict`，作为全局门禁
（未注解的函数体、隐式 Any 等都会报错）。`pyproject.toml` 的 `[tool.mypy]` /
`[[tool.mypy.overrides]]` 段用通配 pattern 覆盖五个包的全部源文件，并用裸模块名
覆盖 `ansible/inventory` 下的两个独立脚本（该目录无 `__init__.py`），主要用于
本地裸跑 `mypy`（不带 `--strict`）时沿用同一套严格开关，使本地口径与门禁
一致。当前覆盖范围（五个包 + `ansible/inventory` 两个独立脚本，共 132 个 `.py`，全部纳入）：

| 模块 pattern | 说明 |
|---|---|
| `benchmarks.*` | 性能基准套件（`benchmarks/`） |
| `common.*` | 公共基础库（`common/`） |
| `menus.*` | 菜单与交互入口（`menus/`） |
| `modules.*` | 业务模块（`modules/`） |
| `xhm.*` | CLI 入口与内置命令（`xhm/`） |
| `check_app_matrix` | `ansible/inventory` 应用矩阵自检（裸模块名） |
| `check_parity` | `ansible/inventory` 清单等价校验（裸模块名） |

> 六批严格化的逐模块清单已收敛为上面的通配，不再逐项维护；各批的纳入
> 范围与错误数变化保留在下方作为**历史记录**。

第二批（2026-12）新增 10 个 pattern、共 20 个源文件（含 `__init__.py`）；
纳入前按 per-module 口径实测 38 个 strict 错误，修复后为 0。

第三批（2026-12，低错误文件）新增 22 个 pattern、共 22 个源文件；纳入前按
per-module 口径实测 54 个 strict 错误，修复后为 0。全仓 strict 由
**223 errors / 32 files** 降至 **169 errors / 10 files**，剩余 10 个均为大
文件（`process_monitor`、`run_ansible`、`gonghao`、`dpzs`、`execute_sql`、
`menu_registry`、`terminal_ui`、`dml_runner`、`mysql_client` 等），留待后续批次。

第四批（2026-12，四个中型文件）新增 4 个 pattern：
`modules.sql.execute_sql.task_types`（15）、`menus.menu_registry`（13）、
`common.terminal_ui`（13）、`modules.sql.sql_dml.dml_runner`（11），共 52 个
strict 错误，修复后全部归零。全仓 strict 由 **169 errors / 10 files** 降至
**117 errors / 6 files**，剩余 6 个文件为 `process_monitor`（26）、
`run_ansible`（25）、`gonghao`（21）、`dpzs`（19）、`execute_sql`（15）、
`mysql_client`（11），留待后续批次。

第五批（2026-12，SQL 执行核心）新增 2 个 pattern：
`common.mysql_client`（11）、`modules.sql.execute_sql.execute_sql`（15），共 26
个 strict 错误，修复后全部归零。全仓 strict 由 **117 errors / 6 files** 降至
**91 errors / 4 files**，剩余 4 个文件为 `process_monitor`（26）、
`run_ansible`（25）、`gonghao`（21）、`dpzs`（19），留待后续批次。

第六批（2026-12，收官，剩余四个大文件）新增 4 个 pattern：
`modules.monitor.process_monitor.monitor`（26）、
`modules.deploy.run_ansible.run_ansible`（25）、
`modules.monitor.gonghao.gonghao`（21）、
`modules.report.dpzs_data.dpzs`（19），共 91 个 strict 错误，修复后全部归零。
全仓 strict 由 **91 errors / 4 files** 降至 **0 errors / 0 files**；至此
`python3 -m mypy --strict common modules menus xhm benchmarks ansible --ignore-missing-imports`
全绿，无排除文件。

**为什么当初分六批而不是一次打开**：在 `6259ee0` 上对 `common modules menus xhm
benchmarks` 跑 `mypy --strict` 共 **344 个既有错误 / 50 个文件**，集中在历史
业务模块（`process_monitor` 44、`run_ansible` 35、`gonghao` 23、`dpzs` 20、
`execute_sql` 18 等）。第二批纳入并给 `common.utils` 补 `__all__` 后，同一
命令降至 **223 个错误 / 32 个文件**（其中 `attr-defined` 再导出错误由 82 降
到 0）。第三批低错误文件纳入后再降至 **169 个错误 / 10 个文件**，第四批
四个中型文件降至 **117 个错误 / 6 个文件**，第五批 SQL 执行核心两个文件降
至 **91 个错误 / 4 个文件**，第六批收官四个大文件降至 **0 个错误**。当初
不一次性打开，是因为存量错误会让类型门禁长期红灯、逐渐被绕过；按模块纳入
让新增代码从一开始就受严格约束，存量目录再逐个收敛，最终全仓归零。以上为
历史过程记录；全仓归零后已于 **2026-12-12** 把 CI 与 pre-commit 的门禁命令
切换为全仓 `--strict`（回退方式见下）。

**如何把新模块纳入**：五个包（`common/`、`modules/`、`menus/`、`xhm/`、
`benchmarks/`）下的新文件已被通配 pattern 自动覆盖，**无需逐个加 pattern**，
新代码直接按 strict 写注解即可。只有新增顶层目录（不在上述五个包内）时，
才需要往 `pyproject.toml` 的 `[[tool.mypy.overrides]]` 的 `module` 列表加
`"<新包>.*"`；若是没有 `__init__.py` 的独立脚本目录（如 `ansible/inventory/`），
则加裸模块名（如 `check_parity`、`check_app_matrix`）。

日常只需两步验证：

1. 跑全仓基线命令：
   `python3 -m mypy --strict common modules menus xhm benchmarks ansible --ignore-missing-imports`，
   确认 0 errors（被导入模块的错误也在其中，一并处理）。
2. 负向对照：在新增文件里临时写一个未注解的 `def`，确认裸跑
   `python3 -m mypy common modules menus xhm benchmarks ansible --ignore-missing-imports`
   （不带 `--strict`）同样报 `no-untyped-def` 且退出码非 0，然后还原。
   若目标模块经 `common.utils` 门面导入其它模块的名字，`--strict` 会在目标
   文件里报 `attr-defined`（`no_implicit_reexport` 认为这些名字未再导出）。
   门面已在 `common/utils.py` 用 `__all__` 显式声明再导出名单；新增门面名字
   时把它加进该列表即可，不要用 `# type: ignore` 压掉。

**回退方式**：把 CI（`.github/workflows/ci.yml`）与 pre-commit
（`.pre-commit-config.yaml`）的命令改回 `--check-untyped-defs` 即可回退门禁。
`pyproject.toml` 的 per-module override 现在只影响本地裸跑 mypy（不带参数），
删除它不会撤销命令行的全局 `--strict`。

**配置写法注意**：mypy 2.4.1 仍会把 per-module override 里的 `strict = true`
当成全局开关（2026-12-12 用 2.4.1 复测：只给一个模块开 strict，未列出的模块
也会被按 strict 报错），因此配置里逐项展开 strict 的开关；`warn_redundant_casts` /
`warn_unused_configs` 只支持全局配置，无法放进 per-module 段，严格范围内这两项不生效。

### detect-secrets hook（secret 扫描）

pre-commit 还接入了轻量 secret 扫描 [detect-secrets](https://github.com/Yelp/detect-secrets)，
在提交前拦住误写入的凭据（密码、token、私钥、高熵字符串）：

```yaml
  - repo: https://github.com/Yelp/detect-secrets
    rev: v1.5.0
    hooks:
      - id: detect-secrets
        args: ['--baseline', '.secrets.baseline']
```

- **版本绑定**：hook `rev` 固定为 `v1.5.0`，必须与 `.secrets.baseline`
  的 `"version"` 一致。升级 hook 时用同一版本重新生成并审计基线，
  否则 hook 会因版本不一致改写基线并以退出码 3 失败。
- **基线策略**：`.secrets.baseline` 收录仓库内已发生过的命中，且**逐条
  人工审计**（`is_secret: false`）。当前 24 条全部确认是测试假密码、
  CI 一次性 sshd/Nacos/MySQL 凭据或占位值，不是任何真实环境凭据；
  基线只用于让这些历史行不再重复报警，**不是**对真实凭据的豁免。
  新增 secret 不在基线内，hook 会直接失败。
- **不要大范围豁免**：不使用 `--exclude-files tests/` 之类的目录级排除，
  也不提交未审计的基线。确属测试假阳性时，优先在命中行加
  `# pragma: allowlist secret` 并写明原因，再更新基线。
- **常用命令**：

  ```bash
  # 交互式审计基线（逐条确认 true/false positive）
  detect-secrets audit .secrets.baseline
  # 新增/变更后重新生成基线（需要与 hook 相同版本）
  detect-secrets scan > .secrets.baseline
  # 只跑 secret 扫描
  pre-commit run detect-secrets --all-files
  ```

- hook 环境首次运行需要网络下载依赖；CI 的 `quality` job 已经执行
  `pre-commit run --all-files`，因此该扫描会自动生效，无需额外 job。

### bandit hook（轻量 SAST）

pre-commit 还接入了 [bandit](https://github.com/PyCQA/bandit) 做轻量静态安全
扫描（SAST），与 detect-secrets（凭据扫描）并列。门禁**阻断 medium/medium
及以上问题**（high/high 曾长期为 0；中危项已完成逐项数据流审计，见下方
「当前基线」）：

```yaml
  - repo: https://github.com/PyCQA/bandit
    rev: 1.9.4
    hooks:
      - id: bandit
        args: [--recursive, --severity-level=medium, --confidence-level=medium, common, modules, menus, xhm, benchmarks]
        pass_filenames: false
        types: [python]
```

- **版本绑定**：hook `rev` 固定为 `1.9.4`，`requirements-dev.txt` 里的
  `bandit==1.9.4` 必须与之同步。bandit 1.9.x 起 `python_requires >= 3.10`；
  本仓最低 Python 已上调到 3.13.17，满足该要求，hook 环境需用受支持的解释器
  运行（本机可用 3.12.16 venv，CI quality 用 3.13.17），不再以 3.9 为理由钉旧版。
- **扫描范围**：只扫生产包 `common`、`modules`、`menus`、`xhm`、`benchmarks`；
  **不扫** `tests/`（测试夹具里故意的不安全写法不是生产告警）和 `archive/`
  （历史归档脚本）。这是扫描范围决策，不是逐行豁免，也不用文件/目录级
  `--exclude` 掩盖单个命中。`pass_filenames: false` 与 mypy hook 一致：每次
  全量扫描五个目录，而不是只看本次改动文件。
- **门禁级别**：`--severity-level=medium --confidence-level=medium`。该级别下
  当前**零未处理命中**。注意 bandit 的 B608（SQL 字符串拼接）是
  **MEDIUM/LOW**：置信度为 LOW，误报多，暂不纳入阻断；需要时按下方命令
  查看完整报告并逐条 triage。
- **本地完整报告**：

  ```bash
  # 3.11+ 环境由 requirements-dev.txt 安装；其他版本手动装同版本
  python3 -m pip install bandit==1.9.4
  # 完整报告（所有级别）
  python3 -m bandit -r common modules menus xhm benchmarks
  # 与门禁完全一致（只有 medium/medium 及以上会阻断）
  python3 -m bandit -r --severity-level=medium --confidence-level=medium common modules menus xhm benchmarks
  # 只看低置信度的 B608（SQL 拼接），逐条核对数据流
  python3 -m bandit -r -t B608 common modules menus xhm benchmarks
  # 只跑 pre-commit 的 bandit hook
  pre-commit run bandit --all-files
  ```

- **triage 原则**：先做**行为不变**的修复（参数化 / 标识符白名单）；确属
  误报时才在命中行用**行级** `# nosec Bxxx # 原因`，理由必须写清数据流
  （值从哪来、上游已有哪些校验），并在 PR 中逐条列出。禁止用 `--exclude` /
  目录级排除掩盖真实问题，也不写 `skips` 大名单。
- **当前基线**：门禁级别（medium/medium 及以上）下 0 处未处理命中；所有
  命中均为误报，已逐行标注：
  - `B108` ×1（`common/remote_ops.py` 的 `DENY_EXACT_PATHS` 中 `"/tmp"`）：
    这是删除/清理时**拒绝**的系统目录名单成员，不是写入临时文件；
  - `B324` ×3（`common/checksum.py`、`common/file_lock.py`、
    `modules/deploy/beifen/beifen.py`）：MD5/SHA1 仅用于文件校验和锁键
    派生，非密码学/安全用途；
  - `B602` ×3（`common/utils.py` 的 `run_command` / `run_command_rc` /
    `run_foreground_command`）：`shell` 是默认 `False` 的关键字参数，
    且 `shell=True` 只接受字符串命令（`_reject_shell_with_sequence`
    拒绝序列 + `True`），本仓调用点均未传 `shell=True`。
- **低置信度 B608（MEDIUM/LOW，不在门禁内）**：`common/mysql_charset.py`、
  `modules/sql/execute_sql/hint_analyzer.py`、`modules/sql/param_core.py`
  共 5 处已逐条审计并加行级 nosec，理由分别是：库名先经
  `_DB_IDENT_PATTERN.fullmatch` 白名单校验、表名先经 `_resolve_table_key`
  白名单校验且字面量经 `_sql_literal_escape` 转义、表名来自受信配置且
  `paramname`/`value`/`sep` 经 `sql_quote` 转义。B608 置信度为 LOW，误报多，
  暂不纳入阻断；新增拼接仍应在评审中按上述数据流核对。
- **负向对照**：临时在 `xhm/` 下放入含硬编码 `/tmp` 路径（如
  `TMP_DIR = "/tmp/x"`）的文件，`pre-commit run bandit --all-files` 会以
  B108（Medium/Medium）失败；删除后恢复全绿。
- **回退方式**：把 `.pre-commit-config.yaml` 的 bandit `args` 改回
  `--severity-level=high --confidence-level=high` 即可（或删除该条目），
  不影响其他 hook 与 CI。

### shellcheck hook（shell 脚本 lint）

pre-commit 还接入了 [shellcheck](https://www.shellcheck.net/)（经
[shellcheck-py](https://github.com/shellcheck-py/shellcheck-py) 提供跨平台
二进制 wheel），对仓库内的 shell 脚本做静态检查：

```yaml
  - repo: https://github.com/shellcheck-py/shellcheck-py
    rev: v0.11.0.1
    hooks:
      - id: shellcheck
        args: [--severity=warning]
        types: [text]
        files: '\.(sh|bash)$|^bin/(xhm|xhm-env|ansible-global/ansible[^/]+)$'
```

- **扫描范围**：全部 **11 个**脚本。
  - 带扩展名 6 个：`bin/ansible-global/install.sh`、
    `modules/sql/execute_sql/temp.sh`、`modules/monitor/nginx_max/nginx_max.sh`、
    `modules/monitor/gonghao/cpLog4week.sh`、`modules/monitor/gonghao/cpftp.sh`、
    `completions/xhm.bash`。
  - 无扩展名入口 5 个：`bin/xhm`、`bin/xhm-env`、
    `bin/ansible-global/ansible221`、`bin/ansible-global/ansible-playbook221`、
    `bin/ansible-global/ansible-inventory221`。
  - `archive/` 下没有 shell 脚本。`completions/xhm.bash` 原先因
    SC2034/SC2207 被排除，修复后已纳入门禁。
- **为什么需要 `types: [text]` + `files` 正则**：pre-commit 用 identify 给
  文件打标签，identify 只对**可执行**文件读取 shebang 来判定 shell。上述 5 个
  无扩展名脚本在 git 中均为 **100644（非可执行）**，只能得到 `text` 标签、
  得不到 `shell` 标签；因此只删掉 `files:` 或只改 `types` 都无法覆盖它们。
  这里把 `types` 放宽为 `[text]`，再用 `files` 正则同时匹配扩展名脚本和这 5
  个入口。文件模式改为 100755 属于行为变化（它们当前不能直接执行），不在本
  hook 范围内，故没有改权限。
- **门禁级别**：`--severity=warning`，即 **warning + error 阻断，info/style
  不阻断**。加入门禁时 warning 级只有 1 条 SC2188（见下）；后续修掉
  `xhm.bash` 的 SC2034 与 9 处 SC2207，当前 11 个脚本 warning 级为 **0**。
- **忽略的 info（预期行为，不阻断，也不加 disable）**：
  - `nginx_max.sh:118` **SC2029**：`ssh ... "n=$(grep -c '${keyword}' ...)"`
    里的 `${keyword}`/`${LOG_PATH}` **有意在客户端展开**后再发到远端，属于
    脚本设计，不是漏转义；
  - `cpLog4week.sh:19` **SC1091**：`source ~/.bashrc` 是运行时可选行为，
    shellcheck 不跟随外部文件，属预期；
  - `bin/xhm-env:90` **SC2317**：该文件被 `source`，`return 0 2>/dev/null`
    之后的路径在静态分析看来不可达，属预期提示（默认级别只有这一条）；
  - `bin/xhm` 默认级别**无任何输出**。只有手动执行 `shellcheck -x bin/xhm`
    跟随 source 到 `bin/xhm-env` 时，才会在 `bin/xhm` 内额外报 3 条
    **SC2317**（`exec` 之后的兜底语句在静态分析看来不可达）；hook 不带 `-x`，
    因此这 3 条不进入门禁；
  - `bin/ansible-global/ansible{,-playbook,-inventory}221` 的 **SC2086** ×3：
    `exit ${PIPESTATUS[0]}` 的引号 info 建议（`PIPESTATUS` 是数字，warning 级
    不报，暂不改动）。
- **SC2188 修复**：`cpLog4week.sh` 原用裸 `> "${tmp_file}"` 截断临时文件，
  shellcheck 报「重定向没有命令」（语义正确但写法可疑）。改为
  `: > "${tmp_file}"`，`:` 是 no-op 命令，截断/创建行为完全一致。
- **SC2034/SC2207 修复（`completions/xhm.bash`）**：改用
  `COMP_WORDS[1]` 识别一级子命令后，`prev` 成了赋值后不再读取的死变量，
  删除其 `local` 声明与赋值（SC2034）。9 处
  `COMPREPLY=( $(compgen -W ... ) )` 依赖分词（SC2207），改为统一的
  `_xhm_compreply` 辅助函数：用 `while IFS= read -r line` 按行收集候选到
  `COMPREPLY`。候选集合、前缀过滤（`compgen -- "${cur}"`）与
  `xhm help --commands` 为空时回退 `help version` 的行为均保持不变；不使用
  bash 4 的 `mapfile`（macOS `/bin/bash` 为 3.2）。
- **版本绑定**：hook `rev` 固定为 `v0.11.0.1`（对应 shellcheck-py 0.11.0.1 /
  shellcheck 0.11.0），不要写 `latest`；shellcheck-py 自带 mac/Linux 二进制
  wheel，无需系统预装 shellcheck，首次运行会下载 hook 环境（需网络）。
- **本地运行**：

  ```bash
  # 只跑 shellcheck hook（全仓，会包含 5 个无扩展名入口）
  pre-commit run shellcheck --all-files
  # 或直接扫描全部 11 个脚本
  shellcheck -S warning bin/xhm bin/xhm-env \
    bin/ansible-global/ansible221 \
    bin/ansible-global/ansible-playbook221 \
    bin/ansible-global/ansible-inventory221 \
    bin/ansible-global/install.sh \
    modules/sql/execute_sql/temp.sh \
    modules/monitor/nginx_max/nginx_max.sh \
    modules/monitor/gonghao/cpLog4week.sh \
    modules/monitor/gonghao/cpftp.sh \
    completions/xhm.bash
  # 查看默认级别（含 info），核对上面列出的预期 info
  shellcheck bin/xhm bin/xhm-env
  ```

- CI 的 `quality` job 已执行 `pre-commit run --all-files`，该 hook 自动生效，
  无需新增 CI job。`requirements-dev.txt` 另装同版本 `shellcheck-py==0.11.0.1`
  供 actionlint 检查 workflow 的 `run:` 块（见下节）。**回退方式**：删除
  `.pre-commit-config.yaml` 中的 shellcheck 条目（或把 `args` 放宽到默认
  级别），不影响其他 hook 与 CI。

### shfmt（shell 格式化）

pre-commit 还接入了 [shfmt](https://github.com/mvdan/sh)（经
[pre-commit-shfmt](https://github.com/scop/pre-commit-shfmt) 的
`language: python` hook，安装时由 shfmt-py 包装下载对应平台的二进制），
对与 shellcheck 相同的 **11 个**脚本做格式化：

```yaml
  - repo: https://github.com/scop/pre-commit-shfmt
    rev: v3.15.0-1
    hooks:
      - id: shfmt
        args: [--write, -i, '4', -ci, -sr]
        types: [text]
        files: '\.(sh|bash)$|^bin/(xhm|xhm-env|ansible-global/ansible[^/]+)$'
```

- **扫描范围**：与 shellcheck 完全一致，共 11 个脚本——6 个带扩展名
  （`install.sh`、`temp.sh`、`nginx_max.sh`、`cpLog4week.sh`、`cpftp.sh`、
  `xhm.bash`）与 5 个无扩展名入口（`bin/xhm`、`bin/xhm-env`、
  `bin/ansible-global/{ansible221,ansible-playbook221,ansible-inventory221}`）。
- **参数含义**：`-i 4` 为 4 空格缩进；`-ci` 缩进 `switch`/`case` 分支；
  `-sr` 在重定向操作符后保留空格（如 `2> /dev/null`）。`--write` 让 hook
  直接改写文件，因此 pre-commit 失败时文件已被格式化，`git add` 后重跑即可。
- **与 `.editorconfig` 的对应关系**：`.editorconfig` 的 `[*.sh]` 规定
  `indent_size = 4`，与 `-i 4` 一致；`-ci`/`-sr` 是 shfmt 的补充约定，
  `.editorconfig` 无法表达，统一写在 hook 参数里。无扩展名入口不受
  `[*.sh]` 覆盖，但在同一 hook 下仍按 4 空格格式化。
- **为什么需要 `types: [text]` + `files` 正则**：原因同 shellcheck——identify
  只对**可执行**文件读取 shebang 判定 shell，5 个无扩展名入口在 git 中均为
  **100644**，只能得到 `text` 标签；若保留默认 `types: [shell]` 会被静默跳过。
  hook 只改写文件内容，**不会改动文件模式**，100644 仍保持 100644；是否把
  入口改为 100755 属行为变化，另行讨论，不在格式化提交内。
- **本次提交是纯格式化**：11 个脚本中 10 个有变更（`cpLog4week.sh` 原本已
  符合规范），差异仅为缩进、续行位置、case 分支缩进与 `;;` 换行、重定向
  空格、case 模式 `|` 两侧空格、算术表达式空格等；命令、参数、引号、变量
  展开与 heredoc/多行字符串内容均未改变。可用
  `shfmt -i 4 -ci -sr -d` 复核（无输出即符合规范），并配合
  `bash -n` / `shellcheck -S warning` 证明语义未变。
- **版本绑定**：hook `rev` 固定为 `v3.15.0-1`（对应 shfmt 3.15.0），不要写
  `latest`；首次运行会下载 hook 环境（需网络）。
- **本地运行**：

  ```bash
  # 只检查（输出 diff，不改文件）
  shfmt -i 4 -ci -sr -d \
    bin/xhm bin/xhm-env \
    bin/ansible-global/ansible221 \
    bin/ansible-global/ansible-playbook221 \
    bin/ansible-global/ansible-inventory221 \
    bin/ansible-global/install.sh \
    modules/sql/execute_sql/temp.sh \
    modules/monitor/nginx_max/nginx_max.sh \
    modules/monitor/gonghao/cpLog4week.sh \
    modules/monitor/gonghao/cpftp.sh \
    completions/xhm.bash
  # 就地格式化
  shfmt -i 4 -ci -sr -w <同上文件列表>
  # 或只跑 hook（全仓）
  pre-commit run shfmt --all-files
  ```

- CI 的 `quality` job 已执行 `pre-commit run --all-files`，该 hook 自动生效，
  无需新增 CI job。**回退方式**：删除 `.pre-commit-config.yaml` 中的 shfmt
  条目即可，不影响其他 hook 与 CI；已格式化的文件无需回滚。

### ansible-lint（ansible/ playbook lint）

CI 的 `quality` job 在 Ansible 语法检查之后执行
[ansible-lint](https://ansible.readthedocs.io/projects/lint/)，对 `ansible/`
下的 playbook、`playbook/tasks/*.yml`、`inventory/`（`hosts.yml`、`group_vars`、
`host_vars`）做静态检查。它补上了 `check-yaml`（有意排除 `ansible/`）与
`ansible-playbook --syntax-check` 之间的空白：shell 用法、`changed_when`、
文件权限、任务命名等规则此前无人拦截。

- **版本**：`ansible-lint==26.11.1`，固定写在 `requirements-dev.txt`
  （marker `python_version >= "3.12"`，只随 quality job 安装），与同 job 的
  `ansible-core==2.21.5` 配套；该版本要求 `ansible-core >= 2.16.19`（且排除
  2.17.*），2.21.5 满足。不要改成 `latest`，规则集会随版本漂移。
- **profile**：`production`（规则集见 `ansible-lint -P`）。历史沿革：
  `basic` → `moderate` 时实测 13 项命名类告警（12 × `name[template]`、
  1 × `name[casing]`），已行为不变修复；`moderate` 为 0 后接入
  `production`，实测 19 项已逐项修复（其中权限显式化等行为变化见下），
  当前 `production` 为 0。CI 追加 `--strict`：warning 级也阻断（非 0
  退出），不再被静默；当前 `production + --strict` 实测 0 failure、
  0 warning。`moderate` 收敛为下限：任何更低档位都不应回退。
- **production 19 项修复清单**（4 / 9 / 5 / 1）：
  - `fqcn`（1 项）：`remote_archive.yml` 的 `ansible.builtin.archive` 改为
    canonical `community.general.archive`。该模块本就由 community.general
    提供（ansible-core 内置 routing 只是重定向），canonical 化零行为变化。
  - `risky-file-permissions`（4 项）：
    - `remote_archive.yml` 压缩任务显式 `mode: "0644"`（与默认 umask 022
      的创建结果一致）；
    - `remote_archive.yml` 传输 copy 显式 `mode: preserve`（未指定 mode 时
      copy 本就沿用源文件权限，等价）；
    - `remote_copy.yml` 控制机中转目录 `mode: "0700"`（内含被传输文件，
      相对默认 umask 022 是收紧）；
    - `remote_copy.yml` 目标目录 `mode: "0755"`（与默认 umask 022 一致）。
  - `risky-shell-pipe`（9 项）：9 个多行 shell（`manage_service.yml` 两个
    状态任务、`tasks/start.yml`、`tasks/status.yml`、`tasks/stop.yml`）
    首行加 `set -o pipefail`。逐条审计管道：`grep -q` / `head` 提前退出会
    使上游 `ps`/`ss` 收到 SIGPIPE（rc=141），pipefail 下成功路径会被误判
    为失败，故把状态探测的 `grep -Eq` 改为 `grep -E ... >/dev/null`、
    验证任务的 `grep -qF` 改为 `grep -F ... >/dev/null`（读完全部输入）；
    命令替换里的 `| head -1` 因赋值状态不被使用而不影响任务结果。未用
    `ignore_errors` / `failed_when: false` 掩盖。
  - `no-changed-when`（5 项）：`manage_service.yml` 端口型启动/停止
    （`command` + `notify`）、进程型启动（`shell`）、`tasks/start.yml`
    process_restart、`tasks/stop.yml` 停止任务显式 `changed_when: true`，
    保持原「执行即 changed」语义与 handler 通知；失败仍由 `failed_when`
    或 rc 判定。任何带 `notify` 的任务均不使用 `changed_when: false`。
- **行为变化**：
  - 权限显式化：归档包固定 0644、传输 copy 使用 preserve、控制机中转目录
    0700、目标目录 0755。0700 相对默认 umask 022 是收紧；0755 对已存在且
    权限不同的目录会强制改写为 0755。
  - pipefail：管道中任一环节失败会立即以非零退出，错误更早暴露；已按上述
    方式消除 `grep -q` / `head` 的 SIGPIPE 误判，真实成功路径仍为 rc=0。
  - `changed_when: true`：显式化原「命令执行即 changed」的可观察行为，
    handler 通知保持不变。
- **扫描范围**：`ansible/` 整目录（当前 27 个文件，ansible-lint 实际处理
  26 个 YAML/playbook 文件）。配置在仓库根 `.ansible-lint`：
  - `profile: production` 与 CI 的 `--profile production --strict` 一致
    （`--strict` 是 CLI 行为开关，不写进配置）；
  - `extra_vars` 提供 `target` / `service` / `hostvars` 等 dummy 值。playbook
    的 `hosts:` / `name:` 引用运行期由 `-e` 传入的变量，ansible-lint 内部
    执行 `ansible-playbook --syntax-check` 时没有 CLI 变量，会误判 undefined；
    这些值只参与语法解析，不执行任何任务，与 CI 语法检查步骤的 `VARS` 同源。
- **skip_list**：**为空**。basic profile 的 17 条初始告警全部是 YAML 格式
  （flow mapping 缩进、逗号后多余空格、超长行），已按行为不变原则修复
  （折叠 Jinja 表达式只改变源码换行，渲染结果逐字对比一致）；没有需要
  豁免的规则。
- **本地运行**（需 `ansible-core 2.21.5`、`ansible-lint 26.11.1`、
  `community.general 14.1.0`）：

  ```bash
  # 与 CI 完全一致（在仓库根执行，自动读取 .ansible-lint；--strict 让 warning 也阻断）
  ansible-lint --profile production --strict ansible/

  # 下限对照：moderate / basic 也应为 0，防止规则回退
  ansible-lint --profile moderate ansible/
  ansible-lint --profile basic ansible/
  ```

- **回退方式**：去掉 CI `Ansible lint` 步骤的 `--strict`，即回到只阻断
  failure（production 规则集不变）；把 `.ansible-lint` 的 `profile` 与 CI
  `Ansible lint` 步骤改回 `moderate`，即可恢复到 19 项不阻断的状态；彻底
  移除则删除 `.github/workflows/ci.yml` 中的 `Ansible lint` 步骤、
  `requirements-dev.txt` 的 `ansible-lint` 行与根目录 `.ansible-lint` 即可；
  不影响 `ansible-playbook --syntax-check` 与其它门禁。

### actionlint（GitHub Actions workflow lint）

CI 的 `quality` job 在 Ansible lint 之后执行
[actionlint](https://github.com/rhysd/actionlint)，对
`.github/workflows/*.yml` 做语义检查。`check-yaml` 只保证 YAML 语法正确，
发现不了表达式语法错误、runner label 拼写错误、action 输入/输出不匹配等；
actionlint 补上这一层。

- **扫描范围**：`.github/workflows/*.yml`（当前 3 个：`ci.yml`、
  `nacos-compat.yml`、`perf-scheduled.yml`），使用 actionlint 默认规则集，
  不做额外配置或规则豁免。actionlint 还会对每个 `run:` 内的 shell 脚本调用
  **shellcheck**，因此 workflow 中的内嵌脚本也在门禁范围内。
- **版本**：`actionlint-py==1.7.12.25` 与 `shellcheck-py==0.11.0.1` 均固定写在
  `requirements-dev.txt`（marker `python_version >= "3.12"`，只随 quality job
  安装）。前者内置 actionlint 1.7.12，后者提供 shellcheck 0.11.0（与
  `.pre-commit-config.yaml` 的 shellcheck hook `rev: v0.11.0.1` 一致）；不要
  改成 `latest`，规则集会随版本漂移。actionlint 在 PATH 上找不到 shellcheck
  时会**静默跳过**该集成，故 quality job 必须同时安装这两个包。
- **Python 标记原因**：该包在 PyPI 上声明 `Requires-Python >= 3.7`，并不
  要求 3.12；这里的 marker 是「只在 quality job 安装」的作用域标记。其
  sdist 使用 PEP 621 元数据，本地 `python3` 若为 3.9 且 pip 较旧（如 macOS
  自带的 pip 21.2.4），解析元数据会得到 UNKNOWN 包名并报
  `No matching distribution`；quality job 固定 Python 3.13.17 + 新版 pip，
  安装可靠。
- **`run:` 块脚本修复**：启用 shellcheck 集成后实测当前只有 2 条发现，均已按
  行为不变方式修复：
  - `ci.yml` 的 smoke 步骤 **SC2155**：`export X="$(id -un)"` 会让 `export`
    掩盖 `id` 的返回码；拆成 `XHM_SMOKE_SSH_USER="$(id -un)"` 与
    `export XHM_SMOKE_SSH_USER` 两行，行为完全一致；
  - `perf-scheduled.yml` 的 `Run performance benchmarks` **SC2129**：把连续的
    `echo ... >> "$GITHUB_STEP_SUMMARY"` 合并为
    `{ echo ...; echo ...; } >> "$GITHUB_STEP_SUMMARY"`，写入内容、顺序与
    空行逐字不变。
- **本地运行**（需先装 shellcheck；否则 actionlint 会跳过该集成，属预期）：

  ```bash
  pip install actionlint-py==1.7.12.25 shellcheck-py==0.11.0.1
  shellcheck --version && actionlint   # 在 git 仓库根执行，与 CI 完全一致
  ```

  必须在 git 仓库内运行（actionlint 通过 git 定位仓库）。第一行同时确认
  shellcheck 版本为 0.11.0（与 CI 固定的 `shellcheck-py==0.11.0.1` 对应），
  避免误用系统旧版（如 ubuntu-22.04 runner 自带的 0.8.0）。actionlint 规则集
  仍为默认，未做任何规则豁免。
- **为什么不加 pre-commit hook**：hook 的 `language: python` 环境取 PATH 上的
  `python3`（开发机可能是 3.9，且自带 pip 可能较旧），能否安装/解析该包
  取决于本机环境；quality job 已固定 3.13.17 环境并执行 actionlint，无需再引入
  hook。
- **回退方式**：删除 `.github/workflows/ci.yml` 中的 `Workflow lint` 步骤与
  `requirements-dev.txt` 的 `actionlint-py` 行即可，不影响其它门禁。

### zizmor（GitHub Actions workflow 安全审计）

CI 的 `quality` job 在 `Workflow lint` 之后、`Dependency vulnerability audit`
之前执行 [zizmor](https://github.com/woodruffw/zizmor)，从**供应链安全**角度
审计 `.github/workflows/`。actionlint 回答「workflow 写法对不对」，zizmor 回答
「引用的第三方代码是否可信」，两者互补。

- **门禁命令**：`zizmor --no-progress --persona auditor .github/workflows`。
  `auditor` 是 `regular` 的超集：除 regular 覆盖的 `unpinned-uses`、
  `artipacked`、`template-injection` 外，额外启用 `unpinned-images` 等规则，
  因此门禁从此也覆盖 service 容器镜像。有 finding 即非 0 退出（实测 clean
  exit 0、`unpinned-images` exit 14、`artipacked` exit 13）；当前 auditor
  实测 0 findings、exit 0。
- **在线审计（CI）**：`ci.yml` 在该步骤传入 `env: GH_TOKEN: ${{ github.token }}`，
  以启用需要访问 GitHub API 的在线审计——其中最重要的是 `impostor-commit`：
  校验 `uses:` 里固定的 40 位 commit SHA 是否**真的属于该 action 指向的上游
  仓库**，防止伪造/不属于该仓库的 commit（离线模式完全不执行该规则）。
  作用域：`github.token` 由 GitHub 自动注入，配合 workflow 顶部
  `permissions: contents: read` 仅为只读，随 job 销毁、不落盘，无需新增 secret。
  不设置 token 的本地运行仍然可用，但 zizmor 默认离线并打印
  `running in offline mode by default` 警告，跳过上述在线审计。
- **版本**：`zizmor==1.33.1` 固定在 `requirements-dev.txt`（marker
  `python_version >= "3.12"`，只随 quality job 安装）。PyPI 提供
  manylinux_2_28_x86_64 wheel，ubuntu-22.04（glibc 2.35）可直接安装；
  该版本只在这一处固定，无其它文件需要同步。
- **已修复的 finding**（接入前实测：14 × `unpinned-uses`、6 × `artipacked`、
  2 × `template-injection`（informational），现为 0）：
  - **14 × `unpinned-uses`**：三个 workflow 的 `uses:` 原为 tag 引用
    （`actions/checkout@v7`、`actions/setup-python@v7`、
    `actions/upload-artifact@v7`）。tag 可被上游移动，故全部改为 40 位
    commit SHA，并在行尾保留 `# v7` 作为可读版本：
    `actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7`、
    `actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7`、
    `actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7`；
  - **6 × `artipacked`**：所有 `actions/checkout` 均显式
    `persist-credentials: false`。默认行为会把 `GITHUB_TOKEN` 写进
    `.git/config`，并可能随工作目录被打包进 artifact；本仓所有 job 都只读
    仓库、不需要推送，显式关闭零成本；
  - **2 × `template-injection`**（`nacos-compat.yml`，informational/low）：
    `docker logs "${{ job.services.nacos.id }}"` 直接在 `run:` 中展开表达式。
    容器 ID 虽由 GitHub 生成、并非用户可控，仍按推荐方式改为经 `env:
    NACOS_CONTAINER_ID` 传入、脚本内用 `$NACOS_CONTAINER_ID`，行为不变。
- **service 容器镜像固定（`unpinned-images`）**：auditor persona 会把 workflow
  中未按 digest 固定的 service 容器镜像报为 `unpinned-images`（high）。本仓共
  三处，均已改为「保留 tag + 追加 digest」的写法（tag 仅作可读版本，实际拉取
  内容由 digest 固定）：

  | 位置 | 镜像 | digest | 平台 | 解析日期 |
  |---|---|---|---|---|
  | `ci.yml` smoke job | `mysql:8.0` | `sha256:7dcddc01f13bab2f15cde676d44d01f61fc9f99fe7785e86196dfc07d358ae2b` | linux/amd64、linux/arm64（OCI index） | 2026-12-12 |
  | `ci.yml` smoke job | `redis:7` | `sha256:6b645a37f49b0546582468706b32e71a8b7fbb5ba4583d0f9e27a8004716b738` | amd64 / arm64 / 386 / arm / ppc64le（OCI index） | 2026-12-12 |
  | `nacos-compat.yml` | `nacos/nacos-server:v2.3.2` | `sha256:d70b20546fe59aeb86add0754db1dbc3a3067363e18599329c5163d0d8cd9cd8` | linux/amd64（OCI index） | 2026-12-12 |

  - **为什么固定**：镜像 tag 可被上游移动（同一 tag 在不同时间可能指向不同
    内容），digest 不可变。这些容器只跑一次性 CI 测试，不接生产数据、不含
    真实凭据，固定后每次拉取的内容可复现，避免供应链侧静默换包。
  - **代价**：不再自动获得上游补丁。升级 tag 时要重新解析 digest；即使不升级
    tag，也至少每季度刷新一次 digest，并同步更新 workflow 中的注释日期。
    `.github/dependabot.yml` 只覆盖 `github-actions` 生态，不管理 workflow 的
    service 镜像，因此这是手工流程。
  - **刷新命令**（可直接复制运行；把 `repo` / `tag` 换成目标镜像即可）：

    ```bash
    repo=library/mysql tag=8.0
    token=$(curl -s "https://auth.docker.io/token?service=registry.docker.io&scope=repository:${repo}:pull" \
      | python3 -c 'import json,sys;print(json.load(sys.stdin)["token"])')
    curl -sS -D - -o /dev/null \
      -H "Authorization: Bearer $token" \
      -H 'Accept: application/vnd.oci.image.index.v1+json' \
      -H 'Accept: application/vnd.docker.distribution.manifest.list.v2+json' \
      "https://registry-1.docker.io/v2/${repo}/manifests/${tag}" \
      | grep -i '^docker-content-digest:'
    ```

    返回的是 manifest list / OCI index 的 `Docker-Content-Digest`（Docker
    拉取时会按平台解析，故一个 digest 覆盖表中所列各架构）。`redis` 用
    `repo=library/redis tag=7`；`nacos/nacos-server` 同理，`repo=nacos/nacos-server`、
    `tag=v2.3.2`。
- **本地运行**：

  ```bash
  pip install zizmor==1.33.1
  zizmor .github/workflows    # 在 git 仓库根执行；0 findings 时静默且 exit 0
  # 需要复现在线审计（如 impostor-commit）时带上 token：
  GH_TOKEN=$(gh auth token) zizmor --persona auditor --no-progress .github/workflows
  # 不带 token 时可用 --offline 显式声明离线（也避免依赖本机环境变量）
  zizmor --offline .github/workflows
  ```

  带 token 时离线警告消失、在线审计实际执行（实测 master 上 0 findings、
  exit 0，连跑 2 次）；不带 token 时 exit 0 但会打印
  `running in offline mode by default` 警告。在线审计依赖 GitHub API，token
  权限不足、限流或网络失败会直接让步骤失败（fail-closed）；CI 中不要用
  `|| true` 之类的手段掩盖，应排查 token 权限或 API 状态。

  负向验证可临时把任一 `uses:` 改回 `@v7`（应报 `unpinned-uses`、exit 14），
  或删掉某处 `persist-credentials: false`（应报 `artipacked`），或去掉任一
  `image:` 的 `@sha256:…`（auditor 必须报 `unpinned-images`、exit 14），
  改完记得还原。要验证在线审计，可把任一 `uses:` 的 40 位 SHA 改成
  不存在/不属于该仓库的值（如全 `1`）：带 token 时 `impostor-commit` 实际
  执行并报 `commit with no history in referenced repository`（high），步骤
  失败（实测 exit 14；若 GitHub API 对不存在的 SHA 返回 422，也可能表现为
  exit 1、`no audit was performed`）——两种表现都会阻断；**同一改动在离线
  模式下不会报出该问题**，会静默通过（exit 0），这正是 CI 必须传 token 的
  原因。改完记得还原并确认 `git status` 干净。
- **依赖更新**：SHA 固定后不再自动跟随上游，`.github/dependabot.yml` 只对
  `github-actions` 生态做每周分组更新（一个 PR 覆盖所有 action，上限 5 个
  open PR）。注意该配置**需要先在仓库 Settings → Code security and analysis →
  Dependabot version updates 启用**才会真正开 PR，未启用时配置不产生行为。
  pip 依赖仍按 `requirements-dev.txt` 手工同步：`tests/test_tooling_sync.py`
  强制它与 `.pre-commit-config.yaml`、`.secrets.baseline` 的版本一致，若让
  Dependabot 单独改 requirements 会直接让该测试与 hook 红灯，故不纳入。
- **为什么不加 pre-commit hook**：与 actionlint 同理，hook 的 `language: python`
  环境取 PATH 上的 `python3`（可能是 3.9，而 zizmor 要求 3.12+）；quality job
  已固定 3.13.17 环境并执行，无需再引入 hook。
- **回退方式**：只需在线审计回退时，删除 `Workflow security audit (zizmor)`
  步骤的 `env` 两行即可回到离线模式，命令与其余门禁不变；整体移除则删除
  `ci.yml` 的该步骤与 `requirements-dev.txt` 的 `zizmor` 行、
  `.github/dependabot.yml` 即可；
  去掉 `--persona auditor` 即回到 regular，SHA 固定、`persist-credentials:
  false` 与 digest 固定均可保留（本身是有效加固）。

### pip-audit（依赖漏洞审计）

CI 的 `quality` job 在 `Dependency vulnerability audit` 步骤执行三道审计，
顺序固定为运行时 lock → dev 直接清单 → 已安装环境，三者独立执行、不合并：

```bash
pip-audit -r requirements.lock     # 运行时依赖（锁定 + hash 校验安装）
pip-audit -r requirements-dev.txt  # dev 工具直接清单
pip-audit                         # 已安装环境（含传递依赖）
```

- **为什么加第三道（环境审计）**：前两条 `-r` 只解析各自清单里列出的顶层
  pin，**看不到传递依赖**。quality job 实际安装的环境里还有 ansible-core 带入
  的 `cryptography`/`jinja2`/`resolvelib`、mypy 带入的
  `typing_extensions`/`ast-serialize`、pre-commit 带入的
  `virtualenv`/`platformdirs` 等（实测共 77 个包）。无参数的 `pip-audit`
  审计的就是这套已安装环境，正好补上这块盲区；它与两条清单审计**互补**，
  不替代它们。
- **实测 clean**：在 quality 口径的 3.12.16 venv（`--require-hashes -r
  requirements.lock` + `-r requirements-dev.txt`）上运行无参数 `pip-audit`，
  输出 `No known vulnerabilities found`、exit 0；两条 `-r` 同为 clean。故并入
  门禁不会产生新的红灯。负向对照：另建临时 venv 安装 `PyYAML==5.3.1`，无参数
  `pip-audit` 报 `PYSEC-2021-142`（fix version 5.4）、exit 1，证明环境模式确实
  能发现已安装包的漏洞。
- **本地项目不参与**：环境模式会跳过未作为发行包安装的项目；本仓未以包形式
  `pip install`，无需 `--skip-editable` 或额外排除参数。
- **失败处理（fail-closed）**：任一道发现漏洞即非 0 退出、job 阻断，不加
  `|| true`。若漏洞出在传递依赖且没有可直接修改的 pin，按报错给出的
  advisory/fix version 升级上游 pin，或在 requirements 中显式加带注释的约束，
  再合入；不要用忽略/跳过掩盖。这是预期行为——宁可阻断，也不让已知漏洞随
  传递依赖进入 CI。
- **回退方式**：删除 `ci.yml` 该步骤最后一行 `pip-audit` 即回到「两条清单
  审计」，其余不变；三道都不需要时再删除整个步骤与 `requirements-dev.txt`
  的 `pip-audit` 行。

## 5. 尚未完成的迁移（已登记，非「已达标」）

| 项 | 现状 | 计划 |
|---|---|---|
| PEP 585/604 类型注解（`Dict` → `dict`、`Optional[X]` → `X \| None`） | **已完成**：`common/menus/modules/xhm` 共 77 个文件、1722 处注解（含 #9 重构新增注解）；`archive/` 与运行时求值位置（`typing.cast` 第一参、`Callable` 类型别名）保留旧写法 | 迁移模块统一加 `from __future__ import annotations`——当时为保持 3.8 兼容；最低版本已上调到 3.13.17，后续可评估移除 `from __future__ import annotations`（不在本 PR）；新增代码沿用此约定，运行时求值位置不得改用内置泛型/`\|` |
| `ruff format` 全量格式化 | **已完成**（提交 `7908d80`，纯格式化、无逻辑改动） | 后续由 pre-commit 的 `ruff-format` hook 与 `ruff format --check .` 门禁保持 |
| `E501` 存量 12 行 | 已忽略 | 全量格式化无法消除（不可拆分的中文字符串/注释），继续保留在 `ignore`，不逐行加 `noqa` |
| 全仓 mypy `--strict` | **已完成（2026-12 收官，2026-12-12 切换为 CI 门禁）**：`6259ee0` 实测 344 个既有错误 / 50 个文件；第二批后 223 / 32；第三批后 169 / 10；第四批后 117 / 6；第五批后 91 / 4；第六批后 0 / 0；`ansible/inventory` 两脚本纳入后仍 0 / 132 个文件 | `pyproject.toml` 的 override 已改为五个包的通配 pattern + `ansible/inventory` 两个裸模块，覆盖全部 132 个源文件、无排除文件；CLI `--strict` 为门禁，本地裸跑 mypy 也按 strict 检查（详见第 4 节） |

## 6. 与既有评审结论的关系

本仓已通过多轮代码评审（安全、退出码、fail-closed 等），相关约束散落在代码
注释的「评审 P1-x / P2-x」标记中。**风格问题按本文件处理，行为约束按那些
注释与 `tests/` 里的回归用例处理**，两者不互相替代。

## 7. 新增「一类」东西时：先登记，别加分支

加一种任务类型、报表模式、告警文件格式、远程操作、监控策略、菜单执行方式……
不要在下层写 `if kind == "xxx"` / `elif`。仓库里已有一整套「注册 + 按名分发」的
扩展点，改一个名字只需在对应登记表加一行：

- 清单见 [`docs/EXTENSION_POINTS.md`](EXTENSION_POINTS.md)（20 个扩展点，
  每条都写了登记代码、契约签名、未知名字的降级行为）。
- 统一约定：`register_xxx(name, ...)` 导入期校验（重名默认报错）、
  `available_xxx()` 供报错信息列出可选值、未知名字**要么抛错要么告警回退**，
  不允许静默当没发生。
- 兜底原则：新增扩展点时**不要修改调用方**（`execute_sql`、`menu_tools`、
  `remote_cmd`、`dpzs`、`alert` 等都只查表）。改完跑
  `python -m ruff check .` + 全量单元测试（`python -m unittest discover -s tests`），
  并给新登记表补一条 `tests/test_command_catalog.py` 用例。

## 8. 改底层函数时的四步动作

1. `python -m xhm impact <符号>` 拿到全部调用点（定义 / 导入 / 调用三类）。
2. 只**在末尾加关键字参数**、给默认值，默认值等于旧行为（细则见
   [`docs/EXTENSION_POINTS.md`](EXTENSION_POINTS.md) 第 21 节）。这样清单里
   绝大多数调用点**一行都不用改**。
3. 只改「汇合点」——把参数打包后二次下发的包装函数（例如
   `common/inventory_monitoring.py` 的 `batch_probe_host`）；门面再导出
   （`common/utils.py`）不消耗成本。
4. 跑 `python -m ruff check .` + 全量单元测试
   （`python -m unittest discover -s tests`），并保留一条**不传新参数**的
   回归用例，证明老写法仍然可用。

## 9. 包结构与模块命名

两种运行方式都必须保持可用：

- 脚本模式（crontab）：`PYTHONPATH=<repo_root> python3 modules/.../x.py`；
- 包模式：`python -m xhm <command>`。

因此：

- `common/`、`modules/`、`menus/`、`xhm/` 下的**每个含 `.py` 的目录都有
  `__init__.py`**（纯标记即可，勿在包初始化时做重逻辑）。缺少包标记时，
  mypy 会把不同目录下的 `config.py` 当成同一个顶层模块，报
  `Duplicate module named "config"`。
- 业务代码统一用顶层绝对导入（`from modules.X.config import ...`），不要用
  相对导入——脚本模式下 `__package__` 为空，相对导入会失败。
- 各业务目录的 `config.py` 保持同名但靠包路径区分（`modules.sql.config` /
  `modules.tools.config` …）。新增同名文件时先确认所在目录已有 `__init__.py`。
- 静态检查基线命令：`python3 -m mypy --strict common modules menus xhm
  benchmarks ansible --ignore-missing-imports`；这是 CI 门禁命令，任何真实类型错误
  都会阻断，且不得再出现 duplicate module。
- `--strict` 是门禁的一部分：未注解的函数体、隐式 Any 等都会被检查，避免类型
  盲区。补注解时优先写参数与返回值类型，确实无法表达时才用 `cast`
  或带错误码的 `# type: ignore[...]`。

## 10. SSH/SCP 目标参数校验（防配置错误）

`common/ssh_utils.py` 在拼 argv 前统一调用 `validate_ssh_target(host, user)`。
原因：`ssh`/`scp` 会把 argv 里**以 `-` 开头的元素**当成命令行选项解析。当
user 解析为空串时 host 会单独成为一个 argv 元素，或 user 本身以 `-` 开头时拼出
的 `<user>@<host>` 也以 `-` 开头，都可能把 inventory（host）或
`framework.yaml`（user）里的配置值变成 `-oProxyCommand=...` 这类选项。
rsync 远端目标走同一套规则：`common/parallel_utils.py` 的
`_validate_rsync_remote_target` 先拆出 `[user@]host` 再调用
`validate_ssh_target`，因此 rsync 远端目标也受同样的选项注入防护。

校验只拒绝**确定非法**的值（空、以 `-` 开头、含 `@`、含空白/控制字符；user 另
拒绝 `:` 与 `/`），刻意不收紧主机名字符集，避免打断现网的 IP、IPv6、
`[IPv6]`、中文/下划线别名。拒绝时抛 `SSHConnectionError`；`run_remote_command` /
`run_scp_command` 捕获后按既有元组契约返回失败，不启动子进程。host/user/远端
目标为非 `str` 入参时同样抛 `SSHConnectionError`，不做静默 `str()` 强转，避免
非法配置被当成合法主机名接受。

这是**防御配置错误**的纵深加固，不是已确认的可远程利用漏洞：能改写
inventory/`framework.yaml` 的攻击者本就有更高权限，此处只是避免错误配置静默
变成 OpenSSH 选项。
