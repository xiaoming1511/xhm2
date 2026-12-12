#!/bin/bash
# 把前一天的工号日志复制到 FTP 落地目录（供 FTP 服务对外）。
#
# 原实现是一行无检查的 cp：源文件不存在时静默成功退出，
# FTP 目录里继续留着**上一天**的文件，被下游当成当天的数据。
# 现在源文件缺失直接非零退出，cron 会如实报错。

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
XHM_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"
# OCR 批次二十八：默认值保持原样（不破坏既有部署），但未显式配置时必须
# 大声告警——xhm2 等第二套部署忘记设 XHM_FTP_DIR 时，文件会静默落到
# /projects/tools/ftp（甚至凭空 mkdir 出错误目录）而不报错。
if [ -z "${XHM_FTP_DIR:-}" ]; then
    echo "[!] 未设置 XHM_FTP_DIR，使用默认落地目录 /projects/tools/ftp（如为第二套部署请显式配置）" >&2
fi
FTP_DIR="${XHM_FTP_DIR:-/projects/tools/ftp}"

oneDayFile=$(date -d '1 day ago' +"%Y%m%d")
src="${XHM_ROOT}/modules/monitor/gonghao/${oneDayFile}/gaopin${oneDayFile}.txt"

if [ ! -f "${src}" ]; then
    echo "[!] 源文件不存在: ${src}（未生成或已被清理），本次不发布。" >&2
    # OCR 批次二十八：顺带清掉过期文件，避免下游按目录扫描时读到旧数据、
    # 目录无限增长（清理失败不影响本次退出码）。
    find "${FTP_DIR}" -maxdepth 1 -name 'gaopin*.txt' -mtime +7 -delete 2> /dev/null || true
    exit 1
fi

mkdir -p "${FTP_DIR}"
# OCR 批次二十九：先写同目录临时文件再 mv——同文件系统 rename 原子，
# FTP 侧扫描/下载不会拿到半个文件；chmod 644 显式放开读权限，避免
# cron 的 umask（如 077）让 cp 出来的 0600 文件 FTP 守护进程（不同用户）读不到。
tmp="${FTP_DIR}/.gaopin${oneDayFile}.txt.part"
cp -f "${src}" "${tmp}"
chmod 644 "${tmp}" 2> /dev/null || true
mv -f "${tmp}" "${FTP_DIR}/gaopin${oneDayFile}.txt"
echo "已复制: ${src} -> ${FTP_DIR}/"
