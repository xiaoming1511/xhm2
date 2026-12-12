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

# OCR：OUTPUT_FILE 以单引号字面量拼进 INTO OUTFILE '...'。
#   - 单引号直接破坏字面量边界（等价注入）；
#   - 反斜杠在 ClickHouse 字符串字面量里是转义符，`\'` 会吃掉收尾引号，
#     同样能改变字面量边界；
#   - 换行/回车等控制字符会截断语句，也不能进入 SQL 文本。
# 三类字符一律拒绝；合法路径（字母/数字/下划线/连字符/点/斜杠）不受影响。
case "${OUTPUT_FILE}" in
    *"'"*)
        echo "[!] XHM_CH_OUTPUT 含非法字符（单引号）: ${OUTPUT_FILE}" >&2
        exit 2
        ;;
    *"\\"*)
        echo "[!] XHM_CH_OUTPUT 含非法字符（反斜杠）: ${OUTPUT_FILE}" >&2
        exit 2
        ;;
    *[[:cntrl:]]*)
        echo "[!] XHM_CH_OUTPUT 含控制字符（换行/回车等），已拒绝" >&2
        exit 2
        ;;
esac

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
    -- 口径说明（OCR 批次三十一·业务确认定稿）：success_count 的码值集合是
    -- fail_count 的超集（多 '0'），即「业务侧已返回应答」；chenggonglv =
    -- (total - sysfail)/total 是「系统成功率」（只排除系统级失败，业务失败码
    -- 1/2/100/... 计入分子）。用户已确认这就是期望语义，第二条 SQL
    -- （hsh_ato_log 维度）已按同一公式统一，列名与列序不变。
    -- OCR 批次二十八（仅备注，不改口径）：success/fail/sysfail 三个 countIf 的
    -- ret_code 码值集合在一条 SQL 里重复出现三次，后续增删码值时极易漏改导致
    -- 统计口径互相矛盾；如需消除重复（CTE/标记列方案）另行修改。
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
    -- 与第一条 SQL 对齐：完整的上一个 5 分钟桶 + INTERVAL 5 MINUTE（桶结束时间）。
    -- 评审：原实现用滚动窗口 now()-5min（含当前未走完的桶）且 time_bucket_end
    -- 是桶开始时间，同一列混两种语义、两来源数据窗口不对齐，下游按时间/能力码
    -- 聚合或对比成功率会出错。
    toStartOfFiveMinute(start_time) + INTERVAL 5 MINUTE AS time_bucket_end,
    api AS capability_code,
    count(*) AS total_count,
    -- OCR 批次三十一（业务确认）：与第一条 SQL 统一口径为「系统成功率」——
    -- success = 业务侧已返回应答（total - 系统级失败），业务失败（非 200
    -- 且非 5xx，如 4xx 业务拒绝）计入分子；sysfail 仅含 5xx 与空值。
    -- 与第一条 SQL（ret_code 维度）公式完全对齐：
    --   chenggonglv = (total - sysfail) / total
    countIf(http_status IS NOT NULL AND (http_status < 500 OR http_status >= 600)) AS success_count,
    round((count(*) - countIf((http_status >= 500 AND http_status < 600) OR http_status IS NULL)) * 1.0 / nullIf(count(*), 0), 4) AS chenggonglv,
    countIf(http_status != 200 AND (http_status < 500 OR http_status >= 600)) AS fail_count,
    countIf((http_status >= 500 AND http_status < 600) OR http_status IS NULL) AS sysfail_count
FROM hsh_ato_log_distributed
WHERE
    api IN ('face_match_b64', 'ocr_idcard_b64')
    AND start_time >= toStartOfFiveMinute(now()) - INTERVAL 5 MINUTE
    AND start_time < toStartOfFiveMinute(now())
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
    # bak 保留策略：本脚本按 5 分钟粒度运行时每天新增约 288 份全量 CSV 副本，
    # 不清理会持续占用磁盘直至写满。保留最近 7 天，只删本脚本生成的
    # temp_*.csv（-maxdepth 1 防止误删子目录）；删除失败不阻断本轮备份。
    bak_dir="${XHM_ROOT}/dpzs_data/bak"
    mkdir -p "${bak_dir}" || exit 1
    find "${bak_dir}" -maxdepth 1 -type f -name 'temp_*.csv' -mtime +7 -delete || true
    cp -f "${OUTPUT_FILE}" "${bak_dir}/temp_$(date +%Y%m%d_%H%M%S).csv" || exit 1
fi
