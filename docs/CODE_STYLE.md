# Python 代码规范（xhm 框架）

本文件是本仓 Python 代码风格的**唯一约定来源**。工具配置在
[`pyproject.toml`](../pyproject.toml)，编辑器行为在 [`.editorconfig`](../.editorconfig)，
提交钩子在 [`.pre-commit-config.yaml`](../.pre-commit-config.yaml)。

## 1. 依据与工具

| 项目 | 取值 |
|---|---|
| 规范依据 | PEP 8（风格）、PEP 257（文档字符串）、PEP 585/604（类型注解，已迁移，见第 5 节） |
| 检查/格式化工具 | **ruff**（Lint + Format 一体，当前 Python 生态事实标准） |
| 类型检查工具 | **mypy**（固定 1.19.1，命令行全局 `--strict --ignore-missing-imports` 是门禁，另在 `pyproject.toml` 记录 per-module strict 清单，见第 4 节；需 Python ≥ 3.9） |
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

## 4. 提交前门禁

```bash
pip install pre-commit
pre-commit install          # 之后每次 git commit 自动检查
pre-commit run --all-files  # 手动跑全仓
```

CI 里等价于一条命令：`python -m ruff check .`（返回非 0 即阻断合并）。

### mypy hook

pre-commit 现已包含 mypy（在 ruff 之后执行），检查范围与 CI 的
`Mypy type check` 步骤逐字对齐：

```bash
python3 -m mypy --strict --ignore-missing-imports common modules menus xhm benchmarks
```

- **版本同步**：`.pre-commit-config.yaml` 的 mirrors-mypy `rev` 必须与
  `requirements-dev.txt` 的 `mypy==1.19.1` 一致（`additional_dependencies`
  里的 `types-PyYAML==6.0.12.20250915` 同样如此），升级时三处一起改。
- **Python 版本要求**：mypy 1.19.1 要求 **Python ≥ 3.9**。本机与 CI 的
  quality job（3.12）满足；CI 矩阵中 Python 3.8 的 lint job 不跑 pre-commit，
  不受影响。
- hook 使用 `pass_filenames: false` 全量检查五个目录，避免只看改动文件而漏掉
  跨模块错误；hook 环境首次运行会下载 mirrors-mypy 镜像并安装类型 stub，需要网络。
- CI 仍保留独立的 `Mypy type check` 步骤作为兜底：pre-commit 与其重复执行
  是可接受的，任一失败都会阻断合并。

### mypy 严格化范围（per-module strict）

CI 与 pre-commit 自 2026-12-12 起在命令行直接加 `--strict`，作为全局门禁
（未注解的函数体、隐式 Any 等都会报错，不再依赖 override 兜底）。
`pyproject.toml` 的 `[tool.mypy]` / `[[tool.mypy.overrides]]` 段保留，主要用于
两件事：本地裸跑 `mypy`（不带参数）时沿用同一套严格开关，以及作为 strict
覆盖清单与六批严格化历史的记录。当前纳入清单的模块（均已实测 0 错误）：

