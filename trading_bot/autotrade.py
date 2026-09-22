#!/usr/bin/env python3
"""
trading_bot/autotrade.py  — long-only funding scanner execution bot

Rule set:
  - long only, max 4 concurrent positions
  - no daily open-count limit; same symbol can only be opened once per day
  - hard gates: score>=45 or bluechip exemption, |24h change|<=80%,
    MC>=500k, no OI divergence, LS known and <=6, ADX14>=20, price>EMA50(1h)
  - five signal tiers -> three sizing tiers (STRONG/MODERATE/WEAK)
  - SL = max(2*ATR14, 5%), TP = fixed 8% (fixed take-profit since
    2026-09-08; was max(4*ATR14, 8%), trend trailing TP removed)
  - exchange-side SL/TP algo orders with -4130 residual cancel/re-place
"""

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import ccxt
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tv_filter

if __package__:
    from . import mcp_verify
else:
    import mcp_verify


# ── 日切时区 ──────────────────────────────────────────────────────────────────
# 所有「今日」语义（daily_trades / daily_loss / opened_today / closed_today
# 及纸面模式同名字段）统一按 CST(UTC+8) 自然日切分，与用户认知的交易日一致。
# 日志与 trade_log 的时间戳仍保留 UTC（字段名带 utc 后缀，且历史数据均为 UTC，
# 改动会破坏与既有 trade_log / reconcile 的口径一致性）。
CST = timezone(timedelta(hours=8))


def cst_today() -> str:
    """当前 CST 自然日，格式 YYYY-MM-DD。"""
    return datetime.now(CST).strftime("%Y-%m-%d")


def cst_week_start() -> str:
    """当前 CST 自然周的周一日期（YYYY-MM-DD），周区间为周一 00:00 ~ 周日 23:59。"""
    now = datetime.now(CST)
    return (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")


# ── Config ─────────────────────────────────────────────────────────────────────

def _load_env():
    candidates = [
        Path(__file__).parent / ".env",
        Path(__file__).parent.parent / ".env",
    ]
    for p in candidates:
        if p.exists():
            for line in p.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())


_load_env()

API_KEY = os.environ.get("BINANCE_API_KEY", "")
API_SECRET = os.environ.get("BINANCE_API_SECRET", "")

WORKDIR = Path(__file__).parent
STATE_FILE = WORKDIR / "state.json"
SCANNER_URL = "http://localhost:8080/api/latest"

# ── Risk models (daily loss cap only; open-count is not limited) ──────────────

RISK_MODELS = {
    "defensive": {
        "risk_pct": 0.01,
        "daily_loss_cap": 0.02,
        "desc": "1% risk per trade, 2% daily cap",
    },
    "balanced": {
        "risk_pct": 0.02,
        "daily_loss_cap": 0.05,
        "desc": "2% risk per trade, 5% daily cap",
    },
    "aggressive": {
        "risk_pct": 0.03,
        "daily_loss_cap": 0.08,
        "desc": "3% risk per trade, 8% daily cap",
    },
}

# Bot-owned position cap: slots are counted ONLY against positions this bot
# opened itself (a live symbol whose LATEST trade_log entry is an "open").
# Manual/untracked positions never consume bot slots. TOTAL_POSITION_LIMIT is
# the hard ceiling on ALL live exchange positions (bot-owned + manual) — the
# operating split is 4 bot-auto + 4 manual = 8 total.
MAX_POSITIONS = int(os.environ.get("AUTOTRADE_MAX_POSITIONS", "4"))
TOTAL_POSITION_LIMIT = int(os.environ.get("AUTOTRADE_TOTAL_POSITION_LIMIT", "8"))
# An "open" older than this is treated as a DANGLING record, not an owned
# position: reconcile.py backfills closes from the exchange 7-day income
# window, so a live symbol whose latest open is older than 7d was almost
# certainly closed on the exchange long ago without a logged close (and the
# current position, if any, is a manual re-open — e.g. PROMUSDT 08-12 open vs
# the manual 09-04 re-entry). Age guard is aligned with that window.
BOT_OWNERSHIP_MAX_OPEN_AGE_DAYS = int(
    os.environ.get("AUTOTRADE_BOT_OWNERSHIP_MAX_OPEN_AGE_DAYS", "7")
)
MIN_SCORE = 45
MAX_CHG_24H = 80.0
MIN_MC = 500_000
LS_MAX = 6.0

# Reject entry when the scanner data backing a candidate is older than this
# many minutes. The scanner stamps each row with ``scanned_at`` (epoch seconds)
# on every full scan (~15-30 min cycle); a value comfortably above one cycle
# means the scanner is stale/stuck and must not drive a real order.
SCAN_MAX_AGE_MIN = float(os.environ.get("AUTOTRADE_SCAN_MAX_AGE_MIN", "30"))

# After the scanner picks candidates, re-check the finalist against live
# Binance data (MCP first, same-source REST fallback) before opening.
MCP_VERIFY_ENABLED = True
MCP_VERIFY_MAX = 5

# Bluechip (vol>=100M, 0<L/S<4, |funding|<=0.003) no longer waives the score
# gate entirely: it only lowers the crypto floor 45 -> BLUECHIP_MIN_SCORE (35),
# the "bluechip + complete data" slot. 美股 (20) / 商品 (40) class floors are
# unchanged and always bind; a bluechip below its numeric floor is rejected
# (reason bluechip_below_min_score).
BLUECHIP_VOL = 100_000_000
BLUECHIP_LS = 4.0
BLUECHIP_FUNDING = 0.003
BLUECHIP_MIN_SCORE = 35.0

OI_DIVERGENCE = -0.05
ADX_MIN = 20
EMA_TREND_PERIOD = 50
ATR_PERIOD = 14

SL_ATR_MULT = 2.0
SL_MIN = 0.05
# 固定止盈（2026-09-08 起）：止盈统一为固定百分比，不再随 ATR 浮动。
# 原 funding TP = max(4*ATR14, 8%)；trend TP = max(4*ATR14, 8%) + 移动止盈
# （trailing）。现两模式共用 TP_FIXED_PCT，trailing 停用。
# 环境变量 AUTOTRADE_TP_FIXED_PCT 可覆盖（默认 0.08 = 8%）。
TP_FIXED_PCT = float(os.environ.get("AUTOTRADE_TP_FIXED_PCT", "0.08"))
# 止损上限（2026-09-22 加，默认 = TP_FIXED_PCT = 8%）：
#   设计盈亏比 = TP_FIXED_PCT / sl_pct，故 sl_pct 上限取 TP_FIXED_PCT 才能保证
#   「盈亏比 >= 1:1」。此前 sl_pct = max(2*ATR14, 5%) 只有下限、无上限 ——
#   加密不进入 BAND_HALF_BY_CLASS 钳制分支（该表只含美股/商品），于是
#   ATR14 > 4% 的标的会拿到 < 1:1 的负期望结构（ATR=8% -> 8%/16% = 0.50）。
#   另注：-8% 本就被 EMERGENCY_LOSS_PCT 与 monitor 的 -10% 兜住（实测最深亏损
#   -11.25%、0 笔超过 -16%），故本上限主要是把「已在暗中生效的止损」提升为
#   交易所侧 algo 止损 —— 确定性更高，不依赖 bot 进程是否在跑。
#   风险代价：高波动标的的止损会落到 ~1.5*ATR 以内，被噪声扫损的概率上升；
#   美元风险不变（notional*sl_pct = balance*risk_pct 恒定），但名义仓位会变大。
#   环境变量 AUTOTRADE_SL_MAX 可覆盖（下限被 SL_MIN 托住）。
SL_MAX = max(float(os.environ.get("AUTOTRADE_SL_MAX", str(TP_FIXED_PCT))), SL_MIN)
EMERGENCY_LOSS_PCT = 0.08
EXTREME_FUNDING_EXIT = 0.01

# Five signal tiers -> three sizing tiers.
SIGNAL_CONFIG = {
    "STRONG": {"margin_pct": 0.10, "leverage": 10},
    "MODERATE": {"margin_pct": 0.075, "leverage": 8},
    "WEAK": {"margin_pct": 0.05, "leverage": 5},
}

MAX_NOTIONAL_RATIO = 1.0
MAX_LEVERAGE = 20
LIQUIDATION_SAFETY = 0.9

# Trend mode: when BTC/ETH are trending, prefer pullback entries near EMA50
# instead of funding-rate reversal signals.
TREND_MODE_ENABLED = True
TREND_MARKET_SYMBOLS = ("BTCUSDT", "ETHUSDT")
TREND_ADX_MIN = 25.0
TREND_ER_MIN = 0.35
TREND_ENTRY_MAX_ABOVE_EMA = 0.03
TREND_ATR_SL_MULT = 2.0
# 注：TREND_TP_ATR_MULT / TREND_TRAILING_ATR_MULT / TREND_TRAILING_MIN 已于
# 2026-09-08 随固定止盈改造移除（trend TP = funding TP = TP_FIXED_PCT）。

FEES_TAKER = 0.0005
FEES_MAKER = 0.0002


# ── TradFi (美股/商品) class gates ─────────────────────────────────────────────

def _parse_class_set(raw: str) -> set:
    """'美股,商品' -> {'美股', '商品'}"""
    return {p.strip() for p in raw.split(",") if p.strip()}


def _parse_class_map(raw: str, default: dict) -> dict:
    """'美股:20,商品:40' -> {'美股': 20, '商品': 40}; empty -> copy of default."""
    out = {}
    for part in raw.split(","):
        part = part.strip()
        if ":" not in part:
            continue
        k, v = part.split(":", 1)
        k, v = k.strip(), v.strip()
        if not k:
            continue
        try:
            out[k] = int(v) if v.lstrip("-").isdigit() else float(v)
        except ValueError:
            continue
    return out or dict(default)


# Default OFF: with AUTOTRADE_ENABLE_TRADFI=off (the default), non-crypto
# candidates are skipped entirely and the crypto flow stays byte-identical to
# today. Turn on only after paper-mode validation.
AUTOTRADE_ENABLE_TRADFI = (
    os.environ.get("AUTOTRADE_ENABLE_TRADFI", "off").strip().lower() == "on"
)
# 日期门控：TRADFI_ENABLE_DATE 格式 YYYY-MM-DD（本地日期，Asia/Shanghai）。
# 空值 = 不启用日期门控，TradFi 资格仅由 AUTOTRADE_ENABLE_TRADFI 决定。
# 设置后，本地日期 >= TRADFI_ENABLE_DATE 才允许 TradFi 候选进入纸面/开单
# 流程，用于纸面模式从指定日期（如 2026-09-02）的整点才生效；加密路径
# 完全不受影响。
TRADFI_ENABLE_DATE = os.environ.get("TRADFI_ENABLE_DATE", "").strip()


def _tradfi_date_ok() -> bool:
    """日期门控：TRADFI_ENABLE_DATE 为空时始终放行（维持原逻辑）；
    非空时要求本地日期 >= TRADFI_ENABLE_DATE（YYYY-MM-DD 字符串可直接比较）。"""
    if not TRADFI_ENABLE_DATE:
        return True
    return datetime.now().strftime("%Y-%m-%d") >= TRADFI_ENABLE_DATE


# Whitelist of TradFi asset classes that may enter the open flow. Crypto is
# always allowed regardless. Ignored while AUTOTRADE_ENABLE_TRADFI=off.
ASSET_CLASS_ALLOW = _parse_class_set(os.environ.get("ASSET_CLASS_ALLOW", ""))
# Per-class gates; a missing class falls back to the global constant
# (MIN_SCORE=45 / MIN_MC=500k / MAX_LEVERAGE=20 / MAX_POSITIONS=4 / mult=1.0)
# so crypto behaviour never changes. For 商品, MIN_MC_BY_CLASS is judged on the
# OI-notional proxy (the row's market_cap field).
MIN_SCORE_BY_CLASS = _parse_class_map(
    os.environ.get("MIN_SCORE_BY_CLASS", ""), {"美股": 20, "商品": 40}
)
MIN_MC_BY_CLASS = _parse_class_map(
    os.environ.get("MIN_MC_BY_CLASS", ""), {"美股": 500_000, "商品": 500_000}
)
MAX_LEVERAGE_BY_CLASS = _parse_class_map(
    os.environ.get("MAX_LEVERAGE_BY_CLASS", ""), {"美股": 10, "商品": 10}
)
# Per-class slot caps apply to BOT-OWNED positions only — manual/untracked
# positions never consume class slots. Crypto default = the bot cap
# (MAX_POSITIONS); the hard TOTAL_POSITION_LIMIT on ALL live positions still
# applies on top in run() Step 3.
# TradFi per-class caps raised 1 -> 4 (2026-09-22). Rationale: a portfolio-level
# study (skills/tradfi-strategy-audit/scripts/portfolio_test.py) found the 1-slot
# cap to be the single largest drag on risk-adjusted return: Sharpe 0.53 -> 0.82
# and CAGR +5.73% -> +16.68% at 4 slots/class. MAX_POSITIONS=4 still caps TOTAL
# bot slots, so this only removes the extra per-class restriction. Max drawdown
# goes -24.9% -> -41.7%; note drawdown already jumps at 2 slots (-41.0%), so
# 2/3/4 slots are near-identical on drawdown while Sharpe keeps improving.
# Paper slots have no separate global cap, so paper TradFi can now reach
# 4 + 4 = 8 concurrent positions (~ the "4/8" study row, Sharpe 0.73).
MAX_POSITIONS_PER_CLASS = _parse_class_map(
    os.environ.get("MAX_POSITIONS_PER_CLASS", ""),
    {"加密": MAX_POSITIONS, "美股": 4, "商品": 4},
)
RISK_PCT_MULT_BY_CLASS = _parse_class_map(
    os.environ.get("RISK_PCT_MULT_BY_CLASS", ""), {"美股": 0.5, "商品": 1.0}
)
# SL/TP band clamp: Binance PERCENT_PRICE half-width per class (crypto ±5% is
# left untouched). SL/TP stop prices are clamped to band − SL_BAND_MARGIN; an
# SL that gets narrower than TP_ONLY_MIN_SL degrades to TP-only + monitored
# exit (emergency / ATR-TP / extreme-funding still apply).
BAND_HALF_BY_CLASS = {"美股": 0.03, "商品": 0.02}
SL_BAND_MARGIN = 0.005
TP_ONLY_MIN_SL = 0.02

