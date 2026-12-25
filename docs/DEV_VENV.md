# dev venv 重建与 benchmark 验证

本文是自包含的操作手册，覆盖两件事：

1. 用 `scripts/rebuild-dev-venv.sh` 按 `requirements-dev.txt` 的精确版本
   创建/重建本地开发 venv；
2. 本地运行 `benchmarks/`、读懂 min-of-two 与门禁公式，以及如何在 CI 下载
   `benchmark-results` artifact 对照 `benchmarks/baseline.json` 验证。

基准套件的完整设计、用例清单与基线刷新流程见 [`docs/BENCHMARKS.md`](BENCHMARKS.md)；
工具链版本同步约束见 [`docs/CODE_STYLE.md`](CODE_STYLE.md)。

## 1. 重建 dev venv

### 脚本与默认约定

| 项目 | 约定 |
|---|---|
| 脚本路径 | `scripts/rebuild-dev-venv.sh` |
| 解释器默认 | `python3.13`（在 `PATH` 上查找） |
| 解释器最低版本 | **Python 3.13.17**（与 `xhm/env_check.py`、`pyproject.toml` 的 `target-version = "py313"` 一致） |
| 解释器覆盖 | 环境变量 `XHM_DEV_PYTHON` 或参数 `--python PATH` |
| venv 默认路径 | `${XHM_DEV_VENV:-$HOME/.venvs/xhm-dev}`（**持久目录**，不在 `/tmp`） |
| venv 路径覆盖 | 环境变量 `XHM_DEV_VENV` 或参数 `--venv DIR` |
| 安装来源 | 先 `pip install --require-hashes -r requirements.lock`，再 `pip install -r requirements-dev.txt` |
| 失败语义 | `set -euo pipefail`，任一步骤失败即非零退出；结束时打印关键版本便于核对 |

默认路径 `~/.venvs/xhm-dev` 位于用户主目录，不会像 `/tmp` 一样被系统清理，
可反复使用；需要临时验证时可把 `--venv` / `XHM_DEV_VENV` 指到 `/tmp/...`，
验证完删除即可。

### 用法

在仓库任意目录执行（脚本会从自身位置解析仓库根）：

```bash
# 默认：PATH 上的 python3.13 + $HOME/.venvs/xhm-dev
scripts/rebuild-dev-venv.sh

# 指定解释器与持久目录（例如解释器不在 PATH 上）
XHM_DEV_PYTHON=/opt/python3.13.17/bin/python3.13 scripts/rebuild-dev-venv.sh
XHM_DEV_VENV="$HOME/.venvs/xhm-dev" scripts/rebuild-dev-venv.sh

# 等价命令行参数
scripts/rebuild-dev-venv.sh --python /path/to/python3.13 --venv /path/to/venv

# 查看帮助
scripts/rebuild-dev-venv.sh --help

# 创建后直接使用
~/.venvs/xhm-dev/bin/python --version
~/.venvs/xhm-dev/bin/python -m ruff check .
~/.venvs/xhm-dev/bin/python -m mypy --strict common modules menus xhm benchmarks ansible --ignore-missing-imports
~/.venvs/xhm-dev/bin/python -m unittest discover -s tests
```

脚本行为：

1. 校验解释器可执行且版本 **>= 3.13.17**；不满足时打印实际版本与最低要求并退出
   非零（与 `xhm env` 的 `_check_python` 判定一致）；
2. 目标目录若已是 venv（含 `pyvenv.cfg`）→ 删除后重建（**幂等**，重复运行
   得到与 `requirements-dev.txt` 一致的全新环境）；空目录可直接复用；已存在的
   非 venv 非空目录或符号链接 → **拒绝删除**并报错退出，避免误删；
3. `python -m venv <venv>` 创建；
4. 升级 venv 内 `pip`（与 `ci.yml` 的 `python -m pip install --upgrade pip` 一致）；
5. 安装运行时依赖 `requirements.lock`（`--require-hashes` 固定 PyYAML 等与 CI 一致），
   再按 `requirements-dev.txt` 的 `==` 精确 pin 安装 dev 工具；解释器已满足
   3.13.17+，因此文件中 `python_version >= "3.11"/"3.12"` 的 marker 全部生效安装；
