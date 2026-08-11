#!/bin/bash
# One-click everything: scan + trade + report
set -e
cd "$(dirname "$0")"

# 1. Ensure server is alive
if ! curl -s --max-time 2 http://localhost:8080/api/latest > /dev/null 2>&1; then
    echo "[run_all] Server down, restarting..."
    python3 server.py &
    sleep 3
fi

# 2. Refresh scanner data (only if cache older than 30 min)
CACHE="scan_result.json"
if [ ! -f "$CACHE" ] || [ $(($(date +%s) - $(stat -f %m "$CACHE" 2>/dev/null || echo 0))) -gt 1800 ]; then
    echo "[run_all] Refreshing scanner..."
    python3 scan_worker.py > "$CACHE" 2>/dev/null
fi

# 3. Generate report
echo "[run_all] Generating report..."
REPORT=$(python3 hourly_report.py 2>/dev/null)

# 4. Run trading bot
echo "[run_all] Running trading bot..."
cd trading_bot && python3 autotrade.py 2>&1
cd ..

# 5. Send email via Apple Mail
osascript -e "
tell application \"Mail\"
    set newMsg to make new outgoing message with properties {subject:\"📊🤖 扫描+交易报告 — $(date '+%Y-%m-%d %H:%M')\", content:\"$REPORT\", visible:false}
    tell newMsg
        make new to recipient at end with properties {address:\"350193902@qq.com\"}
        send
    end tell
end tell
" 2>/dev/null

echo "[run_all] Done"
