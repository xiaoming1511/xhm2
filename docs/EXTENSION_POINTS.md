# 扩展点清单（避免反复修改底层 common 代码）

本文件记录仓库里**已经预留的扩展点**：新增一类业务/一种数据源/一套拓扑时，应当
「登记」而不是「改底层分支判断」。规则统一为 *注册 + 按名分发*，并且注册表在导入期
校验参数、重名默认报错，避免静默覆盖。

设计共识（新增扩展点时请沿用）：

1. **注册函数**：`register_xxx(name, ...)`，参数非法/重名（未 `replace=True`）抛
   `ValueError`，错误在导入期暴露。
2. **查询函数**：`available_xxx()` 返回排序后的已知名字，便于报错信息里列出可选值。
3. **未知名字**：要么抛错并列出可选值，要么告警后回退默认（如监控策略），不允许
   静默什么都不做。
4. **依赖注入**：底层不直接 import 具体实现，能由调用方注入的就注入（例如
   `common/secret_tool.invoke_decrypt_tool` 的 `run`），否则单测无法打桩。

---

## 1. 输出格式：`common/output.py`

```python
from common.output import register_formatter, create_formatter, available_formats


def csv_factory(*, command="", json_indent=2): ...


register_formatter("csv", csv_factory)  # 重名需 replace=True
fmt = create_formatter(fmt="csv", command="report")  # 未传 fmt 时按 json_mode 选 text/json
fmt.success("ok")
fmt.output_result()
```

- 子类覆盖 `name` 与 `render(payload) -> str` 即可；`success/error/...` 收集进 `_data`。
- 前缀 `[+]/[-]/[!]/[*]` 是 `OutputFormatter` 的类属性，可被子类覆盖。
- `json_mode` 必须保持**可写实例属性**（既有测试会直接赋值）。

## 2. Ansible playbook：`common/ansible_ops.py`

```python
from common.ansible_ops import register_playbook, get_playbook_op_path

register_playbook("diff", "remote_diff.yml")  # command 操作 -> playbook 文件名
path = get_playbook_op_path("diff")  # 每次实时解析，支持热加载
```

- `PLAYBOOK_FILES` 是登记表；`available_playbook_ops()` 供报错时列可选操作。
- 统一的执行+失败兜底走 `run_playbook_checked(...)`，不要再在业务函数里各写一遍。

## 3. 监控策略：`modules/monitor/process_monitor/monitor.py`

```python
from modules.monitor.process_monitor.monitor import register_monitor_strategy


def _strategy_my_topology(context, service_name, group_name, hosts, skip_ips=None): ...


register_monitor_strategy("my_topology", _strategy_my_topology)
```

- 策略名由 `monitor.services.<服务>.strategy` 指定，未登记的名字告警后回退
  `DEFAULT_STRATEGY`（`layered_config`）。
- `context` 由 `_build_monitor_context(...)` 构造，包含 `jar_clusters`、
  `logging_config`、`executor` 等，策略不需要自己再读一遍配置。

## 4. 清单文件格式：`common/inventory_parser.py`

```python
register_inventory_format(
    "json", match=lambda p: p.endswith(".json"), read_sections=..., read_enabled=...
)
```

- 匹配按登记顺序生效，`ini` 是恒真兜底项；`detect_inventory_format(path)` 供诊断。
- 新增格式只实现两个读取函数即可，`load_inventory_file` / `read_enabled_flags`
  不用改。

## 5. 环境拓扑（哪个服务组代表环境活跃）：`common/inventory_monitoring.py`

```python
from common.inventory_monitoring import register_env_service

# 默认已登记 nginx -> jar_{suffix}
register_env_service("keepalived", "app_{suffix}")
detect_active_env_suffixes(service="keepalived")
get_active_cluster_jar_hosts(service="keepalived")
```

- 模板必须含 `{suffix}` 占位符；`env_group_suffix(group)` 是唯一的「组名取环境后缀」实现。

## 6. 配置节白名单：`common/framework_config.py` + `common/config_validator.py`

新增业务配置节 → 只在 `_DEFAULTS` 加一段：

```python
_DEFAULTS = {..., "my_new_section": {"key": "value"}}
```

`default_section_names()` 会把它带进配置校验器的可选节白名单
（`optional_section_names()`），不需要再改 `FRAMEWORK_SCHEMA`。

## 7. 密文解密工具协议：`common/secret_tool.py`