6. `pip check` 校验已安装依赖一致性；
7. 打印关键版本：python、pip、ansible-core、ansible-lint、ruff、mypy、coverage、
   pre-commit、bandit、httpx、PyYAML、types-PyYAML、pip-audit、actionlint-py、
   shellcheck-py、zizmor、radon。`radon` 当前**不在** `requirements-dev.txt` 中，
   会显示「未安装（requirements-dev.txt 未包含）」，属预期，不要为此改动
   `requirements-dev.txt`。

### 常见失败

| 现象 | 原因与处理 |
|---|---|
| `错误：找不到 Python 解释器：python3.13` | 默认 `python3.13` 不在 `PATH`。确认已安装 Python 3.13.17+，用 `XHM_DEV_PYTHON` 或 `--python` 指定实际可执行路径（如 `~/.local/bin/python3.13` 或 `/opt/python3.13.17/bin/python3.13`）。macOS 自带 `/usr/bin/python3` 通常是 3.9，不满足最低版本。 |
| `错误：Python 3.9.6 不满足最低要求 3.13.17` | 脚本在前面就拒绝低版本解释器；换用 3.13.17+ 后重跑。CI 使用 `ubuntu-22.04` + Python 3.13.17（`lint-and-test` 矩阵另含 3.14）。 |
| `No module named venv` / `ensurepip is not available` | 解释器精简安装缺 `venv`/`ensurepip`（如 Debian/Ubuntu 需装对应 `python3.13-venv` 包，或换用带标准库的 3.13.17 构建）。 |
| `pip install` 网络错误、TLS/代理失败、`Could not find a version` | 无法访问 PyPI 或索引配置不对。检查代理/网络，必要时设置 `PIP_INDEX_URL`、`PIP_TRUSTED_HOST` 或 `HTTPS_PROXY` 后重试；本仓没有额外的 `-c` 约束或私有索引配置文件。 |
| `RuntimeError: download failed for https://github.com/rhysd/actionlint/releases/...` | `actionlint-py` 的 sdist 在构建时要额外从 GitHub Releases 下载 actionlint 二进制；GitHub 不可达、下载被截断或限流时会失败。检查代理/网络后重试，或改用可达的镜像/本地 wheel 安装同一 `actionlint-py==1.7.12.25`（不要改 `requirements-dev.txt` 的 pin）。 |
| `THESE PACKAGES DO NOT MATCH THE HASHES` / hash 校验失败 | `requirements.lock` 固定了全部发行包 sha256；下载内容与记录不符通常是镜像/代理篡改、缓存损坏或版本被改动。核对索引与缓存，**不要**删掉 `--require-hashes` 绕过；确认是上游升级时按 `requirements.lock` 头部流程重生成（并同步 `tests/test_tooling_sync.py` 相关版本约束）。 |
| `错误：... 已存在且不是 venv（缺少 pyvenv.cfg），拒绝自动删除` / `是符号链接` | 目标路径被其它内容占用。换一个 `--venv` / `XHM_DEV_VENV` 路径，或确认内容后手工清理再重跑。 |
| `pip check` 报告依赖不兼容 | 按输出修正环境后重跑脚本重建；不要通过删改 `requirements-dev.txt` 的精确 pin 来掩盖。 |
| 权限错误 | 默认目录在 `$HOME/.venvs/xhm-dev`，应保证当前用户可写；不要用 `sudo` 运行脚本（会把 venv 属主变成 root）。 |

## 2. benchmark 验证步骤

### 本地运行

基准入口是 `benchmarks.run`（没有单独的 `benchmarks/__main__.py`），必须在
仓库根目录执行；用刚重建的 dev venv 即可：

