#!/bin/bash
#
# NG请求量峰值阈值告警脚本
# 逻辑：统计每台主机【上一分钟】的实际请求数，汇总后超阈值则告警
#
# 部署（路径按脚本位置派生，xhm / xhm2 两套部署通用）：
#   crontab -e ->  */1 * * * * /path/to/xhm2/modules/monitor/nginx_max/nginx_max.sh
#
# 错误处理取舍：本脚本**不用 set -e**。单台主机 ssh/grep 失败属于预期情况
# （网络抖动、日志轮转中），必须继续汇总其余主机；若加 -e，一次 ssh 超时就会
# 让整轮告警消失 —— 那才是真正危险的。只开 -u 与 pipefail 兜住变量拼写错误。

set -uo pipefail

# ===================== 配置区 =====================
HOSTS=(
    "10.108.232.213"
    "10.108.232.214"
    "10.108.232.215"
    "10.108.232.216"
    "10.108.232.217"
    "10.108.232.218"
)

LOG_PATH="${NGINX_LOG_PATH:-/logs/nginx1087/access.log}"
THRESHOLD="${NGINX_THRESHOLD:-10000}"
DAY=$(date +%Y%m%d)
SSH_USER="${NGINX_SSH_USER:-wasadmin}"
# OCR 批次二十九：主机密钥校验由 no 改为 accept-new——主机清单是静态的，
# 首连后 known_hosts 即固定；no 会让 MITM 冒充被监控主机或短信网关，
# 压制/伪造告警。首次连接前仍需预置 known_hosts 或接受一次 accept-new。
# （如需恢复旧行为可 export NGINX_SSH_HOSTKEY=no）
if [ "${NGINX_SSH_HOSTKEY:-accept-new}" = "no" ]; then
    _HK="no"
else
    _HK="accept-new"
fi
SSH_OPTS="-o ConnectTimeout=5 -o StrictHostKeyChecking=${_HK} -o BatchMode=yes"
unset _HK

ALERT_HOST="${NGINX_ALERT_HOST:-ftpuser@10.252.186.189}"
# ==================================================

# 仓库根：<repo>/modules/monitor/nginx_max -> 上三级
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
XHM_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
LOG_DIR="${XHM_ROOT}/modules/monitor/nginx_max"
LOG_FILE="${LOG_DIR}/nginx_peak_alert_${DAY}.txt"

# 日志目录必须存在：原实现直接 >> 重定向，目录缺失时每分钟静默写失败，
# 告警「没触发」和「触发了但没留痕」无法区分。
mkdir -p "${LOG_DIR}" || {
    echo "[!] 无法创建日志目录 ${LOG_DIR}" >&2
    exit 1
}

# OCR 批次二十九：单实例守卫——cron 每分钟一跑，ssh 挂住（远端 grep 卡死、
# 登录 shell 阻塞）时 wait 无限阻塞，下一个 cron 实例会并行扫描并写同一
# LOG_FILE（重复告警、日志交错）。flock -n 抢不到锁即跳过本轮。
exec 9> "${LOG_DIR}/.nginx_max.lock"
if ! flock -n 9; then
    echo "[!] 上一轮 nginx_max 检测仍在运行，本轮跳过（锁: ${LOG_DIR}/.nginx_max.lock）" >&2
    exit 0
fi

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/xhm_nginx_XXXXXX")" || exit 1
trap 'rm -rf "${WORK_DIR}"' EXIT

timestamp() {
    date '+%Y-%m-%d %H:%M:%S'
}

log() {
    echo "[$(timestamp)] $*" >> "${LOG_FILE}"
}

# 上一分钟时间戳关键字，例如 2026-11-15T17:39
# 依赖 nginx log_format 使用 $time_iso8601（形如 2026-11-15T17:39:12+08:00）
get_prev_minute_keyword() {
    date -d '1 minute ago' '+%Y-%m-%dT%H:%M'
}

# OCR 批次二十九（性能备注，未改行为）：当前每分钟对 6 台主机各自全文件
# grep access.log（日志达 GB 级时 I/O 与 6 路并发 ssh 可能超过 1 分钟 cron
# 周期）。若需优化，可在不改告警语义的前提下改为 tail -n N（N 远大于峰值
# 每分钟请求数）或按主机记录字节偏移量增量读取——两种方案都会缩小匹配
# 窗口，存在漏统计风险，实施前需确认峰值/分钟上限，故此处仅留建议。