# ── TradFi 退出规则（2026-09-22，阶段1 A 方案）─────────────────────────────────
# 实证依据（详见 skill tradfi-strategy-audit）：
#   纸面 24/24 笔全部由 ``paper score decay`` 平仓、**0 笔触及 SL/TP**；
#   中位持仓仅 **2.0h**，而同一参数需 **26.8h** 才能走完 —— 8045 样本回测：
#   持有 2h 期望 **-0.0963%/笔**，持有 48h 期望 **+0.1219%/笔**
#   ⇒ score decay 退出把正期望截断成了负期望。
#   根因：``scoring.py`` 的 score 是**资金费率套利分**（|funding| 权重 0.40），
#   而 TradFi 的 funding 结构性 ≈0（美股权重已降到 0.15）→ score 与「这笔交易
#   是否在赚钱」无关，用它当退出条件等于随机退出；且入场有 trend 豁免、
#   退出没有（不对称）。
# 处置：TradFi（非加密）不再用 score decay 退出，改为「交易所 SL/TP + 时间上限」。
#   **加密路径零变化** —— 加密 50 笔实盘里只有 22% 走 score 退出、36 笔真的
#   走到了交易所 TP/SL，该机制对加密是有效的，不动它。
TRADFI_CLASSES = {"美股", "商品"}
# 显式开关，默认 off。打开可恢复 TradFi 的 score decay 退出（无需改代码回滚）。
TRADFI_SCORE_EXIT = (
    os.environ.get("AUTOTRADE_TRADFI_SCORE_EXIT", "off").strip().lower() == "on"
)
# 时间上限（小时）：既不触 SL 也不触 TP 时，到点按市价平的兜底。
# 实测 24h 期望 -0.2074% 差于 48h 的 +0.1219% → 取 48，**不要缩短**。
# 0 或负数 = 关闭时间上限。
TRADFI_MAX_HOLD_HOURS = float(
    os.environ.get("AUTOTRADE_TRADFI_MAX_HOLD_HOURS", "48")
)
# Paper mode applies ONLY to TradFi candidates; crypto always takes the real
# order path. Paper open/close state lives in paper_state.json — never in
# state.json's trade_log — so reconcile.py/position_monitor stay untouched.
PAPER_MODE = os.environ.get("PAPER_MODE", "true").strip().lower() == "true"
PAPER_STATE_FILE = WORKDIR / "paper_state.json"

# ── Decision funnel log (batch1) ──────────────────────────────────────────────
# Append-only JSONL: every candidate entering analyze_opportunity (crypto and
# TradFi) is logged with its feature snapshot, per-gate outcomes and the final
# decision. 纯只读旁路：绝不写入 state.json/trade_log，reconcile/position_monitor
# 不受影响。文件超过 DECISION_LOG_MAX_BYTES 时轮转为 ``<file>.1``。
DECISION_LOG_FILE = Path(
    os.environ.get("DECISION_LOG_FILE") or str(WORKDIR / "decision_log.jsonl")
)
DECISION_LOG_MAX_BYTES = 10 * 1024 * 1024


def class_allowed(asset_class: str) -> bool:
    """Crypto is always allowed; TradFi only when enabled, whitelisted and
    (if configured) the local date has reached TRADFI_ENABLE_DATE."""
    if asset_class == "加密":
        return True
    return (
        AUTOTRADE_ENABLE_TRADFI
        and asset_class in ASSET_CLASS_ALLOW
        and _tradfi_date_ok()
    )


def should_go_paper(coin_or_opp: dict) -> bool:
    """PAPER_MODE affects only TradFi candidates; crypto always goes real."""
    cls = coin_or_opp.get("asset_class") or "加密"
    return PAPER_MODE and cls != "加密" and class_allowed(cls)


# ── Exchange singleton ─────────────────────────────────────────────────────────

_exchange: Optional[ccxt.Exchange] = None


def get_exchange() -> ccxt.Exchange:
    global _exchange
    if _exchange is None:
        _exchange = ccxt.binance({
            "apiKey": API_KEY,
            "secret": API_SECRET,
            "options": {"defaultType": "future"},
            "enableRateLimit": True,
        })
        _exchange.load_markets()
    return _exchange


def to_ccxt_symbol(raw: str) -> str:
    """'BTCUSDT' -> 'BTC/USDT:USDT'"""
    if "/" in raw:
        return raw
    if raw.endswith("USDT"):
        return f"{raw[:-4]}/USDT:USDT"
    return raw


def to_binance_symbol(raw: str) -> str:
    """'BTC/USDT:USDT' -> 'BTCUSDT'"""
    return raw.replace("/USDT:USDT", "USDT").replace("/USDT", "USDT")


# ── Per-symbol exchange limits (batch2, 最高杠杆第 3 条) ─────────────────────
# 逐 symbol 动态限制：真实 PERCENT_PRICE 半带宽（multiplierUp/Down →
# half_band）替代硬编码类常量；同时取 MIN_NOTIONAL / LOT_SIZE stepSize（精度）
# 作为 evidence。杠杆上限读 Binance leverageBracket（USDⓈ-M，运行时带 key）。
# 两者 TTL 缓存 1h；任何读取失败 fail-open：回退 BAND_HALF_BY_CLASS 类常量 /
# MAX_LEVERAGE_BY_CLASS 类上限 → 行为与 batch1 完全一致。仅在 TradFi
# （美股/商品）候选上读取；加密路径零接触（零行为变化）。
SYMBOL_LIMITS_TTL_SEC = 3600  # 1h TTL
_symbol_limits_cache: dict = {}  # symbol -> dict(limits..., "ts": epoch)
_leverage_bracket_cache: dict = {}  # symbol -> {"max_leverage", "ok", "ts"}


def _parse_percent_price_half_band(filters: list) -> Optional[float]:
    """PERCENT_PRICE 过滤器 (multiplierUp/multiplierDown) → 半带宽。

    多头仓位 SL/TP 都是 reduceOnly sell：下单价须落在
    [mark×multiplierDown, mark×multiplierUp] 内 → 保守取两侧距离的 min。
    PERCENT_PRICE_BY_SIDE / 字段缺失 → None（调用方回退类常量）。
    """
    for f in filters or []:
        if f.get("filterType") != "PERCENT_PRICE":
            continue
        try:
            up = float(f.get("multiplierUp"))
            down = float(f.get("multiplierDown"))
        except (TypeError, ValueError):
            return None
        if up <= 0 or down <= 0:
            return None
        up_band, down_band = up - 1.0, 1.0 - down
        if up_band <= 0 or down_band <= 0:
            return None
        return round(min(up_band, down_band), 6)
    return None


def fetch_symbol_limits(symbol: str) -> dict:
    """读单 symbol 交易所限制（真实 PERCENT_PRICE 半带宽 / MIN_NOTIONAL /
    LOT_SIZE stepSize），数据源 = ccxt 已加载的 market info（get_exchange()
    在 run() 早段已 load_markets()）。TTL 缓存 1h。失败 fail-open：返回全
    None 字段（ok=False），调用方回退类常量 → 现行为不变。

    仅在 exchange 句柄已初始化时才读取（_exchange 为 None = 纯 analyze 单测
    / 无连接上下文 → 直接 fail-open，不发请求、不建连接）。
    """
    cached = _symbol_limits_cache.get(symbol)
    if cached and time.time() - cached["ts"] < SYMBOL_LIMITS_TTL_SEC:
        return cached
    out = {"half_band": None, "min_notional": None, "step": None, "ok": False}
    try:
        if _exchange is None:
            return out  # 无句柄 → fail-open（不创建连接/不发请求）
        ex = _exchange
        market = (ex.markets or {}).get(to_ccxt_symbol(symbol))
        if not market:
            ex.load_markets()
            market = (ex.markets or {}).get(to_ccxt_symbol(symbol))
        if market:
            filters = (market.get("info") or {}).get("filters") or []
            out["half_band"] = _parse_percent_price_half_band(filters)
            for f in filters:
                ft = f.get("filterType")
                if ft == "MIN_NOTIONAL" and f.get("notional") is not None:
                    try:
                        out["min_notional"] = float(f["notional"])
                    except (TypeError, ValueError):
                        pass
                elif ft == "LOT_SIZE" and f.get("stepSize") is not None:
                    try:
                        out["step"] = float(f["stepSize"])
                    except (TypeError, ValueError):
                        pass
            out["ok"] = out["half_band"] is not None
    except Exception as e:
        sys.stderr.write(
            f"[limits] fetch_symbol_limits({symbol}) failed (fail-open): {e}\n"
        )
        return {"half_band": None, "min_notional": None, "step": None, "ok": False}
    out["ts"] = time.time()
    _symbol_limits_cache[symbol] = out
    return out


def fetch_symbol_leverage_bracket(
    symbol: str,
) -> tuple[Optional[int], Optional[bool]]:
    """Binance leverageBracket → (该 symbol 最大杠杆, ok)。

    ok: True = 成功读到；False = 尝试过但失败（无 key/网络/解析）；
    None = 未尝试（无 exchange 句柄 / 非 TradFi 不调用）。失败不阻断：
    调用方仍用 MAX_LEVERAGE_BY_CLASS 类上限。TTL 缓存 1h。
    运行时有 API key（fapiPrivateGetLeverageBracket）；dev/测试 mock 本函数。
    """
    cached = _leverage_bracket_cache.get(symbol)
    if cached and time.time() - cached["ts"] < SYMBOL_LIMITS_TTL_SEC:
        return cached["max_leverage"], cached["ok"]
    rec = {"max_leverage": None, "ok": False, "ts": time.time()}
    try:
        if _exchange is None:
            rec["ok"] = None  # 未尝试
            _leverage_bracket_cache[symbol] = rec
            return None, None
        ex = _exchange
        method = getattr(ex, "fapiPrivateGetLeverageBracket", None)
        if method is None:
            return None, False
        bin_sym = to_binance_symbol(symbol)
        resp = method({"symbol": bin_sym})
        if isinstance(resp, list):
            for item in resp:
                if not isinstance(item, dict) or str(item.get("symbol") or "") != bin_sym:
                    continue
                levs = []
                for b in item.get("brackets") or []:
                    try:
                        levs.append(int(float(b.get("initialLeverage"))))
                    except (TypeError, ValueError):
                        continue
                if levs:
                    rec["max_leverage"] = max(levs)
                    rec["ok"] = True
    except Exception as e:
        sys.stderr.write(
            f"[limits] fetch_symbol_leverage_bracket({symbol}) failed "
            f"(non-blocking): {e}\n"
        )
        rec["ok"] = False
    _leverage_bracket_cache[symbol] = rec
    return rec["max_leverage"], rec["ok"]


# ── State ──────────────────────────────────────────────────────────────────────

def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text())
        except Exception:
            data = {}
    else:
        data = {}

    data.setdefault("phase", 1)
    data.setdefault("model", "balanced")
    data.setdefault("daily_start_balance", 0)
    data.setdefault("daily_loss", 0.0)
    data.setdefault("daily_trades", 0)
    data.setdefault("last_reset", "")
    data.setdefault("stopped", False)
    data.setdefault("consecutive_losses", 0)
    data.setdefault("_defensive_wins", 0)
    data.setdefault("_agg_used", False)
    data.setdefault("opened_today", {"date": "", "symbols": []})
    data.setdefault("closed_today", {"date": "", "symbols": []})
    data.setdefault("weekly_start_date", "")
    data.setdefault("weekly_start_balance", 0.0)
    data.setdefault("trade_log", [])
    return data


def save_state(s: dict):
    STATE_FILE.write_text(json.dumps(s, indent=2, default=str))


def reset_daily(s: dict, balance: float):
    today = cst_today()
    if s.get("last_reset") != today:
        s["daily_start_balance"] = balance
        s["daily_loss"] = 0.0
        s["daily_trades"] = 0
        s["last_reset"] = today
        s["stopped"] = False
        s["opened_today"] = {"date": today, "symbols": []}
        s["closed_today"] = {"date": today, "symbols": []}
    if not s.get("daily_start_balance"):
        s["daily_start_balance"] = balance
    if s.get("opened_today", {}).get("date") != today:
        s["opened_today"] = {"date": today, "symbols": []}
    if s.get("closed_today", {}).get("date") != today:
        s["closed_today"] = {"date": today, "symbols": []}


def reset_weekly(s: dict, balance: float):
    """按 CST 自然周记录周起始余额。

    周区间为 CST 周一 00:00 ~ 周日 23:59。周报的盈利率以该值为分母，
    故必须在「本周首次运行」时落盘；若字段缺失（历史 state 无此字段），
    用当次 balance 补一个近似值，避免周报除零。
    """
    week = cst_week_start()
    if s.get("weekly_start_date") != week:
        s["weekly_start_date"] = week
        s["weekly_start_balance"] = balance
    if not s.get("weekly_start_balance"):
        s["weekly_start_balance"] = balance


def mark_closed_today(s: dict, symbol: str, day: Optional[str] = None):
    """记录 `symbol` 于 `day`（默认当前 UTC 日期）平仓，去重。

    在真实平仓成功后立即调用，即使之后的 PnL 查询失败也不会漏掉
    当日不重开的冷却锁。结构与 opened_today 的 {"date", "symbols"} 一致。
    """
    today = day or cst_today()
    closed = s.setdefault("closed_today", {"date": today, "symbols": []})
    if closed.get("date") != today:
        closed["date"] = today
        closed["symbols"] = []
    if symbol not in closed["symbols"]:
        closed["symbols"].append(symbol)


