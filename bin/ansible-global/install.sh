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
