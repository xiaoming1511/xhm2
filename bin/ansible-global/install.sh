#!/usr/bin/env bash
# ============================================================================
# 安装全局 ansible 包装脚本到 ~/bin
#
# 只安装三个 *221 命令，不覆盖系统 /usr/bin/ansible*（旧版 2.5.5 保持原样）。
# 覆盖已存在的同名脚本前会自动备份为 <name>.bak.<时间戳>，便于回滚。
#
# 用法：
#   bash bin/ansible-global/install.sh                  # 装到 ~/bin
#   bash bin/ansible-global/install.sh /usr/local/bin   # 自定义目录（需权限）
# ============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="${1:-$HOME/bin}"
STAMP="$(date +%Y%m%d%H%M%S)"

mkdir -p "$DEST"
# OCR 批次二十九：归一化为绝对路径——相对路径（../bin、./bin）会把文件装到
# 调用方 CWD 附近，而下方 PATH 检查用绝对路径比较，永远匹配不上、误报
# 「不在 PATH 中」。glob 元字符目录名经 pwd 展开后也被中和。
DEST="$(cd "$DEST" && pwd)"

# OCR 批次二十九：目标目录属主/权限校验——装进其他用户可写（或组可写）的
# 目录（如 /tmp）等于允许别人在执行前替换包装脚本；root 执行时是提权向量。
_dest_owner="$(stat -c %u "$DEST" 2> /dev/null || true)"
_dest_perm="$(stat -c %a "$DEST" 2> /dev/null || true)"
if [ -n "$_dest_owner" ] && [ "$_dest_owner" != "$(id -u)" ]; then
    echo "[!] 目标目录 $DEST 属主不是当前用户，拒绝安装（防止包装脚本被替换）" >&2
    exit 1
fi
if [ -n "$_dest_perm" ]; then
    _gw="${_dest_perm: -2:1}"
    _ow="${_dest_perm: -1}"
    case "${_gw}${_ow}" in
        *2* | *3* | *6* | *7*)
            echo "[!] 目标目录 $DEST 对组/其他用户可写（权限 $_dest_perm），拒绝安装" >&2
            exit 1
            ;;
    esac
fi
unset _dest_owner _dest_perm _gw _ow

# OCR 批次二十九：先校验三个源文件都存在再动 $DEST——部分 checkout 下
# 源文件缺失时，原实现 cmp 失败产生无用备份、随后 cp 在 set -e 下中止，
# 留下半套安装与难懂的 "cp: cannot stat" 报错。
for name in ansible221 ansible-playbook221 ansible-inventory221; do
    if [ ! -f "$HERE/$name" ]; then
        echo "[!] 缺少源文件: $HERE/$name（检出不完整？）" >&2
        exit 1
    fi
done

for name in ansible221 ansible-playbook221 ansible-inventory221; do
    if [ -f "$DEST/$name" ] && ! cmp -s "$HERE/$name" "$DEST/$name"; then
        cp -a "$DEST/$name" "$DEST/$name.bak.$STAMP"
        echo "[备份] $DEST/$name -> $DEST/$name.bak.$STAMP"
    fi
    # --remove-destination：目标若是符号链接（~/bin 下 ansible* 包装脚本
    # 常见），默认 cp 会写穿链接覆盖它指向的文件；用该选项始终替换为
    # 常规文件。chmod 同理不再作用于链接目标。
    cp --remove-destination -- "$HERE/$name" "$DEST/$name"
    chmod 755 "$DEST/$name"
    echo "[OK] $DEST/$name"
done

case ":$PATH:" in
    *":$DEST:"*) echo "[OK] $DEST 已在 PATH 中" ;;
    *) echo "[!] $DEST 不在 PATH 中，请在 ~/.bashrc 追加该目录到 PATH" ;;
esac

echo
echo "验证："
echo "  ansible-playbook221 --version | head -2"
echo "  ansible-inventory221 --host jara1"
