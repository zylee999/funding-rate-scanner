#!/bin/bash
# 一键备份脚本 — 把所有关键数据打包到桌面
# 用法: bash backup.sh
#       BACKUP_DIR=/path/to/dir bash backup.sh    # 自定义目标目录（便于测试）
#
# 2026-09-22 安全加固：
#   1) 备份目录权限收紧为 700（原为 umask 默认 755，同机其他用户可读）
#   2) 复制目录时剔除凭证类文件 —— 原实现 `cp -r work` 会把 work/.env
#      里的真实 BINANCE_API_KEY / API_SECRET 一并备份出去
#   3) 收尾对整棵备份树去掉组/其他访问权限
set -e

DATE=$(date +%Y%m%d_%H%M)
BACKUP_DIR=${BACKUP_DIR:-"$HOME/Desktop/Codex备份_$DATE"}

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

echo "📦 开始备份到 $BACKUP_DIR"
echo ""

# 凭证类文件名（不含路径）：这些文件一律不进入备份
SECRET_NAMES=(-name '.env' -o -name '*.env' -o -name '*.pem' -o -name '*.key' \
              -o -name '*.p12' -o -name 'id_rsa*' -o -name 'id_ed25519*')

# 复制目录树并剔除凭证类文件
backup_tree() {
  local src="$1" dst="$2"
  if [ ! -d "$src" ]; then
    echo "  (跳过：$src 不存在)"
    return 0
  fi
  mkdir -p "$(dirname "$dst")"
  cp -r "$src" "$dst" 2>/dev/null || true
  # 分两段写：先列出、再删除。合成 `-print -exec rm {} +` 在部分 find 实现
  # （如 toybox 0.8.13）下会把匹配项重复打印一遍。
  local found
  found=$(find "$dst" -type f \( "${SECRET_NAMES[@]}" \) -print 2>/dev/null || true)
  if [ -n "$found" ]; then
    echo "  ⚠️  已从备份中剔除凭证文件："
    echo "$found" | sed 's/^/        /'
    find "$dst" -type f \( "${SECRET_NAMES[@]}" \) -exec rm -f {} + 2>/dev/null || true
  fi
}

# 1. 交易脚本 (GitHub 已有副本，再本地备份一份)
echo "[1/3] 备份交易脚本..."
backup_tree ~/Documents/Codex/2026-08-06/https-x-com-0xeggg-status-2085220378671255799/work "$BACKUP_DIR/交易脚本"
backup_tree ~/Documents/ChatGPT/交易脚本 "$BACKUP_DIR/ChatGPT交易脚本"

# 2. Codex 对话记录 (~/.codex)
#    注意：config.toml 与 *.jsonl 本身可能含 API key / OAuth 凭据与对话全文，
#    这里保留（备份的目的就是恢复它们），靠目录 700 + 收尾 go-rwx 保护。
echo "[2/3] 备份 Codex 对话记录..."
mkdir -p "$BACKUP_DIR/codex数据"
chmod 700 "$BACKUP_DIR/codex数据"
cp -r ~/.codex/archived_sessions "$BACKUP_DIR/codex数据/" 2>/dev/null || true
cp -r ~/.codex/automations "$BACKUP_DIR/codex数据/" 2>/dev/null || true
cp -r ~/.codex/config.toml "$BACKUP_DIR/codex数据/" 2>/dev/null || true
# 当前活跃会话
find ~/.codex -maxdepth 2 -name "*.jsonl" -newer ~/.codex/archived_sessions 2>/dev/null | while read f; do
  cp "$f" "$BACKUP_DIR/codex数据/" 2>/dev/null || true
done

# 3. 自动化配置
echo "[3/3] 备份自动化配置..."
cp -r ~/.codex/automations "$BACKUP_DIR/自动化的" 2>/dev/null || true

# 收尾：整棵备份树去掉组/其他访问权限
chmod -R go-rwx "$BACKUP_DIR" 2>/dev/null || true

echo ""
echo "✅ 备份完成！"
echo "📁 位置: $BACKUP_DIR"
echo "🔒 权限: 目录 700 / 已剔除 .env 等凭证文件"
echo ""
echo "恢复方法："
echo "  1. 把 'codex数据' 文件夹内容放回新电脑的 ~/.codex/"
echo "  2. 把 '交易脚本' 文件夹放回 ~/Documents/Codex/ 对应位置"
echo "  3. .env 等凭证文件不在备份内，需另行恢复"
echo "  4. 从 GitHub 拉代码: git clone https://github.com/zylee999/funding-rate-scanner.git"
