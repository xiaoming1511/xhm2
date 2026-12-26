# 性能基准回归（benchmarks/）

本目录提供一组**确定性**的性能基准与机器无关的算法性断言，用来防止热路径
性能在后续改动中悄悄回退（例如 PR #35 的 `framework_config.get` 标量读取
1.73µs→0.29µs、PR #38 的 del_redis 并行化）。

基准不连网络、不连真实 MySQL/Redis/SSH：外部边界全部 mock，落盘只用临时
目录/临时文件，因此可以在任意 CI runner 上稳定运行。

## 与默认测试套件的关系

基准放在仓库顶层的 `benchmarks/` 包，而不是 `tests/` 下：

- `python3 -m unittest discover -s tests` **不会**收集 `benchmarks/`，默认
  套件的用例数量与耗时都不受影响；
- CI 由 `.github/workflows/ci.yml` 的独立 `benchmark` job 运行；
- `benchmarks/` 与 `common modules menus xhm` 一样纳入 mypy 检查范围
  （pre-commit hook 与 CI quality job 逐字一致），同时受 ruff / pre-commit 约束。

## 覆盖的用例

| 用例 | 热路径 / 来源 | 算法性断言 |
| --- | --- | --- |
| `framework_config.get.scalar x1000` | 配置缓存标量读取（PR #35） | 热缓存不重复读盘 |
| `framework_config.get.section x100` | 整节读取的独立副本 | 同上 |
| `task_scheduler.append` | 任务成功即追加 journal（PR #36） | 追加而非全量重写 |
| `mysql_stream.parse_20k_rows` | 大结果集流式解析 + 分块写文件 | 行数与分隔符替换正确 |
| `lazy_module.cached_attr x1000` | `common.importer.lazy_module` 缓存 | 二次加载命中缓存 |
| `command_catalog.lookup x1000` | 命令名/别名查找 | 别名解析到同一条登记项 |
| `del_redis.parallel_nodes` | 多节点并行删除（PR #38） | 并行加速比（serial→parallel） |
| `parallel_batch_execute.8x10ms` | `common.parallel_utils.parallel_batch_execute`：8 任务 / 每批 2 / 4 worker | 串行 vs 并行加速比 ≥ 2x，且批次数/结果内容正确 |
| `gonghao.analyze_realtime_20k` | gonghao 实时日志单次扫描（2 万行） | 计数与 `parse_and_count` 一致、明细偏移只留异常工号 |
| `report.dpzs_generate_5k` | 报表生成：解析 5000 行 + 格式一/二写出 | 输出内容逐字节正确（GBK/成功率/指标行） |
| `task_scheduler.should_run_task x3` | 任务选择/状态推进（200 任务稳态） | 近期跳过、未知/过期/未来时间戳执行、`cron=0` 执行 |
| `cli.startup.version` | `python -m xhm version` 端到端启动 | 退出码 0 且输出等于包版本 |
| `cli.startup.help` | `python -m xhm help` 端到端启动 | 退出码 0 且渲染出命令目录 |
| —（仅算法性断言） | `common` 包门面惰性再导出 | `import common.command_catalog` 不加载 `common.utils`/`yaml` |

> 说明：`task_scheduler.should_run_task x3` 的名称是 `baseline.json` 的固定键，
> 不能改名；其单次 work() 仅约 0.3ms，因此该用例把单 pass 采样轮数设为 201
> （默认 21），拉长采样窗口以降低 runner 短时抖动对中位数的影响。
>
> 同理，`lazy_module.cached_attr x1000` 也是 `baseline.json` 的固定键，单次
> work() 仅约 0.13ms（1000 次缓存属性访问），采样轮数同样设为 201（默认 21）；
> 单次 work() 的 1000 次访问与 `factor` 3.0 均保持不变。

算法性断言比绝对时间更稳：它们验证实现语义（有没有重复读盘、有没有退化成
全量重写、并行是否真的生效），不随 runner 快慢漂移。

### 新增用例与真实实现的对应关系

仓库里没有名为 `gonghao_scheduler` 的模块，因此按真实实现选取了两个可测点：