```python
from common.secret_tool import check_decrypt_tool, invoke_decrypt_tool, STAGE_RUN_FAILED

reason = check_decrypt_tool(tool)  # None=可用
outcome = invoke_decrypt_tool(cipher, tool, run_command, use_stdin=True)
if outcome.stage == STAGE_RUN_FAILED:
    raise XhmError("...", detail=outcome.detail)
plain = outcome.plain  # 空输出时 stage=STAGE_EMPTY，绝不返回空串
```

- `run` 由调用方注入，单测可 `patch("<调用方模块>.run_command")`。
- 当前消费者：`common/clickhouse_client.py`、`modules/tools/del_redis.py`。
  新增密文场景（新数据库口令等）直接复用，不要复制 argv/stdin 拼装逻辑。

## 8. SQL 参数读写：`modules/sql/param_core.py`

生产入口与演练副本共用 `ParamOps`（`run_sql`/`render` 由调用方注入）：

```python
from modules.sql.param_core import ParamOps, build_usage

ops = ParamOps(
    run_sql=my_runner,
    render=my_renderer,
    table=TABLE,
    sep=SEP,
    command="my-query",
    uppercase_codes=False,
)
sys.exit(ops.run(sys.argv[1:]))
```

- 校验、转义、建 SQL、解析、三行式展示都在内核里；入口只保留「怎么连、怎么显示」。
- 执行命令统一走 `param_core.run_sql_command(cmd, timeout=..., env=..., stdin_data=...)`：
  非零退出码统一转成 `MySQLQueryError`，两个入口不再各写一遍。
- 生产入口 `modules/sql/queryAndUpdate_sql.py` 与演练副本
  `modules/sql/yuan/queryAndUpdate_sql.py` 是**薄封装**，只允许在「连接方式 /
  配置来源 / 渲染风格」上不同；修改内核或任一副本时必须双份验证（副本仍被
  外部 cron 直接执行）。
- 新增数据库方言时给 `ParamOps` 传不同的 `build_*` 结果或 `uppercase_codes` 等参数，
  不要 fork 一份内核。

## 9. 展示与编码（唯一实现）

- `common/terminal_ui.pad_text(text, width)` / `print_table(rows, headers, empty_text=...)`：
  表格补空格、按显示宽度对齐，不要再手写 `ljust`。
- `common/text.align_stdio_encoding()`：控制台编码对齐的唯一实现，
  `common/__init__.py` 与 `xhm/__main__.py` 都委托它。

## 10. 代码质量检查：`common/code_quality.py`

- `annotation_core_files()`：白名单里**真实存在**的文件；
  `stale_annotation_core_files()`：失效条目（改名/删除后应清理）。
- 白名单是手写的，新增核心模块时补一行；失效条目由上述函数显式暴露，
  不会再「静默不匹配」。

## 11. 命令行登记：`common/command_catalog.py` + `common/entrypoint.py`

命令名、分组、别名、帮助文本、模块路径只有**一份**：`common/command_catalog.py`
的 `_SPECS`（通过 `CommandSpec` / `register_command_spec` 登记）。`xhm help`
表格、`--check` 一致性自检、别名解析都读它；`common/cli.py` **只保存
canonical name → handler**，不再保存别名/帮助，也不做第二套冲突校验。

新增一个子命令 = 目录登记一条 + 模块底部自注册一行，**不用改
`xhm/__main__.py`**：

```python
# 1) common/command_catalog.py 的登记表里加一条
CommandSpec(
    "my-command",
    "工具",
    "一句话说明",
    "modules.tools.my_tool",
    ("myc",),
)

# 2) 模块入口文件底部
from common.entrypoint import register_module_entry

if __name__ == "__main__":
    sys.exit(main())
else:
    register_module_entry("my-command")  # 别名/说明自动从目录补齐
```

- `register_module_entry(command)` 缺省从目录取别名/说明/模块路径；只有脚本
  模式专用、不进 `xhm` 子命令的模块不必登记。
- 一致性由 `xhm help --check` 校验（模块未登记命令 / 命令无模块 / 别名冲突），
  不一致时退出码 2；`tests/test_command_catalog.py` 覆盖同样规则。
- 别名冲突在 `register_command_spec` / 导入期就抛错，不会出现两个命令抢同一个
  别名；`register_module_entry` 显式传入的别名若指向别的命令也会立即报错。

## 12. 告警行格式：`modules/alert/sendsms/alert.py`

```python
from modules.alert.sendsms.alert import register_line_format, available_line_formats


def _parse_my_format(line, config, rule):
    return {"key": ..., "name": ..., "value": ...}  # 返回 dict 或任意值


register_line_format("my_fmt", _parse_my_format)  # 重名需 replace=True
```