def determine_model_and_phase(s: dict, balance: float) -> tuple[str, int]:
    if balance >= 700:
        s["phase"] = 3
    elif balance >= 400:
        s["phase"] = 2
    else:
        s["phase"] = 1
    if balance < 350 and s.get("phase", 1) > 1:
        s["phase"] = 1

    consecutive = s.get("consecutive_losses", 0)

    if s.get("model") == "aggressive" and s.get("_agg_used", False):
        s["model"] = "balanced"
        s["_agg_used"] = False

    if consecutive >= 3:
        s["model"] = "defensive"
    elif (
        s.get("model") == "defensive"
        and consecutive == 0
        and s.get("_defensive_wins", 0) >= 2
    ):
        s["model"] = "balanced"
        s["_defensive_wins"] = 0
    elif s.get("model") not in RISK_MODELS:
        s["model"] = "balanced"

    return s["model"], s["phase"]


def check_circuit_breaker(s: dict, balance: float) -> bool:
    cfg = RISK_MODELS.get(s.get("model", "balanced"), RISK_MODELS["balanced"])
    start_bal = s.get("daily_start_balance") or balance
    loss_pct = s.get("daily_loss", 0.0) / max(start_bal, 1.0)
    if loss_pct >= cfg["daily_loss_cap"]:
        s["stopped"] = True
        save_state(s)
        return True
    return False


def validate_trade(s: dict, balance: float, margin_usd: float) -> tuple[bool, str]:
    if s.get("stopped"):
        return False, "stopped - daily loss cap triggered"
    if margin_usd > balance * 0.9:
        return False, f"margin ${margin_usd:.2f} exceeds 90% of balance"
    return True, "ok"


# ── Portfolio-level risk gates (batch3, P1-5 后半) ────────────────────────────
# 开新仓前对最佳候选执行组合级硬门。只停新增仓：不强制平仓、不改 RISK_MODELS
# 数值、不触碰 realized 硬熔断（check_circuit_breaker 原状保留）。三道门：
#   1) daily_heat_high —— 每日热度 = |今日已实现亏损| + |当前全部未实现亏损
#      (open→mark)|；热度 ≥ 日 cap × HEAT_STOP_NEW_RATIO（默认 0.8）→ 停新增。
#   2) same_direction_cap —— 同向仓位数上限（默认 4，可配
#      MAX_SAME_DIRECTION_POSITIONS）；超过拒新同向仓，不同向不受影响。
#      注：本策略 long-only ⇒ 「同向」等于「全部」，故本值必须 >= MAX_POSITIONS，
#      否则 bot 槽位永远用不满（2026-09-22 由 3 调为 4，与 MAX_POSITIONS 对齐）。
#   3) portfolio_heat_over_budget —— Σ(各持仓到各自 SL 的名义风险，即
#      open.notional×sl_pct，取 trade_log 开仓记录 initial_risk_usd / 反推) +
#      候选风险 > 预算（当前模型日亏损上限对应金额）→ 拒。
# 热度/预算基值 = daily_start_balance（与 check_circuit_breaker 同基）。
# 只作用于真实开仓（加密路径）；TradFi 纸面（PAPER_MODE=true）不消耗真实
# 资金、不受组合门约束 → 纸面样本照常积累（各自类槽位仍生效）。
HEAT_STOP_NEW_RATIO = float(os.environ.get("HEAT_STOP_NEW_RATIO", "0.8"))
MAX_SAME_DIRECTION_POSITIONS = int(os.environ.get("MAX_SAME_DIRECTION_POSITIONS", "4"))


def _position_direction(pos: dict) -> str:
    """ccxt 持仓方向；本策略开仓恒为 long（缺省 long）。"""
    side = str(pos.get("side") or "long").lower()
    return "long" if side == "long" else "short"


def _position_unrealized_loss_usd(pos: dict) -> float:
    """单仓当前未实现亏损 USD（亏损计正数；盈利/无仓记 0）。

    优先用 ccxt 持仓自带 unrealizedPnl（与 run() 摘要同源）；缺失/为 0 时按
    (mark−entry)×contracts 估算（long），拿不到价格记 0。
    """
    pnl = pos.get("unrealizedPnl")
    if pnl is None:
        pnl = 0.0
        try:
            mark = float(pos.get("markPrice") or 0)
            entry = float(pos.get("entryPrice") or 0)
            qty = abs(float(pos.get("contracts") or 0))
        except (TypeError, ValueError):
            mark = entry = qty = 0.0
        if mark > 0 and entry > 0 and qty > 0:
            pnl = (
                (mark - entry) * qty
                if _position_direction(pos) == "long"
                else (entry - mark) * qty
            )
    try:
        pnl = float(pnl or 0)
    except (TypeError, ValueError):
        return 0.0
    return -pnl if pnl < 0 else 0.0


def _position_risk_usd(state: dict, balance: float, model_cfg: dict, pos: dict) -> float:
    """单仓"到 SL 的名义风险" USD：优先该 symbol 最近真实开仓记录的
    initial_risk_usd（batch2 起直读；旧记录由 stop_loss/entry_price 反推，与
    _open_record_risk_usd 同口径）；取不到（手工仓/记录缺失）按一笔全额模型
    风险 = balance×risk_pct 估算。"""
    risk = _open_record_risk_usd(state, to_binance_symbol(pos.get("symbol", "")))
    if risk is not None:
        return risk
    return balance * float(model_cfg.get("risk_pct") or 0.02)


def portfolio_metrics(
    state: dict,
    balance: float,
    model_cfg: dict,
    positions: list[dict],
    candidate_risk_usd: Optional[float] = None,
    candidate_direction: str = "long",
) -> dict:
    """组合热度/风险快照（只读，供开仓前决策与 decision_log 共用）。"""
    start_bal = float(state.get("daily_start_balance") or balance or 0.0)
    base = start_bal if start_bal > 0 else (float(balance) or 0.0)
    daily_cap_usd = round(base * float(model_cfg.get("daily_loss_cap") or 0.05), 4)
    realized = float(state.get("daily_loss") or 0.0)
    unreal = sum(_position_unrealized_loss_usd(p) for p in positions)
    book_risk = sum(_position_risk_usd(state, base, model_cfg, p) for p in positions)
    direction = candidate_direction or "long"
    same_dir = sum(1 for p in positions if _position_direction(p) == direction)
    return {
        "portfolio_risk_usd": round(book_risk, 4),
        "candidate_risk_usd": round(float(candidate_risk_usd or 0.0), 4),
        "budget_usd": daily_cap_usd,
        "daily_cap_usd": daily_cap_usd,
        "realized_loss_usd": round(realized, 4),
        "unreal_loss_usd": round(unreal, 4),
        "heat_usd": round(realized + unreal, 4),
        "same_direction_count": same_dir,
        "direction": direction,
    }


def portfolio_gate_check(
    state: dict,
    balance: float,
    model_cfg: dict,
    positions: list[dict],
    candidate_risk_usd: Optional[float] = None,
    candidate_direction: str = "long",
) -> tuple[bool, str, dict]:
    """开新仓前组合级硬门：返回 (ok, reason, metrics)。

    ok=False 时 reason ∈ {daily_heat_high, same_direction_cap,
    portfolio_heat_over_budget}。只做检查：不改状态、不强制平仓（调用方记录
    decision_log 后 return）。
    """
    m = portfolio_metrics(state, balance, model_cfg, positions,
                          candidate_risk_usd, candidate_direction)
    if m["heat_usd"] >= m["budget_usd"] * HEAT_STOP_NEW_RATIO:
        return False, "daily_heat_high", m
    if m["same_direction_count"] + 1 > MAX_SAME_DIRECTION_POSITIONS:
        return False, "same_direction_cap", m
    if m["portfolio_risk_usd"] + m["candidate_risk_usd"] > m["budget_usd"]:
        return False, "portfolio_heat_over_budget", m
    return True, "", m


# ── Position sizing ────────────────────────────────────────────────────────────

def position_params(
    balance: float,
    signal: str,
    risk_pct: float,
    stop_loss_pct: float,
    max_leverage: int = MAX_LEVERAGE,
) -> tuple[float, float, int]:
    """
    Risk-first sizing.

    notional = balance * risk_pct / stop_loss_pct
    leverage is capped so stop_loss_pct * leverage <= LIQUIDATION_SAFETY,
    by the signal tier, and by the class max leverage (crypto: MAX_LEVERAGE).
    """
    cfg = SIGNAL_CONFIG.get(signal, SIGNAL_CONFIG["WEAK"])
    sl = max(stop_loss_pct, 0.001)
    notional = balance * risk_pct / sl
    notional = min(notional, balance * MAX_NOTIONAL_RATIO)

    max_lev_from_sl = int(LIQUIDATION_SAFETY / sl)
    leverage = min(cfg["leverage"], max_lev_from_sl, max_leverage)
    leverage = max(leverage, 1)

    margin = notional / leverage
    return round(notional, 2), round(margin, 2), leverage


# ── Technical indicators (1h OHLCV) ───────────────────────────────────────────

def _ema(values: list[float], period: int) -> float:
    if not values:
        return 0.0
    if len(values) < period:
        return sum(values) / len(values)
    k = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
    return ema


def _atr(ohlcv: list[list], period: int = ATR_PERIOD) -> float:
    trs = []
    for i in range(1, len(ohlcv)):
        h, l, pc = ohlcv[i][2], ohlcv[i][3], ohlcv[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if not trs:
        return 0.0
    recent = trs[-period:]
    return sum(recent) / len(recent)


def _efficiency_ratio(ohlcv: list[list], period: int = ATR_PERIOD) -> float:
    """Kaufman ER: clean trend ≈ 1, noisy market ≈ 0."""
    if len(ohlcv) < period + 1:
        return 0.0
    closes = [float(b[4]) for b in ohlcv][-(period + 1):]
    net = abs(closes[-1] - closes[0])
    total = sum(abs(closes[i] - closes[i - 1]) for i in range(1, len(closes)))
    return net / total if total > 0 else 0.0


def _adx(highs: list[float], lows: list[float], closes: list[float], period: int = ATR_PERIOD) -> float:
    n = len(highs)
    if n < period * 2 + 1:
        return 0.0

    trs, pdms, ndms = [], [], []
    for i in range(1, n):
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        plus = up if (up > down and up > 0) else 0.0
        minus = down if (down > up and down > 0) else 0.0
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)
        pdms.append(plus)
        ndms.append(minus)

    atr = sum(trs[:period]) / period
    pdi = sum(pdms[:period]) / period
    ndi = sum(ndms[:period]) / period

    def _dx(p: float, nd: float) -> float:
        total = p + nd
        return 100.0 * abs(p - nd) / total if total > 0 else 0.0

    adx = _dx(pdi, ndi)
    for i in range(period, len(trs)):
        atr = (atr * (period - 1) + trs[i]) / period
        pdi = (pdi * (period - 1) + pdms[i]) / period
        ndi = (ndi * (period - 1) + ndms[i]) / period
        adx = (adx * (period - 1) + _dx(pdi, ndi)) / period
    return adx


def fetch_technicals(symbol: str) -> dict:
    """Fetch 1h OHLCV and return ADX14/EMA50/ATR14. Fails closed on API errors."""
    try:
        ex = get_exchange()
        sym = to_ccxt_symbol(symbol)
        bars = ex.fetch_ohlcv(sym, timeframe="1h", limit=100)
        if not bars or len(bars) < 60:
            return {}

        highs = [float(b[2]) for b in bars]
        lows = [float(b[3]) for b in bars]
        closes = [float(b[4]) for b in bars]
        last = closes[-1]
        ema50 = _ema(closes, EMA_TREND_PERIOD)
        atr = _atr(bars, ATR_PERIOD)
        adx = _adx(highs, lows, closes, ATR_PERIOD)
        er = _efficiency_ratio(bars, ATR_PERIOD)
        atr_pct = atr / last if last > 0 else 0.0

        return {
            "ema50": ema50,
            "last_close": last,
            "atr14": atr,
            "atr_pct": atr_pct,
            "adx14": adx,
            "er": er,
            "price_above_ema50": last > ema50,
            "adx_ok": adx >= ADX_MIN,
        }
    except Exception as e:
        sys.stderr.write(f"[technicals] {symbol} error: {e}\n")
        return {}


def market_trend_enabled() -> bool:
    """Enable trend mode only when all market anchors agree on an uptrend."""
    if not TREND_MODE_ENABLED:
        return False
    for symbol in TREND_MARKET_SYMBOLS:
        tech = fetch_technicals(symbol)
        if not tech:
            return False
        if not tech["price_above_ema50"]:
            return False
        if tech["adx14"] < TREND_ADX_MIN:
            return False
        if tech.get("er", 0) < TREND_ER_MIN:
            return False
    return True


# ── Entry signal ───────────────────────────────────────────────────────────────

def scan_freshness_reason(coin: dict, now: Optional[float] = None) -> Optional[str]:
    """Return a reason string if ``coin`` is backed by stale scan data, else None.

    The scanner stamps each row with ``scanned_at`` (epoch seconds). Rows
    without that field (legacy/pre-scan_worker-v5) cannot be proven stale, so
    they are allowed through; production rows always carry the timestamp.
    """
    ts = coin.get("scanned_at")
    if not ts:
        return None
    try:
        age_sec = (now if now is not None else time.time()) - float(ts)
    except (TypeError, ValueError):
        return None
    max_age_sec = SCAN_MAX_AGE_MIN * 60.0
    if age_sec > max_age_sec:
        return (
            f"stale scan data: {age_sec:.0f}s old > "
            f"{SCAN_MAX_AGE_MIN:.0f}min threshold"
        )
    return None


# ── Decision funnel log helpers (batch1) ──────────────────────────────────────

def _decision_log_append(record: dict) -> None:
    """追加一条决策记录（JSONL）；>10MB 轮转为 ``<file>.1``。失败非致命。"""
    try:
        p = Path(DECISION_LOG_FILE)
        try:
            if p.exists() and p.stat().st_size > DECISION_LOG_MAX_BYTES:
                p.replace(str(p) + ".1")
        except OSError:
            pass
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except Exception as e:
        sys.stderr.write(f"[decision_log] append failed (non-fatal): {e}\n")