- **gonghao 热路径**：`modules/monitor/gonghao/gonghao.py` 的
  `analyze_realtime_logs`——一次遍历同时完成计数与明细行偏移收集（实时巡检
  每 10 分钟执行一次，是日志量增长后最敏感的部分）。
- **任务选择/状态推进**：`modules/sql/execute_sql/task_scheduler.py` 的
  `should_run_task`——稳态下读取 200 条状态并判断是否到期；配合已有的
  `task_scheduler.append` 覆盖「读状态 → 选任务 → 成功追加」完整闭环。

报表/导出选取 `dpzs` 的代表性操作：解析 `*_result.txt` 后生成格式一（地市
明细）与格式二（指标文件），落盘到临时目录，覆盖解析、汇总、成功率计算、
GBK 编码与文件写出。CLI 启动用子进程测量 `python -m xhm version/help` 的
端到端耗时（含解释器启动与包导入），阈值按数十毫秒量级单独放宽到 `factor=4`。

## 本地运行

本地开发 venv 的按精确版本重建（`scripts/rebuild-dev-venv.sh`）与 CI
`benchmark-results` artifact 核对步骤见 [`docs/DEV_VENV.md`](DEV_VENV.md)。

```bash
# 仅报告（不比对基线）
python3 -m benchmarks.run

# 列出用例
python3 -m benchmarks.run --list

# 写入 JSON / Markdown
python3 -m benchmarks.run --json /tmp/results.json --summary /tmp/summary.md

# 与基线比对（超阈值退出码 1）
python3 -m benchmarks.run --baseline benchmarks/baseline.json

# cProfile 剖析代表性用例（产物写入 benchmarks/profiles/，已 gitignore）
python3 -m benchmarks.profile --output-dir benchmarks/profiles --top 20
```

每项做**两次独立 pass**：每次 pass 各自 warmup 后重复 `repeats` 轮计时，
各取一个中位数；报告与门禁使用的 **中位数** 取两次 pass 中位数中的较小者
（min-of-two）。表中同一行的最小值、最大值与总体标准差来自被选中的那个
pass（即 `median_ms` 对应的那组样本），单 pass 样本数与 `repeats` 语义保持
不变。两次 pass 各自的中位数与选中下标另写入结果 JSON 的 `pass_medians`
与 `selected_pass`（`runs` 记录 pass 次数），便于判断哪一次被调度/IO 抖动
整体抬高；既有 `median_ms` 等字段全部保留，向后兼容。

表格另有一列 `peak(KiB)`：在计时样本之外单独执行一次 `work()`，用
`tracemalloc` 记录 Python 峰值分配（见下节）。单次运行通常只需数秒到十余秒
（当前 13 条用例 + 12 条断言，本地约 5 秒）。

## 内存指标（report-only）

`benchmarks/cases.py` 的 `Case.run()` 在计时样本跑完后，**再单独执行一次**
`work()` 来测量峰值内存：`tracemalloc.start()` → `work()` →
`get_traced_memory()` → `tracemalloc.stop()`，把峰值换算成 `peak_kib` 写入
结果 JSON、终端表格与 job summary。测量放在计时之外，因此不会扰动
`median_ms`；测量失败时 `peak_kib` 记为 `null` 并在 `peak_kib_note` 说明
原因，不影响用例通过。

局限与约定：

- **仅报告，不参与门禁**：回归判定仍只看 `median_ms` / `factor` /
  `min-delta-ms`。`--write-baseline` 可选写入 `peak_kib` 作为参考，但
  `_compare` 完全不读取该字段。
- `tracemalloc` 只统计 Python 层分配，**不含原生库/子进程内存**；它适合
  观察热路径的临时对象增长，不是进程 RSS。
- `cli.startup.version/help` 走子进程，测到的是父进程分配，没有参考意义，
  因此固定记 `null`（summary 中显示为 `-`）。
- 测量是在 `make()` 建好夹具后进行的，反映的是单次 `work()` 的**增量**
  分配峰值，而非整个用例生命周期的总和。

## 定期负载与剖析任务

`.github/workflows/perf-scheduled.yml` 与 PR 门禁解耦：

- **触发**：每周一 03:17 UTC 的 `schedule`，以及手动 `workflow_dispatch`；
  不监听 `pull_request`，因此不会阻塞任何 PR。