- 规则里写 `format: my_fmt` 即生效；不写或写 `auto` 走原有的
  「先 json 再分隔符」逻辑。
- 内置 `json` / `delim` / `tok`；解析结果统一补 `raw_line`，非 dict 值会被包成
  `{"value": ...}`，所以下游取值逻辑不需要为新格式再改。
- 未知格式名会告警并回退 `auto`（不静默、也不中断采集）。

## 13. 报表模式与采集字段类型：`modules/report/dpzs_data/`

```python
from modules.report.dpzs_data.dpzs import register_report_mode, available_report_modes
from modules.report.dpzs_data.dpzs_collect import (
    register_collect_value_type,
    available_collect_value_types,
)

register_report_mode("my_mode", lambda args, config_path: ...)  # 对应 --mode my_mode
register_collect_value_type("money", lambda raw: "{:.2f}".format(float(raw)))
```

- 内置报表模式：`collect` / `csv` / `category`（默认）；`--mode` 的参数列表来自
  `available_report_modes()`，未知模式抛 `XhmError` 并列出可选值。
- 内置字段类型：`int` / `float2` / `raw`；采集配置里 `2:int` 这类写法即查表，
  未登记类型告警后回退 `raw`（不会中断整份报表）。

## 14. 配置热更新钩子：`common/runtime_refresh.py`

模块如果**在 import 期**把配置快照成了模块常量（默认 SSH 用户、playbook 映射、
清单路径、日志检索默认用户……），就登记一个无参刷新回调：

```python
from common.runtime_refresh import register_refresh_hook

register_refresh_hook("common.my_module", refresh_runtime_config)
```

- `framework_config.reload_config()` 只遍历登记表，**不再写死模块名**，也不会
  反向 import 具体模块；新增带快照的模块不需要动任何底层文件。
- 单个钩子抛异常会被隔离（stderr 告警 + 返回失败列表），不会让其它模块的配置
  卡在旧值；需要严格模式时用 `refresh_runtime_snapshots(raise_errors=True)`。
- 已登记：`common.ssh_utils`、`common.log_search`、`common.ansible_ops`、
  `common.inventory_utils`。用 `available_refresh_hooks()` 查看。
- **优先不要快照**：能让配置项走 `common/settings.py` 的惰性读取（`make_lazy_attrs`）
  或 `common/config.py` 的 PEP 562 `__getattr__`，就别再加钩子。

## 15. 远程进程/端口探测：`common/inventory_monitoring.py`

```python
from common.inventory_monitoring import (
    register_process_match,
    available_process_matches,
    register_port_probe_command,
    available_port_probe_commands,
)

register_process_match("by_user", ("-u",), description="按启动用户过滤")
register_port_probe_command("lsof", "lsof -iTCP -sTCP:LISTEN -n -P", prepend=True)
```

- 进程匹配：配置里 `process_match: by_user` 即生效；`check_nginx`、
  `process_monitor` 等调用方都不用改。`get_process_match()` 把配置值解析成
  已登记策略，未知值告警后回退 `cmdline`（`exact` 用于 nginx 这类 comm 名的
  精确匹配）。
- 监听端口：内置 `ss` → `netstat` 的探测命令链（老机器只有 net-tools、新机器
  只有 iproute2）。`check_remote_port()` 与 `batch_probe_host()` 共用同一条链，
  换探测工具只需 `register_port_probe_command(..., prepend=True)` 登记一行，
  两处调用方都不用改；命令输出需保持 `地址:端口` 的表格形状（解析见 `_PORT_RE`）。

## 16. SQL 任务类型：`modules/sql/execute_sql/task_types.py`

```python
from modules.sql.execute_sql.task_types import register_task_type

register_task_type(
    "redis_export",
    prepare=my_prepare,
    execute=my_execute,
    requires_sql=False,
    description="Redis key 导出",
)
```

- 任务配置里写 `"type": "redis_export"` 即生效；`task_preparer._prepare_task`
  与 `execute_sql._execute_task_by_type` 都只查表，不再有 `if type == "dump"`
  这类分支。
- 契约：`prepare(index, task, time_params, label, auto_hint)` 返回 prepared dict
  或 `None`；`execute(task, prepared, label)` 返回 `(ok, code, message)`。
  `requires_sql=True` 表示必须提供 `sql`/`sqls`（默认 True；dump 为 False）。
- 未知类型回退到 `select` 并告警一次（保护历史配置里 `type: sql` 这类写法）；
  `task_type_names()` / `available_task_types()` 供 `--help` 展示。

## 17. 菜单执行方式与参数类型：`menus/menu_registry.py`

