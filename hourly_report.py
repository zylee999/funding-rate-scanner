#!/usr/bin/env python3
"""Hourly funding rate analysis with chart-based trade recommendations."""
import json, sys, time
from datetime import datetime, timezone
sys.path.insert(0, '.')

import requests

URL = "http://localhost:8080/api/latest"
KLINES_4H = "https://fapi.binance.com/fapi/v1/klines?interval=4h&limit=12"
KLINES_1H = "https://fapi.binance.com/fapi/v1/klines?interval=1h&limit=12"
TICKER = "https://fapi.binance.com/fapi/v1/ticker/24hr"

def fmt_mc(v):
    if not v or v <= 0: return 'N/A'
    if v >= 1e9: return f'${v/1e9:.2f}B'
    if v >= 1e6: return f'${v/1e6:.2f}M'
    return f'${v/1e3:.1f}K'

def get_scanner_data():
    return requests.get(URL, timeout=10).json()['data']

def _get_json(url, retries=2):
    for attempt in range(retries):
        try:
            r = requests.get(url, timeout=8)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        if attempt < retries - 1:
            time.sleep(1)
    raise RuntimeError(f"Binance API request failed: {url}")

def get_klines(symbol):
    return _get_json(f"{KLINES_4H}&symbol={symbol}"), _get_json(f"{KLINES_1H}&symbol={symbol}")

def get_ticker(symbol):
    return _get_json(f"{TICKER}?symbol={symbol}")

