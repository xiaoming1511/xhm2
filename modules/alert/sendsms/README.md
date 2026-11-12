# 日志文件解析模式：使用规则中定义的日志路径
python3 alert.py -rule jar_fail

# 日志文件解析模式：手动指定日志文件路径（支持通配符）
python3 alert.py -rule jar_fail -file "/var/log/monitor/*.log"

# 日志文件解析模式：自定义分隔符
python3 alert.py -rule jar_fail -file "/var/log/monitor/*.log" -sep ","

# 直接触发模式：通过参数构造告警消息
python3 alert.py -rule logic_alert -params task_name="和商汇" ip=10.108.232.132 status=FAIL err_msg="测试"

# 指定自定义配置文件
python3 alert.py -rule jar_fail -config /path/to/my_config.json

## 状态码语义（file_check_fail）

监控结果每行一个 JSON，`status` 是字符串状态码（常量见 common/status.py）：

| 码值 | 含义 | 典型原因 | 是否告警 |
|---|---|---|---|
| 1 | 正常 | 文件数符合预期 | 否 |
| 0 | 业务异常 | 当天取数任务没跑，或产出数量不对 | 是 |
| 2 | 环境异常 | 主机不可达 / ansible 不可用 / 清单解析失败 / 目录不存在 | 是 |

`deferred: true` 表示「未到判定时刻」（规则里的 `not_before` 之前），此时
status 固定为 1、不告警，只把当前文件数写进 `message` 便于回溯。

规则阈值改成了 `conditions`（OR）：`status == "0"` 或 `status == "2"` 都发短信。
此前的写法只认 `"0"`，主机失联（`"2"`）反而不会告警。
