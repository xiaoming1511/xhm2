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
# OCR 批次二十九：改为临时文件聚合、成功后才原子替换——原实现先 `>` 截断
# 目标文件，中途失败（全缺/ cat 中断）会毁掉上一周的聚合结果，留下空/半截
# 文件；两个并发实例（cron + 手工）也会互相覆盖同一路径。
tmp_file="$(mktemp "${output_file}.XXXXXX")"
trap 'rm -f "${tmp_file}"' EXIT
# 截断/创建临时文件：裸 `> file` 会触发 shellcheck SC2188（重定向没有命令，
# 写法可疑），加 `:` no-op 命令后行为完全一致（mktemp 已建空文件，这里只是
# 显式清空），同时让 `shellcheck -S warning` 门禁保持 0 告警。
: > "${tmp_file}"

missing=0
empty_days=0
for i in {0..6}; do
    target_date=$(date -d "${start_date} +${i} days" +"%Y%m%d")
    file_path="${BASE_DIR}/${target_date}/gaopin${target_date}.txt"

    # OCR 批次二十九：存在但为空的文件按缺失计——原实现只查 -f，空文件
    # 照样「通过」检查，一周全空也照样上传，正是头部注释声称要防的场景。
    # 逐天拼接后补一个换行，避免前一天的文件没有结尾换行时记录粘连。
    if [ -s "${file_path}" ]; then
        echo "Appending ${file_path}"
        cat "${file_path}" >> "${tmp_file}"
        echo >> "${tmp_file}"
    else
        if [ -f "${file_path}" ]; then
            echo "Warning: ${file_path} 存在但为空，按缺失计。" >&2
            empty_days=$((empty_days + 1))
        else
            echo "Warning: ${file_path} not found, skipping." >&2
        fi
        missing=$((missing + 1))
    fi
done

# 全缺时上传空文件等于给下游一个"本周无异常"的假信号
if [ ! -s "${tmp_file}" ]; then
    echo "[!] 聚合结果为空（缺 ${missing} 天源文件，其中 ${empty_days} 天文件存在但为空），中止上传。" >&2
    exit 1
fi

if [ "${missing}" -gt 0 ]; then
    echo "[!] 警告：缺 ${missing} 天源文件（其中 ${empty_days} 天为空文件），本次仅汇总实际存在的天数。" >&2
fi

# 聚合成功后才替换正式文件，随后再上传（本地消费方永远看不到半截文件）
mv -f "${tmp_file}" "${output_file}"
trap - EXIT

# 上传目标（用户@主机:路径）支持环境变量覆盖，默认值与原硬编码一致：
# xhm / xhm2 等多套部署各自 export XHM_FTP_TARGET 即可，无需改脚本。
# OCR 批次二十八：BatchMode=yes 并不会绕过主机密钥校验——首次连接前需
# 预先写入 known_hosts（scp 会以 "Host key verification failed" 失败而非挂起）；
# BatchMode 的作用是 cron 无 tty 时不卡在交互式确认。
FTP_TARGET="${XHM_FTP_TARGET:-ftpuser@10.252.186.191:/hsh/hzx/JH_zb}"
scp -o BatchMode=yes -o ConnectTimeout=10 "${output_file}" "${FTP_TARGET}"

echo "已上传: ${output_file}"