```python
from menus.menu_registry import register_task_runner, register_param_type

register_task_runner("pwsh", my_pwsh_builder)  # 配置里 "type": "pwsh"
register_param_type("float", my_float_collector)  # 配置里 "type": "float"
```

- `menus/menu_tools.py` 的 `build_cmd` / `collect_task_args` 只查登记表；
  menu_config.json 里新增执行方式或参数类型不用改 Python。
- 契约：runner `(task, dyn_args) -> List[str]`；collector
  `(prompt, out) -> bool`（返回 False 表示用户取消）。
- 与 alert/dpzs 不同，这里**未知名字直接抛 ValueError**（列可用值）：菜单配置
  写错应当在启动时报错，静默回退等于「点了没反应」。

## 18. 远程操作：`common/remote_ops.py`

```python
from common.remote_ops import register_remote_op

register_remote_op(
    "tail",
    "command",
    min_args=2,
    build_extra_vars=lambda pos: {"target": pos[0], "cmd": "tail -n 100 " + pos[1]},
    usage_args="<target> <log_path>",
    description="看日志尾部",
)
```

- `xhm remote <子命令>` 的用法文本、参数个数校验、extra vars 组装、以及
  clean/archive 的路径守卫全部来自登记表；`xhm/remote_cmd.py` 只负责跑
  `op.playbook` 对应的 playbook。
- `guard(extra_vars, argv)` 返回 `None` 放行、返回整数则作为退出码（内置
  `apply_clean_guard` 拒删 `log` 路径、`apply_archive_guard` 拒删系统目录）。
- `allow_kv_extras=True` 时才接受 `k=v` 形式的额外变量，且必须同时提供
  `allowed_kv_keys=(...)` 显式白名单：未列入的键、`_` 开头的键（含 playbook
  内部安全变量如 `clean_deny_exact` / `_allow_re` / `_src_norm` / `_cfg_allow_re`）
  在进入 guard 前即被拒绝（fail-closed，退出码 2），避免 Ansible `-e` 覆盖
  playbook 内部判定变量。内置 clean/archive/cfg 的白名单见
  `common/remote_ops.py` 各 `register_remote_op`。

## 19. 报表推送路由：`modules/report/dpzs_data/dpzs_common.py`

```python
from modules.report.dpzs_data.dpzs_common import register_push_route

register_push_route(".json", lambda mgr, path: mgr.push_to("scp", path))
```

- 默认：`.tok` 只推 local、`.txt` 只推 scp、其余（`*` 兜底）推所有渠道。
  渠道未配置时告警跳过，不抛异常。
- `push_report_files` 只按扩展名查路由，新增报表文件类型不用改推送逻辑。

## 20. ClickHouse 常用查询命令：`menus/ch_query/ch_commands.py`

```python
from menus.ch_query import ch_commands as cc

cc.register_command_parser("slowlog", my_parser)  # 新增 nycx/nyshowerror 之外的命令
```

- `parse_command` 只查登记表；解析器契约 `(rest_tokens, now) -> QueryRequest`。
- 查询项本身（模板、用法、摘要、参数）仍是 `VARIANTS` 里加一条 `Variant`；
  「最近 N 分钟」类查询用 `recent_minutes=N` 表达，摘要文案不用写死 `vid`。

## 21. 底层函数加参数（不是加类型，而是改签名）

登记表解决「新增一类」，本节解决「给已有底层函数加一个入参」——这类改动**不该**
让全项目调用方跟着改。以 `common/ssh_utils.run_remote_command` 为例。

### 三原则（违反任一条就会被迫改所有调用方）

1. **只加在末尾，默认值 = 旧行为**。新参数必须是关键字参数（`*,` 之后），且默认值
   让不传时行为与改动前逐字一致。
2. **绝不插在中间、绝不给已有位置参数改顺序**。仓库里有按位置传参的老调用：
   `common/inventory_monitoring.py:366` 是
   `utils.run_remote_command(host, command, inv_utils._resolve_user(user))`。
   若把新参数插到 `command` 与 `user` 之间，这里会把 user 当新参数、把新参数的值
   当 user——不报错，只是连错用户（最坏的一类 bug）。
3. **中间层用 `**kwargs` 或显式可选参数透传**，不要每个业务模块各写一份。
   门面重导出（`common/utils.py`）不消耗成本——它绑的是同一个函数对象，
   底层签名一改，门面自动跟着改。

### 四步改法（以「给 SSH 加 port / 额外 ssh 参数」为例）

