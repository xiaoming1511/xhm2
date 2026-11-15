#!/bin/bash
# 把前一天的工号日志复制到 FTP 落地目录（供 FTP 服务对外）。
#
# 原实现是一行无检查的 cp：源文件不存在时静默成功退出，
# FTP 目录里继续留着**上一天**的文件，被下游当成当天的数据。
# 现在源文件缺失直接非零退出，cron 会如实报错。

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
XHM_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
FTP_DIR="${XHM_FTP_DIR:-/projects/tools/ftp}"

oneDayFile=$(date -d '1 day ago' +"%Y%m%d")
src="${XHM_ROOT}/modules/monitor/gonghao/${oneDayFile}/gaopin${oneDayFile}.txt"

if [ ! -f "${src}" ]; then
    echo "[!] 源文件不存在: ${src}（未生成或已被清理），本次不发布。" >&2
    exit 1
fi

mkdir -p "${FTP_DIR}"
cp -f "${src}" "${FTP_DIR}/"
echo "已复制: ${src} -> ${FTP_DIR}/"