```bash
cd <仓库根目录>

# 列出全部用例（不执行）
~/.venvs/xhm-dev/bin/python -m benchmarks.run --list

# 仅报告，不与基线比对（退出码 0）
~/.venvs/xhm-dev/bin/python -m benchmarks.run

# 与仓库基线比对（任一项超阈值或算法性断言失败则退出码 1）
~/.venvs/xhm-dev/bin/python -m benchmarks.run --baseline benchmarks/baseline.json

# 同时写出 JSON 与 Markdown 报告（产物路径可自定义）
~/.venvs/xhm-dev/bin/python -m benchmarks.run \
  --baseline benchmarks/baseline.json \
  --json /tmp/xhm-bench-results.json \
  --summary /tmp/xhm-bench-summary.md

# 代表性用例的 cProfile 剖析（产物默认在 benchmarks/profiles/，已 gitignore）
~/.venvs/xhm-dev/bin/python -m benchmarks.profile --output-dir benchmarks/profiles --top 20
```

`benchmarks.run` 的 CLI 参数以 `--help` 为准：

| 参数 | 默认 | 作用 |
|---|---|---|
| `--baseline PATH` | 空（report-only） | 指定基线 JSON；提供后启用阈值门禁 |
| `--json PATH` | 空 | 写出完整结果 JSON（`metadata`/`checks`/`cases`/`comparison`） |
| `--summary PATH` | 空 | 追加 Markdown 报告（CI 传 `$GITHUB_STEP_SUMMARY`） |
| `--write-baseline PATH` | 空 | 把当前结果写成基线；**只允许在目标 CI runner 上执行** |
| `--factor FLOAT` | `3.0` | 默认倍数阈值 |
| `--min-delta-ms FLOAT` | `1.0` | 绝对增量门槛（毫秒） |
| `--list` | — | 只列出用例名与说明，不执行基准 |

说明：

- CLI **没有**单用例过滤参数；全量 13 条用例 + 12 条算法性断言本地通常只需
  数秒到十余秒。只想验证 venv 可用时跑 `--list` 或 `-m benchmarks.run`
  （report-only）即可。
- `benchmarks/baseline.json` 来自 **GitHub Actions `ubuntu-22.04` + Python 3.13.17**
  的实测值。开发机（macOS / 不同 CPU）的绝对耗时与基线环境不同，本地
  `--baseline` 比对只用于冒烟与观察趋势，**不能**据此更新基线或判定 CI 回归；
  CI 门禁以 `ci.yml` 的 `performance benchmark (Python 3.13.17)` job 为准。

### 口径：min-of-two 与门禁公式

- 每条用例做**两次独立 pass**（`runs = 2`）：每次 pass 各自 warmup 后重复
  `repeats` 轮计时，各取一个中位数，记为 `pass_medians[0]`、`pass_medians[1]`；
- 报告与门禁使用的 `median_ms` 取两次 pass 中位数中的**较小者**（min-of-two），
  `selected_pass` 记录被选中的 pass 下标（0 或 1），`min_ms`/`max_ms`/`stdev_ms`
  等其它统计量来自被选中的那个 pass；
- 门禁判定（`benchmarks/run.py` 的 `_compare`）：

  ```text
  REGRESSED  ⇔  median_ms > baseline_ms × factor
                 且 median_ms - baseline_ms > min_delta_ms
  ```

  两个比较都是**严格大于**；`min_delta_ms` 默认 `1.0`ms，`factor` 默认 `3.0`，
  基线条目可用 `factor` 单独覆盖（当前非默认值：`task_scheduler.append`
  （fsync 追加）、`task_scheduler.should_run_task x3`（<1ms 微基准离散）、
  `cli.startup.version`、`cli.startup.help`（子进程启动）为 `4.0`，其余为 `3.0`）；
- 微基准中位数远小于 1ms 时，倍数条件即使满足也会被「增量 > 1ms」挡下，
  这类用例由机器无关的算法性断言（缓存命中、追加式写入、并行加速比等）守住；
  算法性断言**始终参与判定**，不受时间和阈值影响；
- `peak_kib`（`tracemalloc` 峰值）**仅报告，不参与门禁**。

### 判抖动看 `pass_medians`

`results.json` 的每条 `cases[]` 含 `median_ms`、`pass_medians`、`selected_pass`、
`runs`。判断一次失败是真实回归还是 runner 抖动时：

- 若一次 pass 的中位数正常、另一次被整体抬高 → min-of-two 已选中较小者，
  通常仍为 `ok`；说明该次是被调度/IO/页缓存抖动整段抬高，不必放大阈值；