| 模块 pattern | 说明 |
|---|---|
| `benchmarks.*` | 性能基准套件（`benchmarks/`） |
| `xhm.*` | CLI 入口与内置命令（`xhm/`） |
| `menus.ch_query.*` | ClickHouse 查询菜单（`menus/ch_query/`） |
| `modules.monitor.file_check_monitor.*` | 文件存在性监控（`modules/monitor/file_check_monitor/`） |
| `common.cli` | 命令注册与路由（`common/cli.py`） |
| `common.entrypoint` | 业务模块入口自注册（`common/entrypoint.py`） |
| `common.inventory_utils` | Ansible 清单解析工具（`common/inventory_utils.py`） |
| `common.inventory_monitoring` | 分层监控配置与探测（`common/inventory_monitoring.py`） |
| `modules.alert.sendsms.*` | 短信告警编排/发送/配置（`modules/alert/sendsms/`） |
| `modules.deploy.deploy_sync.*` | 多主机并行文件同步（`modules/deploy/deploy_sync/`） |
| `modules.monitor.check_nginx.*` | Nginx 运行状态巡检（`modules/monitor/check_nginx/`） |
| `modules.monitor.dispatch_monitor.*` | 并发监控调度（`modules/monitor/dispatch_monitor/`） |
| `modules.monitor.check_nacos.*` | Nacos 实例/配置一致性巡检（`modules/monitor/check_nacos/`） |
| `modules.report.dpzs_data.dpzs_common` | dpzs 报表共享基础层（`modules/report/dpzs_data/dpzs_common.py`） |
| `common.utils` | 核心工具函数库（`common/utils.py`） |
| `common.paths` | 统一路径解析（`common/paths.py`） |
| `common.config` | 框架级配置常量惰性读取（`common/config.py`） |
| `common.audit` | 统一操作审计（`common/audit.py`） |
| `common.file_lock` | 跨进程锁文件（`common/file_lock.py`） |
| `common.push` | 推送渠道管理（`common/push.py`） |
| `common.text` | 文本编码/读取工具（`common/text.py`） |
| `common.ssh_utils` | SSH/SCP 命令构造（`common/ssh_utils.py`） |
| `common.parallel_utils` | 并行执行与分发（`common/parallel_utils.py`） |
| `common.mysql_charset` | MySQL 字符集探测（`common/mysql_charset.py`） |
| `common.inventory_parser` | 清单格式解析注册表（`common/inventory_parser.py`） |
| `common.framework_config` | framework.yaml 加载器（`common/framework_config.py`） |
| `modules.tools.manage_service` | 统一服务管理工具（`modules/tools/manage_service.py`） |
| `modules.report.dpzs_data.dpzs_collect` | dpzs 报表采集（`modules/report/dpzs_data/dpzs_collect.py`） |
| `modules.deploy.beifen.beifen_deploy` | JAR 备份部署（`modules/deploy/beifen/beifen_deploy.py`） |
| `modules.deploy.beifen.beifen_rollback` | JAR 回滚（`modules/deploy/beifen/beifen_rollback.py`） |
| `modules.sql.execute_sql.task_preparer` | SQL 任务准备（`modules/sql/execute_sql/task_preparer.py`） |
| `modules.sql.queryAndUpdate_sql` | 业务参数查询/修改（生产入口） |
| `modules.sql.yuan.queryAndUpdate_sql` | 业务参数查询/修改（演练副本） |
| `modules.sql.sql_dml.__main__` | SQL DML 批量执行入口 |
| `menus.hshsz.hshsz` | 应用上载菜单（`menus/hshsz/hshsz.py`） |
| `menus.hshyj.hshyj` | 和商汇应急菜单（`menus/hshyj/hshyj.py`） |
| `modules.sql.execute_sql.task_types` | SQL 任务类型注册表（`modules/sql/execute_sql/task_types.py`） |
| `menus.menu_registry` | 菜单引擎扩展点注册表（`menus/menu_registry.py`） |
| `common.terminal_ui` | 终端 UI 工具（`common/terminal_ui.py`） |
| `modules.sql.sql_dml.dml_runner` | SQL DML 执行器（`modules/sql/sql_dml/dml_runner.py`） |
| `common.mysql_client` | MySQL 流式执行（`common/mysql_client.py`） |
| `modules.sql.execute_sql.execute_sql` | SQL 批量执行入口（`modules/sql/execute_sql/execute_sql.py`） |
| `modules.monitor.process_monitor.monitor` | 按集群监控 JAR/Nginx/Redis/Nacos（`modules/monitor/process_monitor/monitor.py`） |
| `modules.deploy.run_ansible.run_ansible` | Ansible JAR 服务管理工具（`modules/deploy/run_ansible/run_ansible.py`） |
| `modules.monitor.gonghao.gonghao` | 日志监控与异常检测（`modules/monitor/gonghao/gonghao.py`） |
| `modules.report.dpzs_data.dpzs` | dpzs 报表生成与推送（`modules/report/dpzs_data/dpzs.py`） |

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
`python3 -m mypy --strict common modules menus xhm benchmarks --ignore-missing-imports`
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

**如何把新模块纳入**：

