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

算法性断言比绝对时间更稳：它们验证实现语义（有没有重复读盘、有没有退化成
全量重写、并行是否真的生效），不随 runner 快慢漂移。

## 本地运行

```bash
# 仅报告（不比对基线）
python3 -m benchmarks.run

# 列出用例
python3 -m benchmarks.run --list

# 写入 JSON / Markdown
python3 -m benchmarks.run --json /tmp/results.json --summary /tmp/summary.md

# 与基线比对（超阈值退出码 1）
python3 -m benchmarks.run --baseline benchmarks/baseline.json
```

每项在 warmup 后重复多轮，表中给出 **中位数**、最小值、最大值与总体标准差。
单次运行通常只需数秒。

## 阈值方法（为什么不会因机器抖动误报）

1. **中位数 + 多轮重复**：降低单次调度抖动的影响。
2. **阈值来自 ubuntu runner 实测值，而不是开发机**：`benchmarks/baseline.json`
   的两阶段生成方式见下节。
3. **倍数阈值 + 绝对增量双条件**：只有同时满足
   `median > baseline × factor` **且** 绝对增量 `> 1ms` 才判失败。
   - `factor` 默认 3；纯噪声项（如 `fsync` 主导的 journal 追加）在基线里
     单独设为 4。
   - 微基准（中位数远小于 1ms）因此不会因为绝对时间波动让 job 变红，它们
     由算法性断言守住。
4. **算法性断言始终生效**：缓存/追加/并行语义退化会直接失败，不依赖时间。

## 基线文件的产生与更新（两阶段）

基线必须来自 **GitHub Actions `ubuntu-22.04` + Python 3.12** 的 benchmark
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
       "environment": {"python": "3.12.x", "platform": "Linux-...-x86_64"},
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

## 退出码

- `0`：所有算法性断言通过且无回归（或无基线时的 report-only）。
- `1`：任一条算法性断言失败，或任一项超过阈值。

## 已知限制

- 绝对阈值只能防「数量级」回退，微秒级波动不参与门禁（由算法性断言兜底）。
- 依赖 `fsync`、线程调度的用例在不同 runner 上有一定离散度，已用较宽
  `factor` 与多轮中位数抑制；若 CI 长期在阈值边缘抖动，应改为固定 runner
  或进一步放宽该项 `factor`，而不是压缩测试轮数。
- `benchmarks/results.json` 是 CI/本地运行产物，已在 `.gitignore` 中忽略。
