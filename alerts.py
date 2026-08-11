#!/usr/bin/env python3
"""
Telegram alert system for extreme funding rate events.
Configure via .env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
"""
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import requests

WORKDIR = Path(__file__).parent
STATE_FILE = WORKDIR / "alert_state.json"
SCAN_FILE = WORKDIR / "scan_result.json"


def _load_env():
    """Load .env from project root."""
    env_file = WORKDIR / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


_load_env()

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# ── Thresholds ──────────────────────────────────────────────
THRESHOLDS = {
    "funding_rate_abs": 0.005,   # |rate| >= 0.5%
    "oi_mc_ratio": 1.0,           # OI/MC >= 100%
    "score": 60,                  # composite score >= 60
    "apr_abs": 100,               # |APR| >= 100%
    "max_per_scan": 10,           # max alerts per scan
}


def _send_telegram(message: str) -> bool:
    """Send a message via Telegram Bot API. Returns True on success."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[alerts] Telegram not configured — skipping", file=sys.stderr)
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(url, json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message,
            "parse_mode": "HTML",
        }, timeout=10)
        if resp.status_code == 200:
            return True
        print(f"[alerts] Telegram send failed: {resp.status_code} {resp.text}", file=sys.stderr)
        return False
    except Exception as e:
        print(f"[alerts] Telegram error: {e}", file=sys.stderr)
        return False


def load_state() -> dict:
    """Load alert state to avoid repeated alerts for the same coin."""
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {"last_alerts": {}, "alerted_symbols": {}}


def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state, indent=2))


def format_coin(coin: dict) -> str:
    """Format a coin for Telegram alert."""
    sym = coin["symbol"]
    rate = coin.get("funding_rate_pct", 0)
    apr = coin.get("apr", 0)
    oi_mc = coin.get("oi_mc_pct", 0)
    score = coin.get("score", 0)
    ls = coin.get("ls_ratio") or 0
    chg = coin.get("price_change_pct", 0)
    cd = coin.get("countdown", "--")

    return (
        f"<b>{sym}</b>  Score: {score:.0f}\n"
        f"  费率: {rate:+.4f}%  |  APR: {apr:+.0f}%\n"
        f"  OI/MC: {oi_mc:.1f}%  |  L/S: {ls:.2f}\n"
        f"  24h: {chg:+.1f}%  |  距结算: {cd}"
    )


def check_and_alert(data: list[dict], cooldown_minutes: int = 30) -> list[str]:
    """Check scan results against thresholds and send Telegram alerts.
    
    Returns list of alerted symbols.
    """
    if not data:
        return []

    state = load_state()
    now = datetime.now(timezone.utc)
    alerted = []

    candidates = []
    for coin in data:
        rate_abs = abs(coin.get("funding_rate", 0))
        oi_mc = coin.get("oi_mc_ratio", 0)
        score = coin.get("score", 0)
        apr_abs = abs(coin.get("apr", 0) or 0)

        if (rate_abs >= THRESHOLDS["funding_rate_abs"]
                or oi_mc >= THRESHOLDS["oi_mc_ratio"]
                or score >= THRESHOLDS["score"]):
            candidates.append((max(score, rate_abs * 100), coin))

    # Sort by urgency, take top N
    candidates.sort(key=lambda x: x[0], reverse=True)
    candidates = candidates[:THRESHOLDS["max_per_scan"]]

    messages = []
    for _, coin in candidates:
        sym = coin["symbol"]
        last_alert = state["alerted_symbols"].get(sym, 0)
        elapsed = (now.timestamp() - last_alert) / 60 if last_alert else 999

        if elapsed < cooldown_minutes:
            continue  # still in cooldown

        messages.append(format_coin(coin))
        state["alerted_symbols"][sym] = now.timestamp()
        alerted.append(sym)

    if messages:
        header = f"⚡ <b>资金费率警报</b> — {now.strftime('%H:%M')}\n"
        footer = f"\n📊 共 {len(data)} 个交易对已扫描"
        
        # Telegram max message is 4096 chars; split if needed
        body = "\n\n".join(messages)
        full = header + body + footer
        
        if len(full) > 4000:
            # Split into chunks
            for i in range(0, len(messages), 5):
                chunk = "\n\n".join(messages[i:i+5])
                chunk_msg = header + chunk + footer
                _send_telegram(chunk_msg)
        else:
            _send_telegram(full)

        state["last_alerts"] = {"time": now.isoformat(), "count": len(alerted)}
        save_state(state)

    return alerted


# ── CLI ────────────────────────────────────────────────────
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Funding rate alert checker")
    parser.add_argument("--test", action="store_true", help="Send a test message")
    parser.add_argument("--check", action="store_true", help="Check latest scan and alert")
    parser.add_argument("--setup", action="store_true", help="Show setup instructions")
    args = parser.parse_args()

    if args.setup:
        print("""
Telegram 告警设置:

1. 在 Telegram 搜索 @BotFather，发送 /newbot 创建机器人
2. 拿到 Bot Token 后，搜索你的机器人并发送任意消息
3. 访问 https://api.telegram.org/bot<TOKEN>/getUpdates 获取 chat_id
4. 在项目根目录的 .env 添加:
   TELEGRAM_BOT_TOKEN=你的token
   TELEGRAM_CHAT_ID=你的chat_id

也可以在 .env.example 查看完整示例。
        """)

    elif args.test:
        if not TELEGRAM_BOT_TOKEN:
            print("请先设置 TELEGRAM_BOT_TOKEN 环境变量或 .env 文件")
            sys.exit(1)
        ok = _send_telegram("✅ <b>Funding Scanner 告警测试</b>\n\n如果你收到这条消息，说明配置正确！")
        print("测试消息已发送" if ok else "发送失败")

    elif args.check:
        if SCAN_FILE.exists():
            raw = json.loads(SCAN_FILE.read_text())
            data = raw if isinstance(raw, list) else raw.get("data", [])
            alerted = check_and_alert(data)
            print(f"已检查 {len(data)} 个交易对，发送了 {len(alerted)} 条告警")
            for s in alerted:
                print(f"  ⚡ {s}")
        else:
            print("scan_result.json 不存在 — 请先运行扫描")
