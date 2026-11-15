#!/bin/bash
# 汇总最近 7 天的高频工号日志并上传 FTP。
#
# 路径按脚本位置派生（<repo>/modules/monitor/gonghao 上三级即仓库根），
# xhm / xhm2 两套部署各写各的目录，不再写死 /projects/xhm。
#
# 原实现的问题：先 `>` 截断目标文件再逐天 cat，7 天源文件全缺时照样上传**空文件**，
# 且 scp 不检查退出码 —— 下游会把空文件/旧文件当成本周结果。现在空文件直接失败。

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
XHM_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
BASE_DIR="${XHM_ROOT}/modules/monitor/gonghao"

# 只在交互登录时 source bashrc：cron 下没有 PS1，且 bashrc 非零返回会打断 -e
if [ -n "${PS1:-}" ] && [ -f "${HOME}/.bashrc" ]; then
    # shellcheck disable=SC1090
    source "${HOME}/.bashrc" || true
fi

start_date=$(date -d "7 days ago" "+%Y%m%d")
end_date=$(date -d "1 day ago" "+%Y%m%d")

echo "Last week: ${start_date} to ${end_date}"

output_file="${BASE_DIR}/gaopin_week.txt"
mkdir -p "${BASE_DIR}"
> "${output_file}"

missing=0
for i in {0..6}; do
    target_date=$(date -d "${start_date} +${i} days" +"%Y%m%d")
    file_path="${BASE_DIR}/${target_date}/gaopin${target_date}.txt"

    if [ -f "${file_path}" ]; then
        echo "Appending ${file_path}"
        cat "${file_path}" >> "${output_file}"
    else
        echo "Warning: ${file_path} not found, skipping." >&2
        missing=$((missing + 1))
    fi
done

# 全缺时上传空文件等于给下游一个"本周无异常"的假信号
if [ ! -s "${output_file}" ]; then
    echo "[!] ${output_file} 为空（缺 ${missing} 天源文件），中止上传。" >&2
    exit 1
fi

if [ "${missing}" -gt 0 ]; then
    echo "[!] 警告：缺 ${missing} 天源文件，本次仅汇总实际存在的天数。" >&2
fi

# 上传目标（用户@主机:路径）支持环境变量覆盖，默认值与原硬编码一致：
# xhm / xhm2 等多套部署各自 export XHM_FTP_TARGET 即可，无需改脚本。
# OCR 批次二十八：BatchMode=yes 并不会绕过主机密钥校验——首次连接前需
# 预先写入 known_hosts（scp 会以 "Host key verification failed" 失败而非挂起）；
# BatchMode 的作用是 cron 无 tty 时不卡在交互式确认。
FTP_TARGET="${XHM_FTP_TARGET:-ftpuser@10.252.186.191:/hsh/hzx/JH_zb}"
scp -o BatchMode=yes -o ConnectTimeout=10 "${output_file}" "${FTP_TARGET}"

echo "已上传: ${output_file}"