1. 先测量该模块自身的 strict 错误：
   `python3 -m mypy --strict --ignore-missing-imports <模块目录>`。
   注意 `--strict` 是命令行全局开关，也会检查被导入模块；只看目标模块的
   报错即可，别把依赖模块的历史错误算进来。
   若目标模块经 `common.utils` 门面导入其它模块的名字，`--strict` 会在目标
   文件里报 `attr-defined`（`no_implicit_reexport` 认为这些名字未再导出）。
   门面已在 `common/utils.py` 用 `__all__` 显式声明再导出名单；新增门面名字
   时把它加进该列表即可，不要用 `# type: ignore` 压掉。
2. 修到 0 错误（行为不变的注解/收窄优先，禁止用大范围 `# type: ignore`；
   个别必要处用窄错误码并写明原因）。
3. 把模块 pattern 加进 `pyproject.toml` 的 `[[tool.mypy.overrides]]` 的
   `module` 列表，再跑全仓基线命令确认仍为 0 errors。注意 CLI 现已全局
   `--strict`，新增文件即使没进 override 清单也会被门禁按 strict 检查；
   override 主要服务于本地裸跑 mypy 的同一套开关，并作为覆盖清单记录。
4. 负向对照：在该模块里临时写一个未注解的 `def`，确认全仓命令报
   `no-untyped-def` 且退出码非 0，然后还原。

**回退方式**：把 CI（`.github/workflows/ci.yml`）与 pre-commit
（`.pre-commit-config.yaml`）的命令改回 `--check-untyped-defs` 即可回退门禁。
`pyproject.toml` 的 per-module override 现在只影响本地裸跑 mypy（不带参数），
删除它不会撤销命令行的全局 `--strict`。

**配置写法注意**：mypy 1.19.1 会把 per-module override 里的 `strict = true`
当成全局开关（实测会给未列出的模块也套用 strict），因此配置里逐项展开
strict 的开关；`warn_redundant_casts` / `warn_unused_configs` 只支持全局
配置，无法放进 per-module 段，严格范围内这两项不生效。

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
    rev: 1.8.6
    hooks:
      - id: bandit
        args: [--recursive, --severity-level=medium, --confidence-level=medium, common, modules, menus, xhm, benchmarks]
        pass_filenames: false
        types: [python]
```

- **版本绑定**：hook `rev` 固定为 `1.8.6`，`requirements-dev.txt` 里的
  `bandit==1.8.6` 必须与之同步。bandit 1.9.x 起 `python_requires >= 3.10`，
  而 pre-commit hook 的 `language_version` 默认取 PATH 上的 `python3`
  （开发机可能是 3.9），故选择最后一个支持 Python 3.9 的稳定版 1.8.6。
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
  python3 -m pip install bandit==1.8.6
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
        files: '\.sh$'
```

- **扫描范围**：用 `files: '\.sh$'` 只扫 `.sh` 脚本，当前 5 个：
  `bin/ansible-global/install.sh`、`modules/sql/execute_sql/temp.sh`、
  `modules/monitor/nginx_max/nginx_max.sh`、
  `modules/monitor/gonghao/cpLog4week.sh`、`modules/monitor/gonghao/cpftp.sh`；
  `archive/` 下没有 `.sh`。`completions/xhm.bash` 是 bash 补全片段（非独立
  脚本），且带有既有的 SC2034/SC2207 告警，不在本门禁范围内，另行处理。
- **门禁级别**：`--severity=warning`，即 **warning + error 阻断，info/style
  不阻断**。加入门禁时 warning 级只有 1 条 SC2188（见下），修复后为 0。
- **忽略的 info（预期行为，不阻断，也不加 disable）**：
  - `nginx_max.sh:118` **SC2029**：`ssh ... "n=$(grep -c '${keyword}' ...)"`
    里的 `${keyword}`/`${LOG_PATH}` **有意在客户端展开**后再发到远端，属于
    脚本设计，不是漏转义；
  - `cpLog4week.sh:19` **SC1091**：`source ~/.bashrc` 是运行时可选行为，
    shellcheck 不跟随外部文件，属预期。