def _decision_record(
    coin: dict, held, opened_today, closed_today, held_classes, _state: dict,
    held_bot: Optional[set] = None,
) -> dict:
    """候选特征 + 上下文快照（analyze 入口静态部分，decision 由调用方补）。"""
    asset_class = coin.get("asset_class") or "加密"
    min_score = MIN_SCORE_BY_CLASS.get(asset_class, MIN_SCORE)
    cls_cap = MAX_POSITIONS_PER_CLASS.get(asset_class, MAX_POSITIONS)
    cls_scope = held_bot if held_bot is not None else set(held or [])
    cls_used = sum(
        1 for s in cls_scope if (held_classes or {}).get(s, "加密") == asset_class
    )
    scanned_at = coin.get("scanned_at")
    age = None
    if scanned_at not in (None, ""):
        try:
            age = round(time.time() - float(scanned_at), 1)
        except (TypeError, ValueError):
            age = None
    tech = _state.get("tech") or {}
    ema50 = tech.get("ema50")
    last = tech.get("last_close")
    dist_ema = ((last - ema50) / ema50) if (ema50 and last) else None
    return {
        "ts_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stage": "entry",
        "symbol": coin.get("symbol", ""),
        "asset_class": asset_class,
        "score": coin.get("score"),
        "min_score": min_score,
        "market_state": coin.get("market_state"),
        "dbs": coin.get("dbs"),
        "funding": coin.get("funding_rate"),
        "funding_pct": coin.get("funding_rate_pct"),
        "oi_usd": coin.get("open_interest_usd"),
        "oi_mc_ratio": coin.get("oi_mc_ratio"),
        "oi_delta": coin.get("oi_delta"),
        "ls": coin.get("ls_ratio"),
        "mc": coin.get("market_cap"),
        "mc_source": coin.get("mc_source"),
        "vol24h": coin.get("volume_24h"),
        # feed 行不带 depth/volatility（扫描侧已消费；缺失与否由扫描 coverage 日志标记）
        "depth": {"bid": coin.get("depth_bid"), "ask": coin.get("depth_ask")},
        "chg24_pct": coin.get("price_change_pct"),
        "countdown_sec": coin.get("countdown_sec"),
        "scanned_at_age_sec": age,
        "data_invalid": coin.get("data_invalid"),
        "data_invalid_reason": coin.get("data_invalid_reason"),
        "trend_mode": bool(_state.get("trend_mode")),
        "held": list(held or []),
        "opened_today": list(opened_today or []),
        "closed_today": list(closed_today or []),
        "class_slots_used": cls_used,
        "class_slots_cap": cls_cap,
        "tech": (
            {
                "adx14": tech.get("adx14"),
                "atr_pct": tech.get("atr_pct"),
                "er": tech.get("er"),
                "ema50": ema50,
                "last_close": last,
                "dist_ema_pct": round(dist_ema * 100, 4)
                if dist_ema is not None else None,
                "price_above_ema50": tech.get("price_above_ema50"),
            }
            if tech
            else None
        ),
        "gates": list(_state.get("gates", [])),
        # batch2: 仅当该候选走过真实带/杠杆读取（TradFi）时补 evidence 字段；
        # 加密行保持 batch1 schema（零变化，不引入空字段噪声）。
        **{
            _k: _state[_k]
            for _k in (
                "real_half_band",
                "bracket_max",
                "bracket_ok",
                "max_leverage_cap",
            )
            if _state.get(_k) is not None
        },
    }


def announcement_block_reason(coin: dict) -> Optional[str]:
    """Return a blocking reason if a Binance announcement forbids new entries.

    Returns None when the coin is allowed to trade. The scanner populates
    ``trade_allowed`` / ``announcement_critical`` / ``announcement_impact`` /
    ``announcement_reason`` from Binance official announcements (see
    ``binance_announcements.apply_announcements``, called by scan_worker.py).

    Fails open by design: a scanner that cannot reach the announcement feed
    marks every row ``trade_allowed=True``, so a feed outage degrades to the
    pre-gate behaviour instead of blocking all entries.

    Restored 2026-09-15; this gate was dropped on 2026-08-22 when autotrade.py
    was replaced wholesale by origin/main's version (commit da6d0ab).
    """
    symbol = str(coin.get("symbol", "") or "")
    if coin.get("trade_allowed") is False:
        return coin.get("announcement_reason") or (
            f"Binance announcement: {symbol} trading restricted")
    if coin.get("announcement_critical") or \
            str(coin.get("announcement_impact", "") or "").lower() == "bearish":
        return coin.get("announcement_reason") or (
            f"Binance announcement: {symbol} critical bearish event")
    return None


def analyze_opportunity(
    coin: dict,
    held: list[str],
    opened_today: list[str],
    balance: float,
    risk_pct: float = 0.01,
    trend_mode: bool = False,
    closed_today: Optional[list[str]] = None,
    held_classes: Optional[dict] = None,
    held_bot: Optional[set] = None,
) -> tuple[Optional[dict], list[str]]:
    """Evaluate one scanner candidate against the full entry gate chain.

    Returns (opportunity dict, skip reasons) — contract identical to before
    batch1. Every candidate entering here is also appended to the decision
    funnel log (decision_log.jsonl): feature snapshot + ordered per-gate
    outcomes + decision (open/paper_open/reject). The log is a read-only
    旁路 and never influences the decision or trade_log.
    """
    _state: dict = {"gates": [], "tech": None, "trend_mode": bool(trend_mode)}
    try:
        opp, skips = _analyze_opportunity(
            coin, held, opened_today, balance, risk_pct, trend_mode,
            closed_today, held_classes, _state, held_bot,
        )
    except Exception as e:
        # 异常也留痕（漏斗完整性），随后原样上抛。
        try:
            rec = _decision_record(
                coin, held, opened_today, closed_today, held_classes, _state,
                held_bot,
            )
            rec["decision"] = "reject"
            rec["reasons"] = [f"analyze exception: {e!r}"]
            _decision_log_append(rec)
        except Exception:
            pass
        raise
    rec = _decision_record(
        coin, held, opened_today, closed_today, held_classes, _state, held_bot,
    )
    if opp is None:
        rec["decision"] = "reject"
        rec["reasons"] = list(skips) if skips else ["NO_REASON"]
    else:
        rec["decision"] = "paper_open" if should_go_paper(coin) else "open"
        rec["tier"] = opp.get("tier")
        rec["mode"] = opp.get("mode")
        rec["signal"] = opp.get("signal")
        rec["monitor_only"] = opp.get("monitor_only", False)
        rec["stop_loss_pct"] = opp.get("stop_loss_pct")
        rec["take_profit_pct"] = opp.get("take_profit_pct")
        # batch2 别名与风险记录：sl_pct/tp_pct（验收口径）、real_half_band（
        # TradFi 时由 _decision_record 补）、initial_risk_usd = notional × sl_pct
        # （与开仓/平仓记录同口径）。
        rec["sl_pct"] = opp.get("stop_loss_pct")
        rec["tp_pct"] = opp.get("take_profit_pct")
        rec["initial_risk_usd"] = _opp_initial_risk_usd(opp)
        rec["notional_usd"] = opp.get("notional_usd")
        rec["leverage"] = opp.get("leverage")
        rec["reason"] = opp.get("reason")
    _decision_log_append(rec)
    return opp, skips


