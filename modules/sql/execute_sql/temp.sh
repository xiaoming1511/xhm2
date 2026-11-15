#!/bin/bash
# 抓取近 5 分钟能力调用统计到 CSV。
#
# 凭据不再写死：口令只从环境变量读取（与 execute_sql / ClickHouse 通道口径一致）。
# 运行方式：
#   XHM_CLICKHOUSE_PASSWORD='<口令>' ./temp.sh
# 可选覆盖：XHM_CH_HOST / XHM_CH_PORT / XHM_CH_USER / XHM_CH_OUTPUT
#
# [安全] 历史版本曾把口令明文写在本文件中（提交 22a4976），该口令必须轮换，
# 并用 git filter-repo 清理历史。本文件只保证「工作树与后续提交不再泄露」。
# [安全] 口令只经 CLICKHOUSE_PASSWORD 环境变量传给客户端，不再用 --password
# 命令行参数（同机其他用户的 ps aux 会看到完整 argv）。

set -uo pipefail

# 路径按脚本位置派生：xhm / xhm2 两套部署各写各的目录，不随部署名漂移
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
XHM_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"

CLICKHOUSE_CLIENT="${XHM_CLICKHOUSE_CLIENT:-/home/wasadmin/bin/clickhouse-client}"
CH_HOST="${XHM_CH_HOST:-10.108.240.164}"
CH_PORT="${XHM_CH_PORT:-9000}"
CH_USER="${XHM_CH_USER:-produser}"
OUTPUT_FILE="${XHM_CH_OUTPUT:-${XHM_ROOT}/temp/nk/temp.csv}"
CH_PASSWORD="${XHM_CLICKHOUSE_PASSWORD:-}"

if [ -z "${CH_PASSWORD}" ]; then
    echo "[!] 未设置 XHM_CLICKHOUSE_PASSWORD，拒绝执行（避免空口令误连）。" >&2
    exit 2
fi

mkdir -p "$(dirname "${OUTPUT_FILE}")" || exit 1

# 先写临时文件，两条 SQL 都成功后再原子替换：
# 原实现直接 TRUNCATE 目标文件，第二条失败时下游会读到「只有前半份」的 CSV。
TMP_OUT="${OUTPUT_FILE}.tmp.$$"
trap 'rm -f "${TMP_OUT}"' EXIT

CLICKHOUSE_PASSWORD="${CH_PASSWORD}" "${CLICKHOUSE_CLIENT}" \
  -h "${CH_HOST}" \
  --port "${CH_PORT}" \
  -u "${CH_USER}" \
  --database=nginx_logs \
  --multiquery \
  --query="
SELECT
    toStartOfFiveMinute(start_time) + INTERVAL 5 MINUTE AS time_bucket_end,
    capability_code,
    count(*) AS total_count,
    countIf(ret_code IN ('0', '1','2','100','988001','981053','920120','981004','981020','981063','986000')) AS success_count,
    round((total_count - sysfail_count) * 1.0 / nullIf(total_count, 0), 4) AS chenggonglv,
    countIf(ret_code IN ('1','2','100','988001','981053','920120','981004','981020','981063','986000')) AS fail_count,
    countIf(ret_code NOT IN ('0', '1','2','100','988001','981053','920120','981004','981020','981063','986000') OR ret_code IS NULL) AS sysfail_count
FROM
    abilitytiming_distributed
WHERE
    start_time >= toStartOfFiveMinute(now()) - INTERVAL 5 MINUTE
    AND start_time < toStartOfFiveMinute(now())
    AND capability_code IN ('chinaphonequery', 'queryblacklist', 'queryfraudblack', 'qrycanreservenum', 'qrywhitecardstatus', 'qryimsiinfo', 'issimplepwd', 'personcustinstall', 'custregconfirm', 'odchkorderinfo_echannel', 'mixproductorder_pre', 'odqryorderfee', 'odcommitorder', 'mixodcommitorder', 'QueryChooseNumberColumn', 'QueryGoodsPordInfo', 'QueryChooseNumberOffline', 'ChooseNumberLockNccCRM', 'telnumtmppick', 'realUsrAreaInfo', 'GetPaymentTDCContent', 'kq_createContract')
    AND merchant_id = 'ECOP_ZNZD'
GROUP BY time_bucket_end, capability_code
ORDER BY time_bucket_end DESC
INTO OUTFILE '${TMP_OUT}' TRUNCATE
FORMAT CSVWithNames;
"
rc=$?
if [ "${rc}" -ne 0 ]; then
    echo "$(date '+%Y-%m-%d %H:%M:%S') - SQL 执行失败（rc=${rc}），请检查日志" >&2
    exit 1
fi

CLICKHOUSE_PASSWORD="${CH_PASSWORD}" "${CLICKHOUSE_CLIENT}" \
  -h "${CH_HOST}" \
  --port "${CH_PORT}" \
  -u "${CH_USER}" \
  --database=nginx_logs \
  --multiquery \
  --query="
SELECT
    toStartOfFiveMinute(start_time) AS time_bucket_end,
    api AS capability_code,
    count(*) AS total_count,
    countIf(http_status = 200) AS success_count,
    round(countIf(http_status = 200) / count(*), 2) AS chenggonglv,
    countIf(http_status != 200) AS fail_count,
    countIf(http_status >= 500 AND http_status < 600) AS sysfail_count
FROM hsh_ato_log_distributed
WHERE
    api IN ('face_match_b64', 'ocr_idcard_b64')
    AND start_time > now() - INTERVAL 5 MINUTE
GROUP BY
    capability_code,
    time_bucket_end
ORDER BY
    time_bucket_end,
    capability_code
INTO OUTFILE '${TMP_OUT}' APPEND
FORMAT CSV;
"
rc=$?
if [ "${rc}" -ne 0 ]; then
    echo "$(date '+%Y-%m-%d %H:%M:%S') - 第二条 SQL 执行失败（rc=${rc}），请检查日志" >&2
    exit 1
fi

# 两条 SQL 都成功才落盘：任何一条失败都保留上一轮的完整结果，不留半份 CSV
mv -f "${TMP_OUT}" "${OUTPUT_FILE}" || {
    echo "[!] 结果落盘失败: ${OUTPUT_FILE}" >&2
    exit 1
}
trap - EXIT

echo "$(date '+%Y-%m-%d %H:%M:%S') - SQL 执行完成，结果已写入 ${OUTPUT_FILE}"

if [ -f "${OUTPUT_FILE}" ]; then
    bak_dir="${XHM_ROOT}/dpzs_data/bak"
    mkdir -p "${bak_dir}" || exit 1
    cp -f "${OUTPUT_FILE}" "${bak_dir}/temp_$(date +%Y%m%d_%H%M%S).csv" || exit 1
fi