# 通过 sendsms 发送告警
# message 会嵌进远端单引号字符串，先剔掉单引号与换行，避免提前闭合引号
send_alert() {
    local message="${1//\'/}"
    message="${message//$'\n'/ }"
    # -q 不应替代 BatchMode：无 tty 环境下 host key 确认会挂住整个 cron
    # OCR 批次二十九：StrictHostKeyChecking 同主通道改为 accept-new（原 no）
    # shellcheck disable=SC2086
    if ssh -q -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new -o BatchMode=yes \
        ${ALERT_HOST} \
        ". ~/.profile;perl /projects/tools/execute/sendsms '${message}' hsh 10086123"; then
        log "INFO: 告警发送成功"
    else
        log "ERROR: 告警发送失败"
    fi
}

# 获取单台主机上一分钟的请求量
# 评审：原实现远程命令里 2>/dev/null 吞掉了 grep 的退出状态——LOG_PATH 写错
# 或不可读时 grep 退出 2、什么都不输出，wc -l 回 0，照样通过 ^[0-9]+$ 校验，
# 该主机被记成「成功采集 0 请求」，峰值告警永远不触发。
# 改用 grep -c 直接输出计数，退出码语义天然是 0=有匹配、1=无匹配（记 0）、
# >=2=真实失败（本地输出置空，由调用方按采集失败处理）。
# 注意不能用 `grep | wc -l` 管道——$? 取的是 wc 的退出码，grep 的 2 会被吞掉。
get_minute_count() {
    local host="$1"
    local keyword="$2"
    # shellcheck disable=SC2086
    ssh ${SSH_OPTS} "${SSH_USER}@${host}" \
        "n=\$(grep -c '${keyword}' ${LOG_PATH} 2>/dev/null); rc=\$?;
     if [ \"\$rc\" -ge 2 ]; then exit \$rc; fi;
     printf '%s\n' \"\${n:-0}\"" 2> /dev/null
}

# ==================== 主逻辑 ====================
prev_keyword="$(get_prev_minute_keyword)"

log "INFO: ========== 开始检测 =========="
log "INFO: 监控时间段: ${prev_keyword}"

# 6 台并发采集：串行时一轮要等 6 次 ssh 往返再加 6 次 grep，跑满一分钟周期
# 就会和下一轮 cron 重叠（同一分钟内两个实例同时告警）
for host in "${HOSTS[@]}"; do
    (
        get_minute_count "${host}" "${prev_keyword}" \
            > "${WORK_DIR}/${host}.out" 2> "${WORK_DIR}/${host}.err"
    ) &
done
wait

total_count=0
detail=""
host_ok=0
host_fail=0

for host in "${HOSTS[@]}"; do
    count="$(tr -d '[:space:]' < "${WORK_DIR}/${host}.out" 2> /dev/null || true)"

    if [[ -z "${count}" || ! "${count}" =~ ^[0-9]+$ ]]; then
        log "WARN: ${host} 获取行数失败，跳过"
        host_fail=$((host_fail + 1))
        detail+="${host}:获取失败; "
        continue
    fi

    total_count=$((total_count + count))
    host_ok=$((host_ok + 1))
    detail+="${host}:${count}; "

    log "INFO: ${host} ${prev_keyword} 请求数=${count}"
done

# OCR 批次二十八：detail（逐主机计数/失败标记）原先只累积从不消费，属死代码；
# 追加到汇总日志行——运维定位是哪台机器造成峰值/哪台采集失败时无需翻上方逐行日志
log "INFO: 汇总: 总请求数=${total_count}, 阈值=${THRESHOLD}, 成功=${host_ok}台, 失败=${host_fail}台, 明细: ${detail}"

# OCR 批次二十四：聚合守卫。若所有主机采集失败（ssh 断网 / 密钥失效 /
# LOG_PATH 全部写错），total_count 停在 0，走「正常」分支——监控盲区
# 与「无流量」无法区分，全量失联时面板依旧绿灯。全失败必须告警。
if ((host_ok == 0)); then
    now=$(timestamp)
    blind_msg="和商汇Nginx请求量采集全失败告警 时间:${now} 失败主机数:${host_fail}/${#HOSTS[@]} 周期:${prev_keyword}"
    log "ERROR: 所有主机采集失败（${host_fail}/${#HOSTS[@]}），监控盲区，强制告警"
    send_alert "${blind_msg}"
    log "INFO: ========== 检测结束（采集全失败） =========="
    exit 1
fi

if ((total_count > THRESHOLD)); then
    now=$(timestamp)
    alert_msg="和商汇Nginx请求量峰值告警 时间:${now} 汇总请求量:${total_count} 阈值:${THRESHOLD}"

    send_alert "${alert_msg}"
    log "WARN: 触发告警! 总请求量=${total_count} > 阈值=${THRESHOLD}"
else
    log "INFO: 正常，总请求量=${total_count} <= 阈值=${THRESHOLD}"
fi

log "INFO: ========== 检测结束 =========="