def analyze_chart(symbol, c):
    """Deep chart analysis → directional bias, entry, stop, target."""
    try:
        k4, k1 = get_klines(symbol)
        tick = get_ticker(symbol)
    except:
        return None

    price = float(tick['lastPrice'])
    high24 = float(tick['highPrice'])
    low24 = float(tick['lowPrice'])

    # Calculate key levels from 4h candles
    highs_4h = [float(k[2]) for k in k4[-8:]]
    lows_4h = [float(k[3]) for k in k4[-8:]]
    closes_4h = [float(k[4]) for k in k4[-8:]]
    volumes_4h = [float(k[5]) for k in k4[-8:]]

    # Resistance = recent swing high, Support = recent swing low
    resistance = max(highs_4h[-6:])
    support = min(lows_4h[-6:])
    avg_vol = sum(volumes_4h) / len(volumes_4h) if volumes_4h else 1
    last_vol = volumes_4h[-1] if volumes_4h else 0
    vol_ratio = last_vol / avg_vol if avg_vol > 0 else 1

    # Trend: compare recent closes
    recent_trend = closes_4h[-1] - closes_4h[-4] if len(closes_4h) >= 4 else 0
    trend_pct = (recent_trend / closes_4h[-4] * 100) if closes_4h[-4] > 0 else 0

    # 1h momentum
    closes_1h = [float(k[4]) for k in k1[-6:]]
    volumes_1h = [float(k[5]) for k in k1[-6:]]
    recent_1h_trend = closes_1h[-1] - closes_1h[-3] if len(closes_1h) >= 3 else 0

    # Determine setup
    direction = None
    entry = None
    stop = None
    target = None
    reasoning = []

    oi_mc = c['oi_mc_pct']
    ls = c.get('ls_ratio') or 1.0
    funding = c['funding_rate']
    chg24 = c['price_change_pct']

    # Check if it's in a squeeze already
    if abs(chg24) > 50:
        reasoning.append(f"24h 已涨{chg24:.0f}%，主升浪大概率已走完")
        if trend_pct > 0 and vol_ratio < 0.5:
            reasoning.append("高位缩量，动能衰竭，不建议追")
        direction = "观望"
        entry = "—"
        stop = "—"
        target = "—"
    elif abs(chg24) > 30 and vol_ratio < 0.7:
        reasoning.append(f"已涨{chg24:.0f}%且缩量，回调风险大于继续上行")
        direction = "观望"
        entry = "—"
        stop = "—"
        target = "—"

    # Range compression setup (tight consolidation)
    elif (resistance - support) / support < 0.08 and vol_ratio < 0.5:
        reasoning.append(f"极窄区间 {support:.6f}-{resistance:.6f} 压缩，变盘在即")
        if ls > 4:
            direction = "做多"
            entry = f"${support:.6f}-${price:.6f}"
            stop = f"${support*0.97:.6f}（跌破区间下沿）"
            target = f"${resistance*1.15:.6f}"
            reasoning.append(f"L/S={ls:.1f}多头极度拥挤，突破方向偏上")
        elif ls < 0.5:
            direction = "做空"
            entry = f"${price:.6f}-${resistance:.6f}"
            stop = f"${resistance*1.03:.6f}（突破区间上沿）"
            target = f"${support*0.85:.6f}"
            reasoning.append(f"L/S={ls:.2f}空头拥挤，下破概率大")
        elif funding < -0.005:
            direction = "做多"
            entry = f"${support:.6f}-${price:.6f}"
            stop = f"${support*0.97:.6f}"
            target = f"${resistance*1.12:.6f}"
            reasoning.append(f"费率{funding*100:.2f}%，做多可吃高额资金费")
        else:
            direction = "做多"
            entry = f"${support:.6f}-${price:.6f}"
            stop = f"${support*0.97:.6f}"
            target = f"${resistance*1.10:.6f}"
            reasoning.append("窄幅压缩，方向偏上突破")

    # Uptrend pullback
    elif trend_pct > 5 and recent_1h_trend < 0 and price > support * 1.02:
        reasoning.append(f"上升趋势(+{trend_pct:.0f}%)中回踩，1h反弹确认后入场")
        direction = "做多"
        entry = f"${price:.6f}（回踩确认后）"
        stop = f"${support*0.98:.6f}"
        target = f"${resistance*1.05:.6f}（前高上方）"
        if funding < -0.001:
            reasoning.append(f"费率{funding*100:.2f}%做多额外吃费率")

    # Downtrend with high OI (potential long squeeze)
    elif trend_pct < -5 and oi_mc > 1000:
        reasoning.append(f"下降趋势({trend_pct:.0f}%)+OI/MC={oi_mc:.0f}%，多头踩踏风险高")
        direction = "做空"
        entry = f"${price:.6f}-${resistance:.6f}（反弹到阻力位）"
        stop = f"${resistance*1.03:.6f}"
        target = f"${support*0.92:.6f}"

    # Default: mild bullish bias if L/S skewed long
    else:
        if oi_mc > 2000:
            reasoning.append(f"OI/MC={oi_mc:.0f}%，杠杆极高，方向敏感")
        if ls > 3:
            direction = "做多"
            entry = f"${support:.6f}-${price:.6f}（区间下沿）"
            stop = f"${support*0.97:.6f}"
            target = f"${resistance*1.08:.6f}"
            reasoning.append(f"L/S={ls:.1f}，多头拥挤→偏多")
        elif ls < 0.7:
            direction = "做空"
            entry = f"${price:.6f}-${resistance:.6f}"
            stop = f"${resistance*1.03:.6f}"
            target = f"${support*0.92:.6f}"
            reasoning.append(f"L/S={ls:.2f}，空头拥挤→偏空")
        elif funding < -0.003:
            direction = "做多"
            entry = f"${support:.6f}-${price:.6f}"
            stop = f"${support*0.97:.6f}"
            target = f"${resistance*1.06:.6f}"
            reasoning.append(f"费率{funding*100:.2f}%→做多吃费率")
        else:
            direction = "观望"
            entry = f"突破 ${resistance:.6f} 追多 / 跌破 ${support:.6f} 追空"
            stop = "—"
            target = "—"
            reasoning.append("方向不明确，等价格突破给出信号")

    return {
        'price': price, 'high24': high24, 'low24': low24,
        'resistance': resistance, 'support': support,
        'vol_ratio': vol_ratio, 'trend_pct': trend_pct,
        'direction': direction, 'entry': entry, 'stop': stop, 'target': target,
        'reasoning': reasoning
    }


def fallback_plan(c):
    """Minimal plan from scanner snapshot when live chart data is unavailable."""
    price = float(c.get('mark_price') or 0)
    funding = c.get('funding_rate') or 0
    ls = c.get('ls_ratio') or 1.0
    chg = c.get('price_change_pct') or 0
    reasoning = ["Binance 实时K线暂时不可用，以下按扫描器快照给出参考计划"]

    if price <= 0:
        direction, entry, stop, target = "观望", "等待K线恢复", "—", "—"
        reasoning.append("无有效标记价格，暂不给出具体入场/止损")
    elif abs(chg) > 30:
        direction, entry, stop, target = "观望", "等待回踩或突破确认", "—", "—"
        reasoning.append(f"24h 波动 {chg:+.1f}%，避免追高/追空")
    elif funding < -0.005:
        direction, entry, stop, target = "做多", f"${price:.6f}", f"${price*0.97:.6f}", f"${price*1.08:.6f}"
        reasoning.append(f"负费率 {funding*100:.2f}%，做多可吃资金费")
    elif ls > 3:
        direction, entry, stop, target = "做多", f"${price:.6f}", f"${price*0.97:.6f}", f"${price*1.08:.6f}"
        reasoning.append(f"L/S={ls:.1f}，多头拥挤，短周期偏多")
    elif ls < 0.7:
        direction, entry, stop, target = "做空", f"${price:.6f}", f"${price*1.03:.6f}", f"${price*0.92:.6f}"
        reasoning.append(f"L/S={ls:.2f}，空头拥挤，偏空")
    else:
        direction, entry, stop, target = "观望", "等待突破确认", "—", "—"
        reasoning.append("方向暂不明确，等K线恢复后补充确认")

    return {
        'price': price, 'direction': direction, 'entry': entry,
        'stop': stop, 'target': target, 'reasoning': reasoning
    }