- **环境**：`ubuntu-22.04` + Python 3.13.17，与 `ci.yml` 的 benchmark job 一致，
  保证基线与定期任务可比。
- **内容**：先按 `benchmarks/baseline.json` 跑完整基准（缺失基线时降级为
  report-only），再用 `benchmarks/profile.py` 对配置缓存、任务调度、报表
  生成、gonghao 扫描四条代表性用例做一次 cProfile。
- **产物**：`benchmarks/results.json`、`benchmarks/profiles/<case>.prof`
  与 `<case>.txt`（累计/自身耗时两张榜）作为 artifact 保留 90 天；Markdown
  摘要写入 job summary。job 失败在 Actions 中直接可见。

下载产物示例：

```bash
gh run list --workflow=perf-scheduled.yml --limit 5
gh run download <run-id> --name perf-scheduled-<run-id> -D /tmp/perf
```

### 如何解读剖析结果

- **cumtime（累计）**：函数自身 + 调用链的总耗时，用来找「哪条路径最贵」；
- **tottime（自身）**：不含子调用的耗时，用来找真正的热点叶子；
- 例如 gonghao 扫描的 cumtime 集中在 `analyze_realtime_logs`，其 tottime 主要
  花在 `_iter_parsed_records`（逐行 `find`/`split`）——说明优化点在行解析，
  而不是计数字典；
- cProfile 本身有约 2 倍开销，剖析耗时只用于相对比较，不要当作基准绝对时间。

## 阈值方法（为什么不会因机器抖动误报）

1. **中位数 + 多轮重复 + 两次独立 pass 取较小值（min-of-two）**：每次 pass
   内部先 warmup 再多轮重复取中位数，压低单样本抖动；再做两次独立 pass 取
   两次中位数中的较小者，降低整段 pass 被 runner 调度/IO 抖动整体抬高的概率
   （同一 commit、同一 runner 标签 5 次 dispatch 整体速度可相差 0.70x–1.32x，
   单次 median 会被整段抬高而误报）。这只是测量与取值方式的抗抖动，不放宽
   `factor`、不改门禁公式，也不动 `benchmarks/baseline.json`。
2. **阈值来自 ubuntu runner 实测值，而不是开发机**：`benchmarks/baseline.json`
   的两阶段生成方式见下节。
3. **倍数阈值 + 绝对增量双条件**：只有同时满足
   `median > baseline × factor` **且** 绝对增量 `> 1ms` 才判失败。
   - `factor` 默认 3；纯噪声项（如 `fsync` 主导的 journal 追加）在基线里
     单独设为 4。
   - 微基准（中位数远小于 1ms）因此不会因为绝对时间波动让 job 变红，它们
     由算法性断言守住。
4. **算法性断言始终生效**：缓存/追加/并行语义退化会直接失败，不依赖时间。

### 新用例是否纳入门禁

新增的 5 条用例**全部纳入门禁**，与原有 7 条使用同一套判定规则；理由与
阈值选择如下：

| 用例 | 是否门禁 | `factor` | 说明 |
| --- | --- | --- | --- |
| `gonghao.analyze_realtime_20k` | 是 | 3 | 中位数约 10–20ms，绝对增量门槛可生效 |
| `report.dpzs_generate_5k` | 是 | 3 | 中位数约 2–4ms，覆盖解析 + 落盘 |
| `task_scheduler.should_run_task x3` | 是 | 4 | 中位数通常 < 1ms，相对离散度偏高，由断言兜底 |
| `cli.startup.version` | 是 | 4 | 子进程启动受调度/页缓存影响，放宽一档 |
| `cli.startup.help` | 是 | 4 | 同上，且额外渲染命令目录 |
| `parallel_batch_execute.8x10ms` | 是 | 3 | 中位数约 20ms，固定 sleep 主导，绝对增量门槛可生效 |

新用例先以 **report-only** 进入 PR：基线文件里没有对应条目时状态为 `new`，
不参与失败判定；从该 PR 的 benchmark job 读取 ubuntu runner 实测中位数后，
再把条目写入 `benchmarks/baseline.json` 并确认 CI 全绿。其余用例的基线保持
不变。

## 基线文件的产生与更新（两阶段）