- 若**两次 pass 的中位数都高**（`pass_medians` 两条都超阈值）→ 更可能是真实
  回归，应查代码/性能变化，而不是当作抖动；
- 不要用两次 pass 的平均值或较大值替代 min-of-two 口径，也不要只看首次 pass；
- 同一个 case 连续多次 run 都在阈值边缘抖动时，按 `docs/BENCHMARKS.md` 的
  「已知限制」处理（固定 runner 或经评审单独调整该项 `factor`），不要用修改
  `median_ms` 的方式掩盖。

### 在 CI 验证并下载 `benchmark-results` artifact

PR 的 CI（`.github/workflows/ci.yml`）共 5 个检查项：`ruff + unittest (Python
3.13.17)`、`ruff + unittest (Python 3.14)`、`quality gates (...)`、
`performance benchmark (Python 3.13.17)`、`integration smoke (...)`。

在仓库根目录（`gh` 已登录）：

```bash
# 1) 查看当前分支/PR 的检查与 CI run
gh pr checks <pr-number>
gh run list --workflow=ci.yml --branch <branch> --limit 10

# 2) 看 run 内每个 job 的结论（benchmark job 应为 performance benchmark (Python 3.13.17)）
gh run view <run-id> --json jobs --jq '.jobs[] | [.name, .conclusion] | @tsv'

# 3) 下载 benchmark-results artifact（上传的是 benchmarks/results.json，
#    解压后的文件位于 <dir>/results.json）
gh run download <run-id> --name benchmark-results -D /tmp/xhm-bench-artifact
ls -l /tmp/xhm-bench-artifact/results.json
```

`benchmark` job 无论成功失败都会上传该 artifact（步骤 `if: always()`），失败时
也可保留现场用于排查。下载后对照 `benchmarks/baseline.json` 与门禁结果：

```bash
# 元数据（python 应为 3.13.17，platform 应为 ubuntu-22.04 runner 的 Linux）
jq '.metadata' /tmp/xhm-bench-artifact/results.json

# 逐项门禁状态：全部 ok / new，不应出现 REGRESSED
jq -r '.comparison[] | [.name, .status, .baseline_ms, .factor, .delta_ms, (.ratio // 0)] | @tsv' \
  /tmp/xhm-bench-artifact/results.json

# 判抖动：两条 pass 中位数与被选中的 pass
jq -r '.cases[] | [.name, .median_ms, .selected_pass, (.pass_medians | @json)] | @tsv' \
  /tmp/xhm-bench-artifact/results.json

# 仓库基线对照（每条 median_ms 与 factor）
jq -r '.cases | to_entries[] | [.key, .value.median_ms, .value.factor] | @tsv' \
  benchmarks/baseline.json
```

（没有 `jq` 时可用编辑器或 `python3 -m json.tool` 查看同一 JSON；`status` 为
`new` 表示该用例不在基线中、不参与失败判定；`comparison[].delta_ms` 为
`median_ms - baseline_ms`，`ratio` 为 `median_ms / baseline_ms`。）

### 红线（不得触碰）

- **不得修改 `benchmarks/baseline.json` 的 `median_ms` 或 `factor` 来让红色
  job 变绿**；也不得通过 `--factor` / `--min-delta-ms` 或改 `_compare` 公式放宽门禁。
  基线更新必须走 `docs/BENCHMARKS.md` 的「两阶段」流程：基线值只能来自
  `ubuntu-22.04` + Python 3.13.17 的 benchmark job 实测，并在 PR 描述写明来源
  run 链接与生成时间；
- **判抖动看 `pass_medians`**（以及 `selected_pass`）：两次 pass 都慢才是真实
  回归，不能只挑较好/较差的单次 pass，也不能用平均值替换 min-of-two；
- 不要在开发机（macOS/不同 CPU）上运行 `--write-baseline` 生成或改写基线；
- `peak_kib` 仅报告，不参与门禁，不要把它当作放行或阻断依据；
- 重建 dev venv 时只按 `requirements-dev.txt` / `requirements.lock` 安装，不手改
  `requirements-dev.txt` 的精确 pin、`.secrets.baseline` 或 CI 配置来适配本地环境。