def _analyze_opportunity(
    coin: dict,
    held: list[str],
    opened_today: list[str],
    balance: float,
    risk_pct: float = 0.01,
    trend_mode: bool = False,
    closed_today: Optional[list[str]] = None,
    held_classes: Optional[dict] = None,
    _state: Optional[dict] = None,
    held_bot: Optional[set] = None,
) -> tuple[Optional[dict], list[str]]:
    """Original analyze body (batch1 instrumentation: gate ledger + tech capture)."""
    if _state is None:
        _state = {"gates": [], "tech": None, "trend_mode": bool(trend_mode)}

    def _gate_ok(name: str, detail: str = ""):
        _state["gates"].append({"gate": name, "ok": True, "detail": detail or None})

    def _reject(name: str, reason: str):
        """记录该 gate 失败并返回 (None, [reason])——返回形态与旧版一致。"""
        _state["gates"].append({"gate": name, "ok": False, "detail": reason})
        return None, [reason]

    symbol = coin.get("symbol", "")
    score = float(coin.get("score") or 0)
    funding = float(coin.get("funding_rate") or 0)
    chg24 = float(coin.get("price_change_pct") or 0)
    mc = float(coin.get("market_cap") or 0)
    volume = float(coin.get("volume_24h") or 0)
    oi_mc = float(coin.get("oi_mc_ratio") or 0)
    if oi_mc <= 0:
        oi_mc = float(coin.get("oi_mc_pct") or 0) / 100
    ls = float(coin.get("ls_ratio") or 0)
    oi_delta = coin.get("oi_delta")

    # Binance announcement gate (delisting / settlement / critical bearish).
    # Ordered first: it is a hard block and costs only a dict lookup. The
    # scanner has to be emitting the announcement_* fields for this to bite.
    block = announcement_block_reason(coin)
    if block:
        return _reject("announcement", block)
    _gate_ok("announcement")

    # Class gates: crypto is always allowed; TradFi only when
    # AUTOTRADE_ENABLE_TRADFI=on AND the class is whitelisted. Per-class
    # thresholds fall back to the global constants, so crypto is unchanged.
    asset_class = coin.get("asset_class") or "加密"
    min_score = MIN_SCORE_BY_CLASS.get(asset_class, MIN_SCORE)
    min_mc = MIN_MC_BY_CLASS.get(asset_class, MIN_MC)
    max_leverage = MAX_LEVERAGE_BY_CLASS.get(asset_class, MAX_LEVERAGE)
    risk_mult = RISK_PCT_MULT_BY_CLASS.get(asset_class, 1.0)

    if not class_allowed(asset_class):
        return _reject(
            "class_allowed",
            f"asset class {asset_class} not enabled "
            f"(AUTOTRADE_ENABLE_TRADFI={AUTOTRADE_ENABLE_TRADFI}, "
            f"allow={sorted(ASSET_CLASS_ALLOW)})",
        )
    _gate_ok("class_allowed")

    if coin.get("data_invalid"):
        return _reject(
            "data_invalid",
            f"data invalid: {coin.get('data_invalid_reason') or 'unknown'}",
        )
    _gate_ok("data_invalid")

    stale = scan_freshness_reason(coin)
    if stale:
        return _reject("freshness", stale)
    _gate_ok("freshness")

    # Already held / already opened today.
    if symbol in held:
        return _reject("already_held", "already held")
    _gate_ok("already_held")
    if symbol in opened_today:
        return _reject("opened_today", "opened today already")
    _gate_ok("opened_today")
    if closed_today and symbol in closed_today:
        return _reject("closed_today", "closed today already")
    _gate_ok("closed_today")

    # Per-class slot cap counts BOT-OWNED positions only (crypto cap ==
    # MAX_POSITIONS); manual/untracked positions never consume class slots.
    # The hard TOTAL_POSITION_LIMIT check in run() Step 3 still applies on top.
    cls_cap = MAX_POSITIONS_PER_CLASS.get(asset_class, MAX_POSITIONS)
    cls_scope = held_bot if held_bot is not None else set(held or [])
    cls_used = sum(
        1 for s in cls_scope if (held_classes or {}).get(s, "加密") == asset_class
    )
    if cls_used >= cls_cap:
        return _reject(
            "class_slots", f"{asset_class} class slots full ({cls_used}/{cls_cap})"
        )
    _gate_ok("class_slots")

    # Bluechip exemption no longer waives the score gate (batch1): a numeric
    # floor always applies. 加密 bluechip lowers 45 -> BLUECHIP_MIN_SCORE (35);
    # 美股(20)/商品(40) class floors are unchanged and always bind.
    bluechip = (
        volume >= BLUECHIP_VOL
        and 0 < ls < BLUECHIP_LS
        and abs(funding) <= BLUECHIP_FUNDING
    )
    floor = min_score
    if bluechip and asset_class == "加密":
        floor = BLUECHIP_MIN_SCORE
    if not trend_mode and score < floor:
        if bluechip:
            return _reject(
                "score_min",
                f"score {score:.1f} < {floor:.0f} "
                f"(bluechip_below_min_score; bluechip no longer exempt)",
            )
        return _reject(
            "score_min",
            f"score {score:.1f} < {min_score} and no bluechip exemption",
        )
    _gate_ok("score_min", f"bluechip={bluechip} floor={floor:.0f}")

    if abs(chg24) > MAX_CHG_24H:
        return _reject("chg24", f"24h extreme move ({chg24:.0f}%)")
    _gate_ok("chg24")

    # For 商品, market_cap is the OI-notional proxy (openInterest x markPrice),
    # so MIN_MC_BY_CLASS is judged on OI notional via the same field.
    if mc <= 0 or mc < min_mc:
        return _reject("market_cap", f"market cap ${mc:,.0f} < ${min_mc:,.0f}")
    _gate_ok("market_cap")

    # OI divergence: OI shrinking while price rises.
    if oi_delta is not None and oi_delta < OI_DIVERGENCE and chg24 > 0:
        return _reject(
            "oi_divergence",
            f"OI divergence: oi_delta={oi_delta:.2%}, price up {chg24:.1f}%",
        )
    _gate_ok("oi_divergence")

    # Long/short must be known and not over-crowded.
    if ls <= 0 or ls > LS_MAX:
        return _reject("ls", f"LS unknown or too crowded ({ls:.2f})")
    _gate_ok("ls")

    tech = fetch_technicals(symbol)
    _state["tech"] = tech
    if not tech:
        return _reject(
            "tech", "technical data unavailable (ADX/EMA50 gate failed closed)"
        )
    if not tech.get("adx_ok"):
        return _reject("adx", f"ADX {tech.get('adx14', 0):.1f} < {ADX_MIN}")
    if not tech.get("price_above_ema50"):
        return _reject("ema50", "price below EMA50(1h)")
    _gate_ok("tech")

    if trend_mode:
        if tech["adx14"] < TREND_ADX_MIN:
            return _reject("trend", "trend mode: ADX below trend threshold")
        if tech["er"] < TREND_ER_MIN:
            return _reject("trend", "trend mode: efficiency ratio too low")
        above_ema = tech["last_close"] - tech["ema50"]
        if above_ema > tech["ema50"] * TREND_ENTRY_MAX_ABOVE_EMA:
            return _reject("trend", "trend mode: extended above EMA50")
        signal, tier = "TREND", "TREND"
        reason = (
            f"TREND: pullback near EMA50 ADX={tech['adx14']:.0f} "
            f"ER={tech['er']:.2f}"
        )
    elif asset_class == "美股":
        # oi_mc against the real equity market cap is ~5e-6, so the crypto
        # tiers below can never fire. Grade on OI notional + L/S + funding
        # instead (class-relative signal grading).
        oi_notional = (
            float(coin.get("open_interest_usd") or 0)
            * float(coin.get("mark_price") or 0)
        )
        eq_strong = (
            oi_notional >= 20_000_000
            and abs(funding) >= 0.0001
            and 1.2 < ls < 4.0
        )
        eq_moderate = oi_notional >= 10_000_000 and 1.2 < ls < 5.0
        if eq_strong:
            signal, tier, reason = "MODERATE", "MODERATE-eq", (
                f"MODERATE-eq: OI=${oi_notional:,.0f} fund={funding:.3%} LS={ls:.2f}"
            )
        elif eq_moderate:
            signal, tier, reason = "WEAK", "WEAK-eq", (
                f"WEAK-eq: OI=${oi_notional:,.0f} LS={ls:.2f}"
            )
        elif bluechip:
            signal, tier, reason = "WEAK", "WEAK-bluechip", (
                f"WEAK-bluechip: vol=${volume:,.0f} LS={ls:.2f} fund={funding:.3%}"
            )
        elif score > min_score + 10:
            signal, tier, reason = "WEAK", "WEAK-eq", (
                f"WEAK-eq: score={score:.1f} > {min_score}+10"
            )
        else:
            return _reject("equity_tier", "no equity signal grade matched")
    else:
        # Five-tier funding signal grading, highest priority first.
        strong = oi_mc > 0.10 and funding < -0.003 and ls < 1.5
        moderate = oi_mc > 0.10 and ls > 4 and -5 <= chg24 <= 5
        weak_bias = score > 55 and oi_mc > 0.05
        weak_safe = score > 50 and mc > 5_000_000

        if strong:
            signal, tier, reason = "STRONG", "STRONG", (
                f"STRONG: OI/MC={oi_mc:.0%} fund={funding:.3%} LS={ls:.2f}"
            )
        elif moderate:
            signal, tier, reason = "MODERATE", "MODERATE", (
                f"MODERATE: OI/MC={oi_mc:.0%} LS={ls:.2f} chg24={chg24:.1f}%"
            )
        elif weak_bias:
            signal, tier, reason = "WEAK", "WEAK-bias", (
                f"WEAK-bias: score={score:.1f} OI/MC={oi_mc:.0%}"
            )
        elif weak_safe:
            signal, tier, reason = "WEAK", "WEAK-safe", (
                f"WEAK-safe: score={score:.1f} MC=${mc:,.0f}"
            )
        elif bluechip:
            signal, tier, reason = "WEAK", "WEAK-bluechip", (
                f"WEAK-bluechip: vol=${volume:,.0f} LS={ls:.2f} fund={funding:.3%}"
            )
        else:
            return _reject("tier", "no signal grade matched")
    _gate_ok("signal_grade", reason)

    if trend_mode:
        sl_pct = max(TREND_ATR_SL_MULT * tech["atr_pct"], SL_MIN)
    else:
        sl_pct = max(SL_ATR_MULT * tech["atr_pct"], SL_MIN)
    # 止损上限（2026-09-22）：钳到 SL_MAX，保证设计盈亏比 >= 1:1。
    # 对美股/商品是无操作（后续 band clamp 的 max_pct 更紧）；对加密是唯一上限。
    sl_pct = min(sl_pct, SL_MAX)
    # 固定止盈（2026-09-08）：TP 统一为固定百分比，不随 ATR 浮动；移动止盈停用。
    tp_pct = TP_FIXED_PCT
    trailing_percent = None
    use_trailing = False

    # ── PERCENT_PRICE band clamp (TradFi classes only) ──────
    # batch2: 用真实逐 symbol 半带宽钳制 SL/TP（真实值可用时用之；读取失败
    # fail-open 回退 BAND_HALF_BY_CLASS 类常量 → 现行为不变）。
    # 加密永不进此分支（无带宽钳制，真实行为零变化）。
    monitor_only = False
    real_half_band = None
    if asset_class in BAND_HALF_BY_CLASS:
        half_band = BAND_HALF_BY_CLASS[asset_class]
        limits = fetch_symbol_limits(symbol)
        if limits.get("half_band"):
            half_band = float(limits["half_band"])
        real_half_band = half_band
        _state["real_half_band"] = real_half_band
        max_pct = half_band - SL_BAND_MARGIN
        sl_pct = min(sl_pct, max_pct)
        tp_pct = min(tp_pct, max_pct)
        if trailing_percent:
            trailing_percent = min(trailing_percent, max_pct)
        if sl_pct < TP_ONLY_MIN_SL:
            # 真实带（含 0.5% margin 后）仍放不下 SL → 只能 TP-only。
            monitor_only = True
            if asset_class == "商品":
                # 商品 TP-only 拒单（batch1 语义，batch2 用真实带精确化）：
                # 真实半带宽能支撑 sl ≥ TP_ONLY_MIN_SL + margin 的商品在带内
                # 正常开（SL 按真实带钳制）；仍不够的才拒，reason 带真实 band
                # 证据。美股/加密维持现有 monitor_only 行为（纸面照旧）。
                return _reject(
                    "band_clamp",
                    f"commodity_sl_unprotected: real_band={half_band:.1%} "
                    f"max_sl={max_pct:.1%} < {TP_ONLY_MIN_SL:.0%} "
                    f"(TP-only rejected)",
                )
    _gate_ok(
        "band_clamp",
        f"monitor_only={monitor_only} real_half_band={real_half_band}",
    )

    # batch2: 真实杠杆上限 = min(类上限, leverageBracket 最大杠杆)。bracket
    # 读取失败（无 key/网络）不阻断 → 用类上限，decision_log 记录 bracket_ok。
    # 仅 TradFi 读取；加密沿用类上限（默认 20），行为零变化。
    bracket_max = None
    bracket_ok = None
    if asset_class in ("美股", "商品"):
        bracket_max, bracket_ok = fetch_symbol_leverage_bracket(symbol)
        if bracket_max and bracket_max < max_leverage:
            max_leverage = bracket_max
    _state["bracket_max"] = bracket_max
    _state["bracket_ok"] = bracket_ok
    _state["max_leverage_cap"] = max_leverage
    _state["sl_pct"] = sl_pct
    _state["tp_pct"] = tp_pct
    _state["monitor_only"] = monitor_only

    notional, margin, leverage = position_params(
        balance, signal, risk_pct * risk_mult, sl_pct, max_leverage=max_leverage
    )

    return {
        "symbol": symbol,
        "asset_class": asset_class,
        "direction": "buy",
        "signal": signal,
        "tier": tier,
        "mode": "trend" if trend_mode else "funding",
        "notional_usd": notional,
        "margin_usd": margin,
        "leverage": leverage,
        "stop_loss_pct": sl_pct,
        "take_profit_pct": tp_pct,
        "use_trailing": use_trailing,
        "trailing_percent": trailing_percent,
        "monitor_only": monitor_only,
        "score": score,
        "funding": funding,
        "oi_mc": oi_mc,
        "ls_ratio": ls,
        "reason": reason,
        "tech": tech,
        "scanner_coin": coin,
    }, []


# ── Exit logic ─────────────────────────────────────────────────────────────────

def _class_from_feed(coins: list[dict], raw_sym: str) -> str:
    """从扫描器 feed 反查 symbol 的 asset_class。

    不在 feed 里（例如已掉出 top-N）→ 返回 ``"加密"``：这是**保守**选择，
    让该仓位维持加密原有的退出语义，不因 feed 缺失而误用 TradFi 规则。
    """
    for c in coins or []:
        if c.get("symbol") == raw_sym:
            return c.get("asset_class") or "加密"
    return "加密"


def _open_record_time_ms(state: Optional[dict], raw_sym: str) -> Optional[float]:
    """``state.trade_log`` 中该 symbol **最近一条 open 记录**的毫秒时间戳。

    用于 TradFi 时间上限。找不到记录（手工仓、或被轮转掉）→ None
    （此时不施加时间上限，宁可漏平也不误判）。
    """
    if not state:
        return None
    for e in reversed(state.get("trade_log", []) or []):
        if e.get("action") != "open":
            continue
        if to_binance_symbol(str(e.get("symbol", ""))) != raw_sym:
            continue
        t = e.get("time")
        if not t:
            return None
        try:
            dt = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp() * 1000
        except (TypeError, ValueError):
            return None
    return None


def check_exit(
    pos: dict, coins: list[dict], state: Optional[dict] = None
) -> tuple[bool, str]:
    """Long-only exit rules: -8% emergency, fixed TP, extreme funding, TradFi 时间上限.

    2026-09-22（阶段1 A 方案）：TradFi（美股/商品）新增 ``TRADFI_MAX_HOLD_HOURS``
    时间上限 —— 因 TradFi 已移除 score 退出，需要一个「既不触 SL 也不触 TP」时的
    兜底平仓条件。**加密不加时间上限**（加密的 score 退出机制本身有效，且加密
    实盘 50 笔里 36 笔真的走到了交易所 TP/SL，不能动）。
    """
    sym = to_binance_symbol(pos.get("symbol", ""))
    entry = float(pos.get("entryPrice", 0) or 0)
    pnl_pct = 0.0
    funding_now = 0.0

    cur = 0.0
    for c in coins:
        if c.get("symbol") == sym:
            cur = float(c.get("mark_price") or 0)
            funding_now = float(c.get("funding_rate") or 0)
            break

    if cur > 0 and entry > 0:
        pnl_pct = (cur - entry) / entry

        if pnl_pct <= -EMERGENCY_LOSS_PCT:
            return True, f"emergency close {pnl_pct:.1%}"

        if pnl_pct >= TP_FIXED_PCT:
            return True, f"fixed TP {pnl_pct:.1%} >= {TP_FIXED_PCT:.1%}"

    # Long only: positive funding above 1% means we are paying too much.
    if funding_now > EXTREME_FUNDING_EXIT:
        return True, f"extreme funding {funding_now:.2%} - exit before settlement"

    # TradFi 时间上限（2026-09-22）。加密不进入此分支。
    if TRADFI_MAX_HOLD_HOURS > 0 and _class_from_feed(coins, sym) in TRADFI_CLASSES:
        opened_ms = _open_record_time_ms(state, sym)
        if opened_ms:
            held_h = (time.time() * 1000 - opened_ms) / 3_600_000.0
            if held_h >= TRADFI_MAX_HOLD_HOURS:
                return True, (
                    f"tradfi time limit {held_h:.1f}h >= "
                    f"{TRADFI_MAX_HOLD_HOURS:.0f}h"
                )

    return False, ""


# ── Realized PnL ───────────────────────────────────────────────────────────────

def fetch_realized_pnl(symbol: str, since_ms: int) -> float:
    try:
        ex = get_exchange()
        sym = to_ccxt_symbol(symbol)
        trades = ex.fetch_my_trades(sym, since=since_ms, limit=50)
        total = 0.0
        for t in trades:
            info = t.get("info", {})
            rpnl = info.get("realizedPnl") or info.get("realizedPNL")
            if rpnl is not None:
                try:
                    total += float(rpnl)
                except (ValueError, TypeError):
                    pass
        return round(total, 4)
    except Exception as e:
        sys.stderr.write(f"[pnl] fetch_realized_pnl({symbol}): {e}\n")
        return 0.0


def recalculate_daily_loss(state: dict) -> None:
    try:
        today = cst_today()
        ex = get_exchange()
        if hasattr(ex, "fetch_income_history"):
            incomes = ex.fetch_income_history("USDT", limit=200)
        elif hasattr(ex, "fapiPrivateGetIncome"):
            raw = ex.fapiPrivateGetIncome({"limit": 200})
            incomes = [
                {
                    "timestamp": item.get("time"),
                    "type": item.get("incomeType"),
                    "income": item.get("income"),
                    "info": item,
                }
                for item in raw
            ]
        else:
            return
        losses = 0.0
        for item in incomes:
            ts = item.get("timestamp")
            if not ts:
                continue
            if datetime.fromtimestamp(ts / 1000, CST).strftime("%Y-%m-%d") != today:
                continue
            income_type = item.get("type") or (item.get("info") or {}).get("incomeType")
            if income_type != "REALIZED_PNL":
                continue
            income = float(item.get("income", 0) or 0)
            if income < 0:
                losses += abs(income)
        if losses > 0:
            state["daily_loss"] = round(losses, 4)
    except Exception as e:
        sys.stderr.write(f"[pnl] recalculate_daily_loss: {e}\n")


# ── R-multiple 记录（batch2，P1-6 第一步）─────────────────────────────────────
# initial_risk_usd = notional × sl_pct（与 position_params 风险优先定仓一致）；
# realized_r = pnl / initial_risk（pnl 来自现有 fetch_realized_pnl income 逻辑，
# 纸面/真实口径一致）。旧 trade_log 记录无新字段：读不到就按开仓记录的
# stop_loss/entry_price 反推 sl_pct；再拿不到则记 None —— reconcile/周报只读
# action/pnl，不受影响，不崩。

def _opp_initial_risk_usd(opp: dict) -> Optional[float]:
    """候选/机会的初始风险美元值 = notional × sl_pct。"""
    sl_pct = opp.get("stop_loss_pct")
    notional = opp.get("notional_usd")
    if sl_pct and notional:
        return round(float(notional) * float(sl_pct), 4)
    return None


