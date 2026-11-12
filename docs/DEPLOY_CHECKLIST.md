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

- [ ] `python -m xhm config --validate` 通过。
- [ ] `sql.allowed_output_dirs` 覆盖全部输出目录（不在白名单会被拒绝）。
- [ ] 时区与 `check_date` / 定时窗口一致（`TZ=Asia/Shanghai`）。

## 4. 定时任务

- [ ] `cron` / 调度器调用 `xhm remote clean` 时带 `--yes`（非交互环境会自动跳过确认，
      但显式传入更清晰）。
- [ ] `xhm del_redis` 在非交互环境必须带 `--yes`，否则退出码 2。
- [ ] 首次部署（远端无旧文件）走 `NEW_FILE` 分支；**探测失败会中止该主机**，
      不会无备份覆盖（`common/checksum.py` 三态）。

## 5. 上线后自检

- [ ] `python -m unittest discover -s tests` 全绿。
- [ ] `python -m compileall -q common modules xhm menus tests` 无输出。
- [ ] 监控单轮耗时符合预期（每台主机一次 SSH，主机间并发）。
