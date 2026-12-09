# 部署检查清单

上线前按顺序过一遍。带 **[O-x]** 的条目是历史遗留运维待办，未能由代码消除。

## 1. 主机与 SSH

- [ ] 清单 `ansible/inventory/hosts.ini` 已包含全部目标主机，别名与 IP 对应正确。
- [ ] **[O-4] 低版本 OpenSSH（< 7.6）主机需预置 known_hosts。**
      CentOS 7 自带 OpenSSH 7.4 不支持 `StrictHostKeyChecking=accept-new`，
      框架会升级为严格校验（`yes`），未预置会被拒绝连接。逐台执行：

      ```bash
      ssh-keyscan -H <host> >> ~/.ssh/known_hosts
      ```

      校验：`ssh -o StrictHostKeyChecking=yes <host> true` 无提示即通过。
      该策略是有意为之（不再静默降级为 `no`，避免中间人风险），
      详见 `common/ssh_utils.py` 的 `_ssh_supports_accept_new`。

## 2. 凭据

- [ ] ClickHouse 口令通过 `XHM_CLICKHOUSE_PASSWORD` 注入，仓库内无明文。
      `modules/sql/execute_sql/temp.sh` 未设置该变量会直接退出（rc=2）。
- [ ] MySQL 走 `mysql_config_editor` 的 `--login-path`，未在命令行传 `-p`。
- [ ] Redis 口令通过 `REDISCLI_AUTH` 环境变量传递（要求 redis-cli >= 5.0）。

## 3. 配置与路径

- [ ] 机器上**只保留一份代码**。若必须并存（如 `/projects/xhm` 旧的、
      `/projects/xhm2` 新的），不要让 `PYTHONPATH` 指向旧目录：
      `python3 execute_sql.py` 已把本文件所属仓库根前置到 `sys.path`，
      但 `python -m xhm` 等入口仍可能被 `PYTHONPATH` / 已安装副本影响。
      自检：`python3 -c "import common, modules.sql.execute_sql.config as c;
      print(common.__file__, c.__file__)"` 应都指向当前目录树。
- [ ] `python -m xhm config --validate` 通过。
- [ ] 配置文件定位（`common/config_path.py`，各命令口径统一）：
      裸文件名先在**执行命令时所在目录**找，缺失再回退「模块目录 → 仓库根」，
      `xhm sql gongdan.json` 因此在任何目录都能用；带目录部分（`./a/x.json`、
      绝对路径）按字面解析、不做回退。
- [ ] `xhm sql` **必须显式给配置文件**，不写直接报错（不会猜默认文件，避免误跑
      仓库自带的生产任务配置）。cron 里必须写明确文件名或全路径。
- [ ] `xhm check-files` / `xhm alert` 的配置文件可选：不写时仍用 framework.yaml
      → 模块目录的默认 `config.json`；写了则同样先找当前目录。
- [ ] `sql.allowed_output_dirs` 覆盖全部输出目录（不在白名单会被拒绝）。
- [ ] 时区与 `check_date` / 定时窗口一致（`TZ=Asia/Shanghai`）。

## 4. 定时任务

- [ ] `cron` / 调度器调用 `xhm remote clean` / `archive` 时必须带 `--yes`
      （非交互环境未显式传 `--yes` 会直接退出码 2；`target=all/*` 交互环境也必须传）。
- [ ] `xhm del_redis` 在非交互环境必须带 `--yes`，否则退出码 2。
- [ ] 首次部署（远端无旧文件）走 `NEW_FILE` 分支；**探测失败会中止该主机**，
      不会无备份覆盖（`common/checksum.py` 三态）。

## 5. 上线后自检

- [ ] `python -m unittest discover -s tests` 全绿。
- [ ] `python -m compileall -q common modules xhm menus tests` 无输出。
- [ ] 监控单轮耗时符合预期（每台主机一次 SSH，主机间并发）。
- [ ] 升级 Nacos 前先跑 `.github/workflows/nacos-compat.yml` 的真实版本
      兼容性 job（固定 2.x；Nacos 3 已移除项目使用的 v1 API）。
- [ ] 需要生产只读自检时，按 `docs/SMOKE_REAL_NACOS_AND_PROD.md` 显式提供
      目标并二次确认；该脚本默认拒绝，开发期间不得连接生产主机。