def _open_record_risk_usd(state: dict, symbol: str) -> Optional[float]:
    """state.trade_log 中 ``symbol`` 最近一笔 open 记录的初始风险 USD。

    新开仓记录直接读 initial_risk_usd；旧开仓记录（无该字段）按
    notional_usd × sl_pct 反推，sl_pct 由 stop_loss/entry_price 推导
    （多头：sl_pct = (entry_price − stop_loss) / entry_price）。
    推导不出 → None（realized_r 记 None，旧记录不崩）。
    """
    try:
        for entry in reversed(state.get("trade_log", [])):
            if entry.get("action") != "open" or entry.get("symbol") != symbol:
                continue
            risk = entry.get("initial_risk_usd")
            if risk is None:
                notional = entry.get("notional_usd")
                try:
                    ep = float(entry.get("entry_price") or 0)
                    sl_px = float(entry.get("stop_loss") or 0)
                except (TypeError, ValueError):
                    ep = sl_px = 0.0
                if notional is not None and ep > 0 and 0 < sl_px < ep:
                    sl_pct = (ep - sl_px) / ep
                    risk = round(float(notional) * sl_pct, 4)
            if risk is not None:
                return float(risk)
    except Exception:
        return None
    return None


def _build_close_record(
    state: dict,
    symbol: str,
    reason: str,
    pnl: float,
    ts: Optional[str] = None,
) -> dict:
    """真实 close 记录：在现有 pnl/realized_pnl/reason 字段旁并列
    initial_risk_usd 与 realized_r = pnl / 初始风险。初始风险取自该 symbol
    最近 open 记录（_open_record_risk_usd）；取不到（无匹配/旧记录信息不足）
    则不写新字段，记录与 batch1 完全一致 —— 向后兼容。"""
    rec = {
        "action": "close",
        "symbol": symbol,
        "reason": reason,
        "pnl": pnl,
        "realized_pnl": pnl,
        "time": ts or datetime.now(timezone.utc).isoformat(),
    }
    risk = _open_record_risk_usd(state, symbol)
    if risk is not None:
        rec["initial_risk_usd"] = round(risk, 4)
        rec["realized_r"] = round(pnl / risk, 4) if risk > 0 else None
    return rec


# ── Order execution ────────────────────────────────────────────────────────────

def _is_4130(e: Exception) -> bool:
    msg = str(e)
    return "-4130" in msg or "ReduceOnly Order is rejected" in msg or "residual" in msg.lower()


def _cancel_open_orders(ex: ccxt.Exchange, sym: str):
    try:
        for o in ex.fetch_open_orders(sym):
            try:
                ex.cancel_order(o["id"], sym)
            except Exception:
                pass
    except Exception:
        pass


def _place_bracket(
    ex: ccxt.Exchange,
    sym: str,
    qty: float,
    sl_px: Optional[float],
    tp_px: Optional[float],
    trailing_percent: Optional[float] = None,
) -> tuple[Optional[dict], Optional[dict]]:
    """
    Place STOP_MARKET + TAKE_PROFIT_MARKET together.

    ``sl_px=None`` places the TP leg only (TP-only mode for tight
    PERCENT_PRICE bands); ``tp_px=None`` alone is not used. On -4130/residual
    errors, cancel all residual orders and retry the whole bracket once.
    TP-only non-4130 failure is non-fatal (SL is already live).
    """
    sl_side = "sell"
    last_err: Optional[Exception] = None

    for _attempt in range(2):
        try:
            sl = None
            if sl_px is not None:
                sl = ex.create_order(
                    sym, "stop_market", sl_side, qty,
                    params={
                        "stopPrice": sl_px,
                        "reduceOnly": True,
                        "workingType": "MARK_PRICE",
                        "priceProtect": True,
                    },
                )
            try:
                if trailing_percent is not None:
                    tp = ex.create_trailing_percent_order(
                        sym, "market", sl_side, qty,
                        None, trailing_percent,
                        params={
                            "reduceOnly": True,
                            "workingType": "MARK_PRICE",
                            "priceProtect": True,
                        },
                    )
                else:
                    tp = ex.create_order(
                        sym, "take_profit_market", sl_side, qty,
                        params={
                            "stopPrice": tp_px,
                            "reduceOnly": True,
                            "workingType": "MARK_PRICE",
                            "priceProtect": True,
                        },
                    )
                return sl, tp
            except Exception as e:
                if _is_4130(e):
                    _cancel_open_orders(ex, sym)
                    last_err = e
                    continue
                sys.stderr.write(f"[warn] TP placement failed (SL remains): {e}\n")
                return sl, None
        except Exception as e:
            if _is_4130(e):
                _cancel_open_orders(ex, sym)
                last_err = e
                continue
            raise

    raise RuntimeError(f"SL/TP placement failed after residual retry: {last_err}")


def _find_order_by_client_id(
    ex: ccxt.Exchange, sym: str, client_id: str
) -> Optional[dict]:
    """Return the order placed under ``client_id``, or None if not found.

    Used for entry-order idempotency: after a network error/timeout on
    ``create_order``, the order may still have reached the exchange. We look it
    up by ``clientOrderId`` before falling back to any new market order so a
    retry can never double-fill.
    """
    for method_name in ("fetch_open_orders", "fetch_closed_orders", "fetch_orders"):
        method = getattr(ex, method_name, None)
        if method is None:
            continue
        try:
            orders = method(sym)
        except Exception:
            continue
        for o in orders or []:
            info = o.get("info", {}) or {}
            oid = info.get("clientOrderId") or o.get("clientOrderId")
            if oid == client_id:
                return o
    return None


def _protection_covered_qty(orders, fallback_qty: float) -> float:
    """Sum the notional/qty covered by protective (SL/TP/trailing) orders.

    Orders that report no quantity (some ccxt responses omit it) are assumed to
    cover ``fallback_qty`` — the size each bracket leg was requested for — so a
    missing field never triggers a false fail-safe close.
    """
    covered = 0.0
    for o in orders:
        if not o:
            continue
        qty = o.get("amount")
        if qty is None:
            qty = o.get("filled")
        if qty is None:
            covered += fallback_qty
        else:
            covered += abs(float(qty))
    return covered


def open_position(
    symbol: str,
    notional_usd: float,
    leverage: int,
    stop_loss_pct: float,
    take_profit_pct: float,
    use_trailing: bool = False,
    trailing_percent: Optional[float] = None,
    asset_class: str = "加密",
    monitor_only: bool = False,
) -> dict:
    ex = get_exchange()
    sym = to_ccxt_symbol(symbol)

    lev = leverage
    try:
        ex.set_leverage(lev, sym)
    except Exception as e:
        sys.stderr.write(f"[open] set_leverage warning: {e}\n")
        if asset_class != "加密":
            # TradFi brackets can reject the requested leverage; step down
            # 20 → 10 → 5 so the position still opens at a valid tier.
            for candidate in (20, 10, 5):
                if candidate == lev:
                    continue
                try:
                    ex.set_leverage(candidate, sym)
                    lev = candidate
                    sys.stderr.write(f"[open] set_leverage stepped down to {lev}x for {symbol}\n")
                    break
                except Exception:
                    continue

    ticker = ex.fetch_ticker(sym)
    price = float(ticker["last"] or ticker["close"] or 0)
    if price <= 0:
        raise ValueError(f"Could not determine price for {symbol}")

    qty_raw = notional_usd / price
    qty = float(ex.amount_to_precision(sym, qty_raw))
    if qty <= 0:
        raise ValueError(f"Computed quantity is zero for {symbol} notional={notional_usd}")

    # Entry: limit then market fallback. A stable clientOrderId makes the entry
    # idempotent — if create_order times out after the order already reached the
    # exchange, we reconcile by clientOrderId and only ever buy the unfilled
    # remainder, so a retry can never double-fill.
    client_id = f"autotrade-{symbol}-{int(time.time() * 1000)}"
    filled_qty = 0.0
    filled_cost = 0.0

    def _record_fill(order: dict):
        nonlocal filled_qty, filled_cost
        # Binance reports ``filled`` as 0.0 (not missing) for an unfilled order.
        # Falling back to the requested ``amount`` there would count an unfilled
        # limit order as fully filled: no market fallback is submitted and
        # ``filled_qty`` then describes a position that does not exist. Only
        # fall back when the exchange actually reports the order as filled.
        fq = float(order.get("filled") or 0)
        if fq <= 0 and str(order.get("status") or "").lower() in ("closed", "filled"):
            fq = float(order.get("amount") or 0)
        fc = float(order.get("cost") or 0) or (
            fq * float(order.get("average") or price)
        )
        filled_qty += fq
        filled_cost += fc

    try:
        limit_px = float(ex.price_to_precision(sym, price * 0.999))
        limit_order = ex.create_order(
            sym, "limit", "buy", qty, limit_px,
            params={"newClientOrderId": client_id},
        )
        time.sleep(3)
        order = ex.fetch_order(limit_order["id"], sym)
        _record_fill(order)

        if order["status"] != "closed":
            ex.cancel_order(limit_order["id"], sym)
            remaining = qty - filled_qty
            if remaining > 0:
                _record_fill(ex.create_order(sym, "market", "buy", remaining))
    except Exception as e:
        sys.stderr.write(
            f"[open] entry order raised ({e}); reconciling via clientOrderId\n"
        )
        existing = _find_order_by_client_id(ex, sym, client_id)
        if existing is not None:
            _record_fill(existing)
            if existing.get("status") != "closed":
                try:
                    ex.cancel_order(existing["id"], sym)
                except Exception:
                    pass
                remaining = qty - filled_qty
                if remaining > 0:
                    _record_fill(ex.create_order(sym, "market", "buy", remaining))
        else:
            # Legacy safety net: no clientOrderId record found, reconcile
            # against the actual position before any fallback market order.
            try:
                existing_qty = sum(
                    abs(float(p.get("contracts", 0) or 0))
                    for p in ex.fetch_positions([sym])
                )
            except Exception:
                existing_qty = 0.0
            filled_qty = existing_qty
            filled_cost = existing_qty * price
            remaining = qty - filled_qty
            if remaining > 0:
                _record_fill(ex.create_order(sym, "market", "buy", remaining))

    if filled_qty <= 0:
        raise ValueError(f"Entry produced zero filled quantity for {symbol}")

    open_price = filled_cost / filled_qty if filled_qty > 0 else price
    cost = filled_cost
    open_ts = int(time.time() * 1000)

    sl_px = None
    if not monitor_only:
        sl_px = float(ex.price_to_precision(sym, open_price * (1 - stop_loss_pct)))
    tp_px = float(ex.price_to_precision(sym, open_price * (1 + take_profit_pct)))

    try:
        sl_order, tp_order = _place_bracket(
            ex, sym, filled_qty, sl_px, tp_px,
            trailing_percent=(
                trailing_percent if use_trailing and not monitor_only else None
            ),
        )
        # Fail-safe: protective orders must cover the whole position. A short
        # SL/TP (e.g. partially placed bracket) would leave the position
        # exposed; close it instead of holding an unprotected position.
        protected_qty = _protection_covered_qty([sl_order, tp_order], filled_qty)
        if protected_qty + 1e-9 < filled_qty:
            raise RuntimeError(
                f"protection coverage {protected_qty} < position {filled_qty}"
            )
        try:
            actual_qty = sum(
                abs(float(p.get("contracts", 0) or 0))
                for p in ex.fetch_positions([sym])
            )
        except Exception:
            actual_qty = filled_qty
        tolerance = max(filled_qty * 0.01, 1e-8)
        if abs(actual_qty - filled_qty) > tolerance:
            raise RuntimeError(
                f"position quantity mismatch: expected {filled_qty}, actual {actual_qty}"
            )
    except Exception as e:
        # SL could not be verified: close the entry immediately.
        sys.stderr.write(f"[CRITICAL] SL placement failed for {symbol}: {e} - closing entry\n")
        try:
            positions = ex.fetch_positions([sym])
            close_qty = sum(
                abs(float(p.get("contracts", 0) or 0)) for p in positions
            )
            if close_qty <= 0:
                close_qty = filled_qty
            ex.create_order(sym, "market", "sell", close_qty, params={"reduceOnly": True})
        except Exception as ce:
            sys.stderr.write(f"[CRITICAL] emergency close also failed: {ce}\n")
        raise RuntimeError(f"SL failed for {symbol}: {e}") from e

    return {
        "symbol": symbol,
        "ccxt_symbol": sym,
        "side": "long",
        "entry_price": open_price,
        "notional_usd": cost,
        "quantity": filled_qty,
        "leverage": lev,
        "stop_loss": sl_px,
        "take_profit": tp_px,
        "open_ts_ms": open_ts,
        "time": datetime.now(timezone.utc).isoformat(),
    }


def close_position(symbol: str) -> int:
    ex = get_exchange()
    sym_ccxt = to_ccxt_symbol(symbol)
    close_ts = int(time.time() * 1000)

    try:
        positions = ex.fetch_positions([sym_ccxt])
    except Exception:
        positions = ex.fetch_positions()

    for p in positions:
        contracts = abs(float(p.get("contracts", 0) or 0))
        if contracts <= 0:
            continue
        close_dir = "sell" if p.get("side", "long") == "long" else "buy"

        _cancel_open_orders(ex, sym_ccxt)

        try:
            t = ex.fetch_ticker(sym_ccxt)
            lp = float(t["bid"] if close_dir == "sell" else t["ask"])
            lp = float(ex.price_to_precision(sym_ccxt, lp))
            lo = ex.create_order(
                sym_ccxt, "limit", close_dir, contracts, lp,
                params={"reduceOnly": True},
            )
            time.sleep(2)
            o_check = ex.fetch_order(lo["id"], sym_ccxt)
            if o_check["status"] != "closed":
                ex.cancel_order(lo["id"], sym_ccxt)
                raise Exception("limit close not filled")
        except Exception:
            ex.create_order(
                sym_ccxt, "market", close_dir, contracts,
                params={"reduceOnly": True},
            )

    return close_ts


