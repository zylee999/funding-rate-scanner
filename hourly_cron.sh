#!/bin/bash
# 每小时: 扫描 + 分析 + QQ邮箱推送
# 通过 crontab 运行, 不依赖 Codex
LOG=/tmp/funding_report.log
WORK=/Users/lizhiyuan/Documents/Codex/2026-08-06/https-x-com-0xeggg-status-2085220378671255799/work
SENDER=/Users/lizhiyuan/Documents/ChatGPT/交易脚本/qqmail_sender.py

cd "$WORK"
echo "[$(date '+%Y-%m-%d %H:%M')] 开始扫描..." >> "$LOG"
python3 hourly_report.py > /tmp/report.txt 2>> "$LOG"
if [ $? -ne 0 ]; then
    echo "[$(date '+%Y-%m-%d %H:%M')] 扫描失败, 使用缓存..." >> "$LOG"
    # 缓存兜底: 直接读 scan_result.json 生成简要报告
    python3 -c "
import json
d = json.load(open('scan_result.json'))
lines = ['📊 资金费率扫描报告（缓存数据）— $(date '+%Y-%m-%d %H:%M')']
for i, c in enumerate(d[:10]):
    lines.append(f'{i+1}. {c[\"symbol\"]} score={c[\"score\"]} funding={c[\"funding_rate_pct\"]:+.2f}% L/S={c.get(\"ls_ratio\",\"-\")}')
open('/tmp/report.txt','w').write(chr(10).join(lines))
" 2>> "$LOG"
fi
cat /tmp/report.txt | python3 "$SENDER" "📊 资金费率扫描报告 — $(date '+%m/%d %H:%M')" >> "$LOG" 2>&1
echo "[$(date '+%Y-%m-%d %H:%M')] 发送完成" >> "$LOG"