def refresh_scanner():
    """Run a fresh scan if data is older than 30 min."""
    import subprocess, os as _os
    worker = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "scan_worker.py")
    cache = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "scan_result.json")
    # Skip if cache is fresh (< 30 min)
    try:
        if _os.path.exists(cache):
            age = time.time() - _os.path.getmtime(cache)
            if age < 1800:
                return True
    except:
        pass
    try:
        result = subprocess.run([sys.executable, worker],
            capture_output=True, text=True, timeout=180,
            cwd=_os.path.dirname(_os.path.abspath(__file__)))
        data = json.loads(result.stdout)
        if isinstance(data, list):
            with open(cache, "w") as f:
                json.dump(data, f)
            return True
    except Exception as e:
        sys.stderr.write(f"Scan refresh error: {e}\n")
    return False


def format_report():
    refresh_scanner()
    data = get_scanner_data()
    now = datetime.now().strftime("%Y-%m-%d %H:%M")

    lines = []
    lines.append(f"📊 资金费率扫描报告 — {now}")
    lines.append("=" * 60)
    lines.append("")

    # Top 10 overview table
    lines.append("📋 Top 10 综合评分")
    lines.append("-" * 60)
    lines.append(f"{'#':<3} {'币种':<14} {'评分':<5} {'费率':<9} {'年化':<8} {'OI/MC':<7} {'L/S':<5} {'24h':<6} {'距结算':<6}")
    for i, c in enumerate(data[:10]):
        lines.append(f"{i+1:<3} {c['symbol']:<14} {c['score']:<5} {c['funding_rate_pct']:+7.2f}% {c['apr']:+7.1f}% {c['oi_mc_pct']:5.0f}% {str(c.get('ls_ratio','-')):<5} {c['price_change_pct']:+5.1f}% {c['countdown']:<6}")

    lines.append("")
    lines.append("🔍 深度分析 & 交易计划")
    lines.append("=" * 60)

    medals = ['🥇', '🥈', '🥉']
    analyzed = 0
    for i, c in enumerate(data):
        if analyzed >= 3:
            break
        ch = analyze_chart(c['symbol'], c)
        if ch is None:
            ch = fallback_plan(c)
        analyzed += 1
        idx = analyzed - 1

        lines.append(f"\n{medals[idx]} {c['symbol']} — {ch['direction']}")
        lines.append(f"评分: {c['score']}  L/S: {c.get('ls_ratio','N/A')}  OI/MC: {c['oi_mc_pct']:.0f}%  MC: {fmt_mc(c['market_cap'])}  当前: ${ch['price']:.6f}")
        lines.append("")

        for r in ch['reasoning']:
            lines.append(f"  {r}")

        lines.append("")
        lines.append(f"  要素    判断")
        lines.append(f"  方向    {ch['direction']}")
        lines.append(f"  入场    {ch['entry']}")
        lines.append(f"  止损    {ch['stop']}")
        lines.append(f"  目标    {ch['target']}")

    lines.append("")
    lines.append("📈 24h 统计")
    lines.append("-" * 60)
    neg = sum(1 for c in data if c['funding_rate'] < 0)
    pos = sum(1 for c in data if c['funding_rate'] > 0)
    extreme = sum(1 for c in data if abs(c['funding_rate']) >= 0.01)
    high_oi = sum(1 for c in data if c['oi_mc_pct'] > 500)
    lines.append(f"扫描总数: {len(data)} | 负费率: {neg} | 正费率: {pos} | 极端费率(≥1%): {extreme} | 高杠杆(>500%): {high_oi}")

    lines.append("")
    lines.append("---")
    lines.append("本报告由 Codex 自动生成，每小时一次。仅供参考，不构成投资建议。")

    return "\n".join(lines)


if __name__ == "__main__":
    print(format_report())