```python
# 第 1 步：底层加关键字参数（common/ssh_utils.py）
def build_ssh_command(
    host: str,
    command: str,
    user: Optional[str] = None,
    *,
    connect_timeout: int = 10,
    batch_mode: bool = True,
    strict_host_key_checking: Optional[bool] = None,
    quiet: bool = False,
    control_master: bool = True,
    control_path: str = DEFAULT_CONTROL_PATH,
    port: int = 22,  # ← 新增，默认 22 = 旧行为
    extra_args: Optional[Sequence[str]] = None,  # ← 新增，默认 None
) -> List[str]: ...


# 第 2 步：上层包装原样透传（同一个文件里的 run_remote_command）
def run_remote_command(
    host: str,
    command: str,
    user: Optional[str] = None,
    timeout: int = 60,
    stdin_data: Optional[str] = None,
    *,
    port: int = 22,
    extra_args: Optional[Sequence[str]] = None,
) -> Tuple[bool, str]:
    ssh_cmd = build_ssh_command(host, command, user=user, port=port, extra_args=extra_args)
```

```python
# 第 3 步：只改「汇合点」——那些把参数打包再往下发的包装函数
# common/inventory_monitoring.py：批量脚本入口，透传即可
def batch_probe_host(host, process_names=None, user=None, *, port: int = 22, extra_args=None):
    ok, out = utils.run_remote_command(
        host, command, inv_utils._resolve_user(user), port=port, extra_args=extra_args
    )
```

第 4 步：调用方**不改**。`common/checksum.py:87` 的
`run_remote_command(host, cmd, user=user, timeout=timeout)`、
`common/log_search.py:90`、`common/push.py:297/316`、`modules/tools/del_redis.py`
全部保持原样；只有**真正要用新参数**的调用方（例如某个走非 22 端口的主机）
才在自己的那一行加 `port=2222`。

### 什么时候「汇合点」必须改

| 中间层 | 是否需要改 | 原因 |
|---|---|---|
| `common/utils.py`（门面再导出） | 不用 | 同一个函数对象，签名自动跟随 |
| `common/ssh_utils.py` 内的 `run_remote_command` | 要 | 它自己构造 ssh 命令 |
| `common/inventory_monitoring.py` 的 `batch_probe_host` | 要 | 把参数打包成远端脚本 |
| `common/parallel_utils.py` 的 rsync 通道 | 要看 | 用的是 `build_rsync_ssh_e_option`，与 ssh argv 不同 |
| `modules/*`、`menus/*` 业务代码 | 一般不用 | 只在真要用新能力时改 |

### 真不兼容的改动（必须改语义/删参数）

不要直接改，按「新名字 + 旧名薄包装」过渡：

```python
def run_remote_command_v2(...) -> ...:      # 新语义
    ...

def run_remote_command(*args, **kwargs):    # 旧名继续可用，转调 + 弃用提示
    safe_print("[!] run_remote_command 已由 run_remote_command_v2 取代")
    return run_remote_command_v2(*args, **kwargs)
```

仓库先例：`load_hosts_ini_file = load_inventory_file`、
`RemoteError = SSHConnectionError`、`xhm/remote_cmd.py` 里的
`_apply_clean_guard` 别名（都带 `# noqa: F401  门面再导出，勿删`）。

### 验证清单

1. `inspect.signature` 快照：新参数有默认值、位置参数顺序未变。
2. 老调用形式仍可用——至少保留一条不传新参数的回归用例。
3. `python -m ruff check .` + 全量单元测试（`python -m unittest discover -s tests`）。
4. 脚本模式（`cd modules/xx && python xx.py`）与包模式（`python -m xhm ...`）各跑一次，
   因为 crontab 走的是前者。

---

## 修改底层代码时的红线

1. `common/utils.py`、`common/ansible_ops.py` 里的
   `# noqa: E402,F401  门面再导出，勿删` 块不许被 `ruff --fix` 删掉
   （见 `docs/CODE_STYLE.md`）。
2. 既有单元测试的打桩点即「隐式接口」：例如
   `tests/test_ch_password.py` patch `common.clickhouse_client.run_command`、
   `tests/test_query_update_safety.py` patch `yuan.queryAndUpdate_sql._config`。
   重构时必须保住这些名字与「调用时读取」的时机。
3. 改动涉及探测/部署/告警时，先跑可离线跑的用例：
   `python -m unittest tests.test_ch_cmd tests.test_ch_password tests.test_ch_query
   tests.test_infra tests.test_path_and_args tests.test_query_update_safety
   tests.test_sql_safety tests.test_dml_confirm tests.test_dml_safety
   tests.test_unused_modules`
