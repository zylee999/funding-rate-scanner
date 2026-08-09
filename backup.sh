#!/bin/bash
# 一键备份脚本 — 把所有关键数据打包到桌面
# 用法: bash backup.sh
set -e

DATE=$(date +%Y%m%d_%H%M)
BACKUP_DIR=~/Desktop/Codex备份_$DATE
mkdir -p "$BACKUP_DIR"

echo "📦 开始备份到 $BACKUP_DIR"
echo ""

# 1. 交易脚本 (GitHub 已有副本，再本地备份一份)
echo "[1/3] 备份交易脚本..."
cp -r ~/Documents/Codex/2026-08-06/https-x-com-0xeggg-status-2085220378671255799/work "$BACKUP_DIR/交易脚本" 2>/dev/null || true
cp -r ~/Documents/ChatGPT/交易脚本 "$BACKUP_DIR/ChatGPT交易脚本" 2>/dev/null || true

# 2. Codex 对话记录 (~/.codex)
echo "[2/3] 备份 Codex 对话记录..."
mkdir -p "$BACKUP_DIR/codex数据"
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

echo ""
echo "✅ 备份完成！"
echo "📁 位置: $BACKUP_DIR"
echo ""
echo "恢复方法："
echo "  1. 把 'codex数据' 文件夹内容放回新电脑的 ~/.codex/"
echo "  2. 把 '交易脚本' 文件夹放回 ~/Documents/Codex/ 对应位置"
echo "  3. 从 GitHub 拉代码: git clone https://github.com/zylee999/funding-rate-scanner.git"