基线必须来自 **GitHub Actions `ubuntu-22.04` + Python 3.13.17** 的 benchmark
job 实测值，不能在开发机（macOS/不同 CPU）上生成后直接提交。

1. 先合并/推送 benchmark 代码但不提交 `benchmarks/baseline.json`。此时
   workflow 检测不到基线文件，按 **report-only** 运行，表格写入 job summary。
2. 读取该 PR 的 benchmark job 实测中位数（job 输出中的 Timings 表，或下载
   `benchmark-results` artifact 的 `results.json`）。
3. 把这些数值写成基线并提交：

   ```bash
   # 在能复现 runner 数值的环境中直接生成
   python3 -m benchmarks.run --write-baseline benchmarks/baseline.json
   ```

   或手工按如下结构填写（`median_ms` 为微秒级时保留足够小数）：

   ```json
   {
     "schema_version": 1,
     "metadata": {
       "generated_at": "2026-...",
       "environment": {"python": "3.13.17", "platform": "Linux-...-x86_64"},
       "source_run": "https://github.com/xiaoming1511/xhm2/actions/runs/<id>"
     },
     "cases": {
       "framework_config.get.scalar x1000": {"median_ms": 0.4, "factor": 3.0},
       "task_scheduler.append": {"median_ms": 0.1, "factor": 4.0}
     }
   }
   ```

4. 再次推送，workflow 检测到基线文件后自动启用阈值门禁，确认 CI 全绿。

更新基线时，PR 描述里应写明新基线的来源 run 链接与生成时间。**不要**为了
让红色 job 变绿而放宽 `factor` 或直接改小 `median_ms`；先确认性能变化是否
真实、是否有意为之。

### 基线刷新流程

日常新增用例仍按上面的两阶段流程；当需要整体刷新基线（季度维护或重大性能
优化之后）时，按以下步骤执行：

1. **只在目标 CI 上生成**：`--write-baseline` 必须运行在
   `ubuntu-22.04` / Python 3.13.17 的 GitHub Actions 环境中（`ci.yml` 的
   `performance benchmark (Python 3.13.17)` job 或 `perf-scheduled.yml`）。
   禁止在开发机（macOS / 不同 CPU）上生成后直接提交——阈值会按本地机器速度
   漂移，导致 CI 反复误报。
2. **记录来源**：把本次运行的完整链接写入 `metadata.source_run`，并记录
   commit SHA 与 `generated_at`。同一份 PR 描述里也要给出该链接。
3. **确认新用例**：新用例先以 `new` 状态跑一轮，从 job 日志 / artifact 的
   `results.json` 读取实测 `median_ms`，再写入基线；再次推送后确认其状态为
   `ok`。其余用例的基线**不要顺手改动**，除非确有性能变化并在 PR 中说明。
4. **频率**：建议每季度刷新一次，或在确认过的大幅性能优化合并后刷新。刷新
   PR 与业务改动分开，便于审查「基线变化是否与代码变化匹配」。
5. **回退**：基线刷新出问题时，直接 `git revert` 该提交即可恢复旧阈值；
   不要通过放宽 `factor` 掩盖回归。

## 退出码

- `0`：所有算法性断言通过且无回归（或无基线时的 report-only）。
- `1`：任一条算法性断言失败，或任一项超过阈值。

## 已知限制

- 绝对阈值只能防「数量级」回退，微秒级波动不参与门禁（由算法性断言兜底）。
- 依赖 `fsync`、线程调度的用例在不同 runner 上有一定离散度，已用较宽
  `factor`、多轮中位数与两次 pass 取较小值抑制；若 CI 长期在阈值边缘抖动，
  应改为固定 runner 或进一步放宽该项 `factor`，而不是压缩测试轮数或彻底
  关闭门禁（两次 pass 都慢的真实回归仍会判红）。
- CLI 启动用例走子进程，测量的是「解释器启动 + 包导入 + 命令分发」的整体
  耗时；子进程无法被父进程的 cProfile 捕获，因此剖析集合不包含这两条用例。
- `benchmarks/results.json` 与 `benchmarks/profiles/` 是 CI/本地运行产物，
  已在 `.gitignore` 中忽略。
