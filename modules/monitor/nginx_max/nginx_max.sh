#!/bin/bash
#
# NG请求量峰值阈值告警脚本
# 逻辑：统计每台主机【上一分钟】的实际请求数，汇总后超阈值则告警
# 部署：crontab -e  ->  */1 * * * * /projects/xhm/nginx_max/nginx_peak_alert.sh
#

# ===================== 配置区 =====================
HOSTS=(
  "10.108.232.213"
  "10.108.232.214"
  "10.108.232.215"
  "10.108.232.216"
  "10.108.232.217"
  "10.108.232.218"
)

LOG_PATH="/logs/nginx1087/access.log"
THRESHOLD=10000
DAY=`date +%Y%m%d`
LOG_FILE="/projects/xhm/modules/monitor/nginx_max/nginx_peak_alert_${DAY}.txt"
SSH_USER="wasadmin"
SSH_OPTS="-o ConnectTimeout=5 -o StrictHostKeyChecking=no -o BatchMode=yes"

ALERT_HOST="ftpuser@10.252.186.189"
# ==================================================

timestamp() {
  date '+%Y-%m-%d %H:%M:%S'
}

log() {
  echo "[$(timestamp)] $*" >> "$LOG_FILE"
}

# 上一分钟时间戳关键字，例如 2026-05-19T17:39
get_prev_minute_keyword() {
  date -d '1 minute ago' '+%Y-%m-%dT%H:%M'
}

# 通过sendsms发送告警
send_alert() {
  local message="$1"
  ssh -q ${ALERT_HOST} ". ~/.profile;perl /projects/tools/execute/sendsms '${message}' hsh 10086123"
  if [[ $? -eq 0 ]]; then
    log "INFO: 告警发送成功"
  else
    log "ERROR: 告警发送失败"
  fi
}

# 获取单台主机上一分钟的请求量
get_minute_count() {
  local host="$1"
  local keyword="$2"
  ssh $SSH_OPTS "${SSH_USER}@${host}" \
    "grep '${keyword}' ${LOG_PATH} 2>/dev/null | wc -l" 2>/dev/null
}

# ==================== 主逻辑 ====================
prev_keyword=$(get_prev_minute_keyword)

log "INFO: ========== 开始检测 =========="
log "INFO: 监控时间段: ${prev_keyword}"

total_count=0
detail=""
host_ok=0
host_fail=0

for host in "${HOSTS[@]}"; do
  count=$(get_minute_count "$host" "$prev_keyword")

  if [[ -z "$count" || ! "$count" =~ ^[0-9]+$ ]]; then
    log "WARN: ${host} 获取行数失败，跳过"
    ((host_fail++))
    detail+="${host}:获取失败; "
    continue
  fi

  total_count=$((total_count + count))
  ((host_ok++))
  detail+="${host}:${count}; "

  log "INFO: ${host} ${prev_keyword} 请求数=${count}"
done

log "INFO: 汇总: 总请求数=${total_count}, 阈值=${THRESHOLD}, 成功=${host_ok}台, 失败=${host_fail}台"

if (( total_count > THRESHOLD )); then
  now=$(timestamp)
  alert_msg="和商汇Nginx请求量峰值告警 时间:${now} 汇总请求量:${total_count} 阈值:${THRESHOLD}"

  send_alert "$alert_msg"
  log "WARN: 触发告警! 总请求量=${total_count} > 阈值=${THRESHOLD}"
else
  log "INFO: 正常，总请求量=${total_count} <= 阈值=${THRESHOLD}"
fi

log "INFO: ========== 检测结束 =========="