- **SC2188 修复**：`cpLog4week.sh` 原用裸 `> "${tmp_file}"` 截断临时文件，
  shellcheck 报「重定向没有命令」（语义正确但写法可疑）。改为
  `: > "${tmp_file}"`，`:` 是 no-op 命令，截断/创建行为完全一致。
- **版本绑定**：hook `rev` 固定为 `v0.11.0.1`（对应 shellcheck-py 0.11.0.1 /
  shellcheck 0.11.0），不要写 `latest`；shellcheck-py 自带 mac/Linux 二进制
  wheel，无需系统预装 shellcheck，首次运行会下载 hook 环境（需网络）。
- **本地运行**：

  ```bash
  # 只跑 shellcheck hook（全仓）
  pre-commit run shellcheck --all-files
  # 或直接对单个脚本扫描（需系统 shellcheck 0.11.0，或 pip 安装 shellcheck-py）
  shellcheck -S warning modules/monitor/gonghao/cpLog4week.sh
  # 查看默认级别（含 info），核对上面两条预期 info
  shellcheck modules/monitor/gonghao/cpLog4week.sh
  ```

- CI 的 `quality` job 已执行 `pre-commit run --all-files`，该 hook 自动生效，
  无需新增 CI job。**回退方式**：删除 `.pre-commit-config.yaml` 中的
  shellcheck 条目（或把 `args` 放宽到默认级别），不影响其他 hook 与 CI。

## 5. 尚未完成的迁移（已登记，非「已达标」）

| 项 | 现状 | 计划 |
|---|---|---|
| PEP 585/604 类型注解（`Dict` → `dict`、`Optional[X]` → `X \| None`） | **已完成**：`common/menus/modules/xhm` 共 77 个文件、1722 处注解（含 #9 重构新增注解）；`archive/` 与运行时求值位置（`typing.cast` 第一参、`Callable` 类型别名）保留旧写法 | 迁移模块统一加 `from __future__ import annotations` 保持 3.8 运行兼容；新增代码沿用此约定，运行时求值位置不得改用内置泛型/`\|` |
| `ruff format` 全量格式化 | **已完成**（提交 `7908d80`，纯格式化、无逻辑改动） | 后续由 pre-commit 的 `ruff-format` hook 与 `ruff format --check .` 门禁保持 |
| `E501` 存量 12 行 | 已忽略 | 全量格式化无法消除（不可拆分的中文字符串/注释），继续保留在 `ignore`，不逐行加 `noqa` |
| 全仓 mypy `--strict` | **已完成（2026-12 收官，2026-12-12 切换为 CI 门禁）**：`6259ee0` 实测 344 个既有错误 / 50 个文件；第二批后 223 / 32；第三批后 169 / 10；第四批后 117 / 6；第五批后 91 / 4；第六批后 0 / 0 | 六批 per-module strict 已覆盖全部源文件（详见第 4 节覆盖表），无排除文件；CI 与 pre-commit 已切换为全仓 `--strict` |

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
  `python -m ruff check .` + 全量 `pytest`，并给新登记表补一条
  `tests/test_command_catalog.py` 用例。

## 8. 改底层函数时的四步动作

1. `python -m xhm impact <符号>` 拿到全部调用点（定义 / 导入 / 调用三类）。
2. 只**在末尾加关键字参数**、给默认值，默认值等于旧行为（细则见
   [`docs/EXTENSION_POINTS.md`](EXTENSION_POINTS.md) 第 21 节）。这样清单里
   绝大多数调用点**一行都不用改**。
3. 只改「汇合点」——把参数打包后二次下发的包装函数（例如
   `common/inventory_monitoring.py` 的 `batch_probe_host`）；门面再导出
   （`common/utils.py`）不消耗成本。
4. 跑 `python -m ruff check .` + 全量 `pytest`，并保留一条**不传新参数**的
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
  benchmarks --ignore-missing-imports`；这是 CI 门禁命令，任何真实类型错误
  都会阻断，且不得再出现 duplicate module。
- `--strict` 是门禁的一部分：未注解的函数体、隐式 Any 等都会被检查，避免类型
  盲区。补注解时优先写参数与返回值类型，确实无法表达时才用 `cast`
  或带错误码的 `# type: ignore[...]`。