# ── Paper mode (TradFi only, fully isolated from real state) ────────────────────

def load_paper_state() -> dict:
    """Paper state lives in its own file; never touches state.json/trade_log."""
    if PAPER_STATE_FILE.exists():
        try:
            data = json.loads(PAPER_STATE_FILE.read_text())
        except Exception:
            data = {}
    else:
        data = {}
    data.setdefault("positions", [])
    data.setdefault("trade_log", [])
    data.setdefault("opened_today", {"date": "", "symbols": []})
    return data


def save_paper_state(s: dict) -> None:
    PAPER_STATE_FILE.write_text(json.dumps(s, indent=2, default=str))


def _paper_open(opp: dict, model: str, phase: int) -> dict:
    """Record a paper (simulated) position from an accepted candidate.

    Entry price is the scanner mark price; exits are simulated with mark
    prices (see check_paper_exits). Paper entries never reach the real
    trade_log or opened_today, so reconcile.py/position_monitor are untouched.
    """
    ps = load_paper_state()
    today = cst_today()
    if ps["opened_today"].get("date") != today:
        ps["opened_today"] = {"date": today, "symbols": []}
    entry = float((opp.get("scanner_coin") or {}).get("mark_price") or 0)
    sl_pct = float(opp.get("stop_loss_pct") or 0)
    # 初始风险 = notional × SL%（风险优先定仓，与 position_params 一致）；
    # 离场时 R = pnl / initial_risk（batch1，P2-5）。
    initial_risk = round(opp["notional_usd"] * sl_pct, 4) if sl_pct > 0 else None
    rec = {
        "symbol": opp["symbol"],
        "asset_class": opp.get("asset_class") or "加密",
        "entry_price": entry,
        "initial_risk": initial_risk,
        "mfe_pct": 0.0,  # 开仓时零行程；之后每轮由 check_paper_exits 更新
        "mae_pct": 0.0,
        "notional_usd": opp["notional_usd"],
        "quantity": round(opp["notional_usd"] / entry, 8) if entry > 0 else 0.0,
        "leverage": opp.get("leverage"),
        "stop_loss_pct": opp.get("stop_loss_pct"),
        "take_profit_pct": opp.get("take_profit_pct"),
        "monitor_only": opp.get("monitor_only", False),
        "signal": opp.get("signal"),
        "tier": opp.get("tier"),
        "mode": opp.get("mode"),
        "score": opp.get("score"),
        "reason": opp.get("reason"),
        "model": model,
        "phase": phase,
        "open_ts_ms": int(time.time() * 1000),
        "time": datetime.now(timezone.utc).isoformat(),
    }
    ps["positions"].append(rec)
    ps["opened_today"]["symbols"].append(opp["symbol"])
    ps["trade_log"].append({
        "action": "open",
        "symbol": rec["symbol"],
        "asset_class": rec["asset_class"],
        "entry_price": rec["entry_price"],
        "initial_risk": initial_risk,
        "notional_usd": rec["notional_usd"],
        "leverage": rec["leverage"],
        "stop_loss_pct": rec["stop_loss_pct"],
        "take_profit_pct": rec["take_profit_pct"],
        "monitor_only": rec["monitor_only"],
        "signal": rec["signal"],
        "tier": rec["tier"],
        "mode": rec["mode"],
        "score": rec["score"],
        "reason": rec["reason"],
        "time": rec["time"],
    })
    save_paper_state(ps)
    return rec


def _paper_exit_reason(
    pos: dict, mark: float, funding_now: float, score_now: Optional[float]
) -> Optional[str]:
    """Simulated exit: SL / TP / emergency / extreme funding / TradFi 时间上限 / score decay.

    2026-09-22（阶段1 A 方案）：**TradFi（美股/商品）不再用 score decay 退出。**
    实证：纸面 24/24 笔全部由 score decay 平仓、0 笔触及 SL/TP，中位持仓仅 2.0h；
    同一参数需 26.8h 走完（8045 样本：2h 期望 -0.0963%/笔 → 48h +0.1219%/笔）。
    score 是资金费率套利分，对 funding≈0 的 TradFi 与「交易是否在赚钱」无关，
    拿它当退出条件等于随机退出；且入场有 trend 豁免、退出没有（不对称）。
    改为「SL / TP + 时间上限」。**加密仍保留 score decay**（该机制对加密有效）。
    ``TRADFI_SCORE_EXIT=on`` 可恢复旧行为。
    """
    entry = float(pos.get("entry_price") or 0)
    if entry <= 0 or mark <= 0:
        return None
    pnl_pct = (mark - entry) / entry
    sl = float(pos.get("stop_loss_pct") or 0)
    tp = float(pos.get("take_profit_pct") or 0)
    if not pos.get("monitor_only") and sl > 0 and pnl_pct <= -sl:
        return f"paper SL hit {pnl_pct:.1%}"
    if tp > 0 and pnl_pct >= tp:
        return f"paper TP hit {pnl_pct:.1%}"
    if pnl_pct <= -EMERGENCY_LOSS_PCT:
        return f"paper emergency close {pnl_pct:.1%}"
    if funding_now > EXTREME_FUNDING_EXIT:
        return f"paper extreme funding {funding_now:.2%}"

    cls = pos.get("asset_class") or "加密"
    if cls in TRADFI_CLASSES:
        # TradFi：时间上限兜底；score decay 仅在显式开关打开时生效。
        if TRADFI_MAX_HOLD_HOURS > 0:
            open_ms = pos.get("open_ts_ms")
            if open_ms:
                held_h = (time.time() * 1000 - float(open_ms)) / 3_600_000.0
                if held_h >= TRADFI_MAX_HOLD_HOURS:
                    return (
                        f"paper tradfi time limit {held_h:.1f}h "
                        f">= {TRADFI_MAX_HOLD_HOURS:.0f}h"
                    )
        if TRADFI_SCORE_EXIT and score_now is not None:
            min_score = MIN_SCORE_BY_CLASS.get(cls, MIN_SCORE)
            if score_now < min_score:
                return f"paper score decay {score_now:.1f} < {min_score}"
        return None

    if score_now is not None:
        min_score = MIN_SCORE_BY_CLASS.get(cls, MIN_SCORE)
        if score_now < min_score:
            return f"paper score decay {score_now:.1f} < {min_score}"
    return None


def check_paper_exits(coins: list[dict]) -> int:
    """Simulate exits for paper positions using feed mark prices.

    Returns the number of closed positions. Positions without a fresh mark
    price in the feed are kept for the next cycle.
    """
    ps = load_paper_state()
    prices = {c.get("symbol"): c for c in coins}
    closed = 0
    remaining = []
    for pos in ps.get("positions", []):
        coin = prices.get(pos.get("symbol"))
        mark = float((coin or {}).get("mark_price") or 0)
        funding_now = float((coin or {}).get("funding_rate") or 0)
        score_now = (coin or {}).get("score")
        entry = float(pos.get("entry_price") or 0)
        # ── 纸面 MFE/MAE（batch1，P2-5）────────────────────────
        # 每轮用 feed mark 更新 mfe_pct/mae_pct（相对 entry）。旧条目无此字段：
        # 首次见到 mark 时用当前 pnl_pct 初始化，向后兼容不崩。
        if entry > 0 and mark > 0:
            pnl_pct_now = (mark - entry) / entry
            cur_mfe = pos.get("mfe_pct")
            cur_mae = pos.get("mae_pct")
            pos["mfe_pct"] = round(
                max(cur_mfe if cur_mfe is not None else pnl_pct_now, pnl_pct_now), 6
            )
            pos["mae_pct"] = round(
                min(cur_mae if cur_mae is not None else pnl_pct_now, pnl_pct_now), 6
            )
        reason = _paper_exit_reason(pos, mark, funding_now, score_now) if coin else None
        if reason:
            pnl = (
                (mark - entry) / entry * float(pos.get("notional_usd") or 0)
                if entry > 0 else 0.0
            )
            # R = pnl / 初始风险；旧条目无 initial_risk → 用 notional×SL 反推。
            risk = float(pos.get("initial_risk") or 0.0)
            if risk <= 0:
                risk = float(pos.get("notional_usd") or 0) * float(
                    pos.get("stop_loss_pct") or 0
                )
            realized_r = round(pnl / risk, 4) if risk > 0 else None
            open_ms = pos.get("open_ts_ms")
            duration_sec = (
                round((time.time() * 1000 - float(open_ms)) / 1000.0, 1)
                if open_ms else None
            )
            ps["trade_log"].append({
                "action": "close",
                "symbol": pos.get("symbol"),
                "asset_class": pos.get("asset_class"),
                "reason": reason,
                "exit_reason": reason,
                "exit_price": mark,
                "pnl": round(pnl, 4),
                "realized_pnl": round(pnl, 4),
                "realized_r": realized_r,
                "mfe_pct": pos.get("mfe_pct"),
                "mae_pct": pos.get("mae_pct"),
                "duration_sec": duration_sec,
                "time": datetime.now(timezone.utc).isoformat(),
            })
            closed += 1
        else:
            remaining.append(pos)
    ps["positions"] = remaining
    save_paper_state(ps)
    return closed


def open_opportunity(opp: dict, state: dict, model: str, phase: int) -> tuple[dict, bool]:
    """Execute a verified candidate; returns (result, is_paper).

    Crypto always takes the real order path — PAPER_MODE never applies to it.
    TradFi candidates go paper while PAPER_MODE is on; their entries are
    recorded in paper_state.json only (real state/trade_log untouched).
    """
    if should_go_paper(opp):
        return _paper_open(opp, model, phase), True

    result = open_position(
        opp["symbol"],
        opp["notional_usd"],
        opp["leverage"],
        opp["stop_loss_pct"],
        opp["take_profit_pct"],
        use_trailing=opp.get("use_trailing", False),
        trailing_percent=opp.get("trailing_percent"),
        asset_class=opp.get("asset_class") or "加密",
        monitor_only=opp.get("monitor_only", False),
    )
    state["daily_trades"] = state.get("daily_trades", 0) + 1
    opened = state.get("opened_today", {}).get("symbols", [])
    opened.append(opp["symbol"])
    state.setdefault("opened_today", {})["symbols"] = opened
    state.setdefault("trade_log", []).append({
        "action": "open",
        "symbol": opp["symbol"],
        "asset_class": opp.get("asset_class") or "加密",
        "tier": opp.get("tier"),
        "signal": opp.get("signal"),
        "mode": opp.get("mode"),
        "notional_usd": opp["notional_usd"],
        "margin_usd": opp["margin_usd"],
        "leverage": result.get("leverage"),
        "entry_price": result.get("entry_price"),
        "stop_loss": result.get("stop_loss"),
        "take_profit": result.get("take_profit"),
        # batch2: 初始风险 = notional × sl_pct（与 close 记录 realized_r 同口径）。
        "initial_risk_usd": _opp_initial_risk_usd(opp),
        "open_ts_ms": result.get("open_ts_ms"),
        "model": model,
        "phase": phase,
        "reason": opp.get("reason"),
        "time": datetime.now(timezone.utc).isoformat(),
    })
    return result, False


# ── Scanner feed ───────────────────────────────────────────────────────────────

def get_scanner_top(n: int = 30) -> list[dict]:
    try:
        r = requests.get(SCANNER_URL, timeout=10)
        payload = r.json()
        if isinstance(payload, list):
            return payload[:n]
        return payload.get("data", [])[:n]
    except Exception as e:
        sys.stderr.write(f"[scanner] get_scanner_top: {e}\n")
        return []


def get_balance() -> float:
    b = get_exchange().fetch_balance()
    return float((b.get("USDT") or {}).get("free", 0) or 0)


def get_account_equity() -> float:
    """保证金权益（钱包余额 + 未实现盈亏），用于风险 sizing 与熔断。

    ccxt 对 binanceusdm 把 ``USDT.total`` 映射为 ``totalMarginBalance``，该值
    本身已含未实现盈亏；旧实现在此基础上再叠加一次 ``unrealizedPnl``，导致基数
    虚高（实测约 +4%）。此处直接取保证金权益，不再二次相加。
    """
    b = get_exchange().fetch_balance()
    info = b.get("info") or {}
    usdt = b.get("USDT") or {}
    equity = float(info.get("totalMarginBalance") or 0)
    if equity <= 0:
        equity = float(usdt.get("total") or 0)
    if equity <= 0:
        equity = float(usdt.get("free") or 0)
    return equity


def get_active_positions() -> list[dict]:
    raw = get_exchange().fetch_positions()
    return [p for p in raw if abs(float(p.get("contracts", 0) or 0)) > 0]


def _bot_owned_symbols(positions: list[dict], state: dict) -> set:
    """Live positions the bot itself opened (binance-style symbols).

    A live symbol is bot-owned iff its LATEST trade_log entry is an ``open``
    within BOT_OWNERSHIP_MAX_OPEN_AGE_DAYS (default 7, aligned with the
    exchange income window reconcile.py backfills from). A later ``close`` —
    including exchange TP/SL backfilled by reconcile.py — marks it no longer
    bot-owned. Symbols with no trade_log entry, a close/abort as their latest
    entry, or only an ancient dangling open (closed on the exchange long ago
    without a logged close, current position being a manual re-open) are
    manual/untracked (user-operated): they never count against bot slots or
    per-class bot caps. Manual positions DO still count toward the hard
    TOTAL_POSITION_LIMIT on all live positions. An open with an unparseable
    timestamp is treated as bot-owned (conservative: errs toward using a bot
    slot rather than risking the bot over-opening real positions).
    """
    now = datetime.now(timezone.utc)
    latest: dict = {}
    for e in state.get("trade_log", []) or []:
        act = e.get("action")
        if act not in ("open", "close"):
            continue
        sym = str(e.get("symbol", ""))
        dt = None
        if act == "open" and e.get("time"):
            try:
                dt = datetime.fromisoformat(
                    str(e["time"]).replace("Z", "+00:00")
                )
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                dt = None
        latest[sym] = (act, dt)
    out: set = set()
    for p in positions or []:
        sym = to_binance_symbol(p.get("symbol", ""))
        act, dt = latest.get(sym, (None, None))
        if act != "open":
            continue
        if dt is None or (
            now - dt
        ).total_seconds() <= BOT_OWNERSHIP_MAX_OPEN_AGE_DAYS * 86400:
            out.add(sym)
    return out


