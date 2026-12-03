## 简介
这是一个用于集群节点（如 Nginx、Redis、Nacos 等）日常状态巡检和日志管理的自动化脚本库。

## 使用方法

# 监控单个 JAR 集群（终端输出）
python3 monitor_new.py -jar jar_a/b/c

# 监控单个 NGINX 集群（终端输出）
python3 monitor_new.py -nginx nginx_a/b/c

# 监控单个 REDIS 集群（终端输出）
python3 monitor_new.py -reids redis_a/b/c

# 监控单个 NACOS 集群（终端输出）
python3 monitor_new.py -nacos nacos_a/b/c

# 监控单个 REDIS 集群并写入日志文件
python3 monitor_new.py -redis redis_a/b/c --with-log

# 同时监控多个指定集群
python3 monitor_new.py -jar jar_a/b/c -nginx nginx_a/b/c -reids redis_a/b/c

# 监控所有集群（自动遍历所有 jar*/nginx*/redis*/nacos* 分组）
python3 monitor_new.py --all

# 监控所有集群，不输出终端，仅写日志文件
python3 monitor_new.py --all --no-console