# ── Main loop ──────────────────────────────────────────────────────────────────

def run():
    state = load_state()
    balance = get_account_equity()
    reset_daily(state, balance)
    reset_weekly(state, balance)
    recalculate_daily_loss(state)

    model, phase = determine_model_and_phase(state, balance)
    model_cfg = RISK_MODELS[model]
    positions = get_active_positions()
    coins = get_scanner_top(30)
    # Class gate on the feed: with AUTOTRADE_ENABLE_TRADFI=off (default) only
    # crypto rows reach the candidate loop — the crypto flow is unchanged.
    coins = [c for c in coins if class_allowed(c.get("asset_class") or "加密")]
    trend_mode = market_trend_enabled()

    if not coins:
        print("[autotrade] No scanner data - aborting")
        return

    # Step 1: exits.
    # 归属过滤（2026-09-22）：**只平 bot 自己开的仓**。此前本循环遍历**全部**持仓，
    # 会把用户手工开的仓一并市价平掉 —— 开仓槽位有 _bot_owned_symbols() 正确排除
    # 手工仓，但退出路径没有，与「bot 槽位 + 手工仓并存」的设计冲突。
    # 判定口径与开仓槽位完全一致（trade_log 最近一条 open 且未过期）。
    # ★ 不用 clientOrderId 前缀判定：交易所订单历史是**无时间界**的，bot 数天前
    #   在同一 symbol 上的历史订单会让「用户刚手工新开的仓」看起来像 bot 仓，
    #   反而把这个 bug 引回来。trade_log 口径天然带开仓时间，是正确信号。
    bot_owned = _bot_owned_symbols(positions, state)
    for pos in positions:
        raw_sym = to_binance_symbol(pos.get("symbol", ""))
        if raw_sym not in bot_owned:
            print(
                f"[autotrade] SKIP CLOSE {raw_sym}: not bot-owned "
                f"(manual/untracked position — left untouched)"
            )
            continue
        try:
            should_close, reason = check_exit(pos, coins, state)
        except Exception as e:
            sys.stderr.write(f"[exit-check] {raw_sym}: {e}\n")
            continue

        if should_close:
            print(f"[autotrade] CLOSE {raw_sym}: {reason}")
            try:
                close_ts = close_position(raw_sym)
                # 同日不重开冷却：在 PnL 查询之前记录，PnL 失败也不会漏记。
                mark_closed_today(state, raw_sym)
                open_ts = int(pos.get("_open_ts_ms", close_ts - 3_600_000))
                rpnl = fetch_realized_pnl(raw_sym, since_ms=open_ts)
                print(f"[autotrade] realized PnL {raw_sym}: ${rpnl:.4f}")

                if rpnl < 0:
                    state["consecutive_losses"] = state.get("consecutive_losses", 0) + 1
                    state["daily_loss"] = state.get("daily_loss", 0.0) + abs(rpnl)
                    if state.get("model") == "defensive":
                        state["_defensive_wins"] = 0
                else:
                    state["consecutive_losses"] = 0
                    if state.get("model") == "defensive":
                        state["_defensive_wins"] = state.get("_defensive_wins", 0) + 1

                state["trade_log"].append(_build_close_record(
                    state, raw_sym, reason, rpnl
                ))
            except Exception as e:
                sys.stderr.write(f"[close] {raw_sym} failed: {e}\n")

    positions = get_active_positions()

    # Paper exits: TradFi paper positions are simulated against fresh mark
    # prices from the full feed. They never touch real positions or state.
    if PAPER_MODE and AUTOTRADE_ENABLE_TRADFI:
        try:
            paper_feed = get_scanner_top(10000)
        except Exception:
            paper_feed = coins
        closed_paper = check_paper_exits(paper_feed)
        if closed_paper:
            print(f"[autotrade] paper exits: {closed_paper}")

    # Step 2: circuit breaker.
    if check_circuit_breaker(state, balance):
        print("[autotrade] Circuit breaker - daily loss cap hit. Stopped for today.")
        save_state(state)
        return

    # Step 3: position slots. Bot slots count ONLY bot-owned positions (live
    # symbols whose latest trade_log entry is an open); manual/untracked
    # positions never consume them. TOTAL_POSITION_LIMIT is a hard ceiling on
    # ALL live positions (bot-owned + manual): e.g. 4 bot-auto + 4 manual = 8.
    bot_owned = _bot_owned_symbols(positions, state)
    total_live = len(positions)
    if total_live >= TOTAL_POSITION_LIMIT:
        print(
            f"[autotrade] {total_live}/{TOTAL_POSITION_LIMIT} total positions "
            f"({len(bot_owned)} bot + {total_live - len(bot_owned)} manual) - "
            f"account full, no new entry"
        )
        save_state(state)
        return
    if len(bot_owned) >= MAX_POSITIONS:
        names = sorted(to_binance_symbol(p["symbol"]) for p in positions)
        print(
            f"[autotrade] {len(bot_owned)}/{MAX_POSITIONS} bot slots filled "
            f"({', '.join(names)}) - no new entry"
        )
        save_state(state)
        return

    # Step 4: scan for entry.
    held = [to_binance_symbol(p["symbol"]) for p in positions]
    opened_today = state.get("opened_today", {}).get("symbols", [])
    # 同日不重开保护（生产热修移植）：真实平仓后记录到 state.closed_today，
    # 当日不再开同一标的；纸面候选走独立状态，不受真实 closed_today 影响。
    closed_today = state.get("closed_today", {}).get("symbols", [])
    # Symbol → class map for held positions (exchangeInfo authoritative, feed
    # fallback) — drives the per-class slot cap.
    symbol_class = {c.get("symbol"): c.get("asset_class") or "加密" for c in coins}
    try:
        import funding_scanner as _fs
        symbol_class.update(_fs.fetch_binance_asset_classes())
    except Exception:
        pass
    held_classes = {s: symbol_class.get(s, "加密") for s in held}
    # Paper state is fully isolated from the real state: paper candidates check
    # paper slots + paper opened_today, and paper entries never land in the
    # real trade_log (reconcile.py/position_monitor stay untouched).
    paper = (
        load_paper_state() if (PAPER_MODE and AUTOTRADE_ENABLE_TRADFI)
        else {"positions": [], "trade_log": [], "opened_today": {"date": "", "symbols": []}}
    )
    # Daily rollover for the paper opened_today (isolated from the real one).
    _ptoday = cst_today()
    if paper.get("opened_today", {}).get("date") != _ptoday:
        paper["opened_today"] = {"date": _ptoday, "symbols": []}
    paper_held = [p.get("symbol") for p in paper.get("positions", [])]
    paper_opened = paper.get("opened_today", {}).get("symbols", [])
    paper_class_used: dict = {}
    for p in paper.get("positions", []):
        pc = p.get("asset_class") or "加密"
        paper_class_used[pc] = paper_class_used.get(pc, 0) + 1

    candidates = []

    def _log_final(cand, decision: str, reason: str, metrics: Optional[dict] = None):
        """run 级最终决策记录（stage=final），与 analyze 的 entry 记录配套。
        同一 symbol 若既有 entry 又有 final，final 即真结局（open/paper_open/
        reject+mcp/tv/validate/abort）。metrics（batch3 组合快照）非空时并入。
        """
        rec = {
            "ts_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "stage": "final",
            "symbol": cand.get("symbol") if isinstance(cand, dict) else str(cand),
            "decision": decision,
            "reason": reason,
        }
        if isinstance(cand, dict):
            rec["asset_class"] = cand.get("asset_class") or "加密"
            rec["tier"] = cand.get("tier")
            rec["mode"] = cand.get("mode")
            rec["score"] = cand.get("score")
            if metrics:
                rec.update({k: metrics[k] for k in (
                    "portfolio_risk_usd", "candidate_risk_usd", "budget_usd",
                    "daily_cap_usd", "realized_loss_usd", "unreal_loss_usd",
                    "heat_usd", "same_direction_count", "direction",
                ) if metrics.get(k) is not None})
        _decision_log_append(rec)

    for coin in coins:
        cls = coin.get("asset_class") or "加密"
        is_paper = should_go_paper(coin)
        if is_paper:
            cap = MAX_POSITIONS_PER_CLASS.get(cls, MAX_POSITIONS)
            if paper_class_used.get(cls, 0) >= cap:
                sys.stderr.write(
                    f"[skip] {coin.get('symbol', '')} - paper {cls} slots full "
                    f"({paper_class_used.get(cls, 0)}/{cap})\n"
                )
                continue
        opp, skips = analyze_opportunity(
            coin,
            held + (paper_held if is_paper else []),
            paper_opened if is_paper else opened_today,
            balance,
            model_cfg["risk_pct"],
            trend_mode,
            closed_today=closed_today if not is_paper else [],
            held_classes=held_classes,
            held_bot=bot_owned,
        )
        if opp:
            opp["paper"] = is_paper
            candidates.append(opp)
        elif skips:
            sys.stderr.write(f"[skip] {coin.get('symbol', '')} - {', '.join(skips)}\n")
        else:
            sys.stderr.write(f"[skip] {coin.get('symbol', '')} - NO_REASON\n")

    candidates.sort(key=lambda o: o["score"], reverse=True)
    trend_before = sum(1 for c in candidates if c.get("mode") == "trend")
    candidates = tv_filter.apply_trend_filter(candidates)
    trend_after = sum(1 for c in candidates if c.get("mode") == "trend")
    if trend_before or trend_after:
        sys.stderr.write(
            f"[tv_filter] trend candidates {trend_before} -> {trend_after}\n"
        )
    if not candidates:
        print("[autotrade] No qualified candidates")
        save_state(state)
        return

    if MCP_VERIFY_ENABLED:
        best = None
        for cand in candidates[:MCP_VERIFY_MAX]:
            ok_verify, reason_verify, _ = mcp_verify.verify_candidate(
                cand, cand.get("scanner_coin", {})
            )
            if ok_verify:
                best = cand
                sys.stderr.write(
                    f"[mcp] {cand['symbol']} verified: {reason_verify}\n"
                )
                break
            print(f"[autotrade] MCP REJECT {cand['symbol']}: {reason_verify}")
            _log_final(cand, "reject", f"mcp_verify: {reason_verify}")
        if best is None:
            print("[autotrade] No qualified candidates after MCP verification")
            save_state(state)
            return
    else:
        best = candidates[0]

    # batch3 组合快照（供 decision_log 与开仓前硬门共用）。候选风险 = 初始风险
    # USD = notional×sl_pct（与开仓/平仓记录同口径）；direction 由 opp 的
    # buy/sell 映射（当前策略恒 buy=long）。
    _cand_dir = (
        "long" if str(best.get("direction") or "buy").lower() in ("buy", "long")
        else "short"
    )
    _cand_risk = _opp_initial_risk_usd(best)
    if _cand_risk is None:
        _cand_risk = balance * model_cfg["risk_pct"]
    _g_ok, _g_reason, _pfx = portfolio_gate_check(
        state, balance, model_cfg, positions, _cand_risk, _cand_dir
    )

    ok, reason = validate_trade(state, balance, best["margin_usd"])
    if not ok:
        print(f"[autotrade] REJECT {best['symbol']}: {reason}")
        _log_final(best, "reject", f"validate_trade: {reason}", _pfx)
        save_state(state)
        return

    # batch3 组合级硬门（开新仓前）：只停新增仓、不强平；realized 硬熔断保持
    # 原状（此处不动 state.stopped / 平仓路径）。纸面候选（TradFi）不消耗真实
    # 资金 → 跳过 gate，纸面样本照常积累（decision_log 仍记组合快照）。
    if not best.get("paper") and not _g_ok:
        print(f"[autotrade] REJECT {best['symbol']}: portfolio gate {_g_reason}")
        _log_final(best, "reject", f"portfolio_gate: {_g_reason}", _pfx)
        save_state(state)
        return

    print(
        f"[autotrade] OPEN {best['symbol']} LONG [{best['mode']}:{best['tier']}] "
        f"notional=${best['notional_usd']:.0f} margin=${best['margin_usd']:.2f} "
        f"lev={best['leverage']}x SL={best['stop_loss_pct']:.1%} "
        f"TP={best['take_profit_pct']:.1%} | {best['reason']}"
    )

    try:
        result, opened_paper = open_opportunity(best, state, model, phase)
        _log_final(
            best, "paper_open" if opened_paper else "open",
            "opened" + (" (paper)" if opened_paper else ""), _pfx,
        )
    except RuntimeError as e:
        print(f"[autotrade] ABORT {best['symbol']}: {e}")
        _log_final(best, "reject", f"abort: {e}", _pfx)
        if best.get("paper"):
            paper["trade_log"].append({
                "action": "abort",
                "symbol": best["symbol"],
                "reason": str(e),
                "time": datetime.now(timezone.utc).isoformat(),
            })
            save_paper_state(paper)
        else:
            state["trade_log"].append({
                "action": "abort",
                "symbol": best["symbol"],
                "reason": str(e),
                "time": datetime.now(timezone.utc).isoformat(),
            })

    # Step 5: summary.
    positions = get_active_positions()
    bot_owned = _bot_owned_symbols(positions, state)
    unreal = sum(float(p.get("unrealizedPnl", 0) or 0) for p in positions)
    print(
        f"[autotrade] Done | Phase:{phase} Model:{model} | "
        f"Bal=${balance:.2f} | Pos={len(positions)}/{TOTAL_POSITION_LIMIT} "
        f"(bot {len(bot_owned)}/{MAX_POSITIONS}) | "
        f"UnrealPnL=${unreal:.2f} (indicative only) | "
        f"DailyLoss=${state.get('daily_loss', 0):.2f} | "
        f"LossStreak:{state.get('consecutive_losses', 0)}"
    )
    save_state(state)


if __name__ == "__main__":
    run()
