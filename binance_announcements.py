#!/usr/bin/env python3
"""
Binance official announcement reader for the funding-rate scanner.

Fetches recent announcements from Binance's public CMS API (no auth required),
classifies each one as bullish / bearish / neutral (with a ``critical`` flag and
``trade_allowed`` decision), and merges the result into every scanner row.

Severe bearish events (delisting, settlement, contract removal/adjustment, risk
warning, margin/leverage adjustment) set ``critical=True`` and
``trade_allowed=False``.  autotrade uses those fields to block new entries.

Design goals:
  * Never crash the scanner — every network path is wrapped and degrades to "no
    announcements" (which means ``trade_allowed=True``, i.e. no false blocks).
  * Light on Binance: only the relevant catalog pages are fetched (1-2 pages
    each) and article bodies are fetched only for announcements that look
    futures-relevant, capped at a small number per cache window.
  * Cached in memory + on disk (15 min TTL) so the async and sync workers do not
    re-hit the API on every scan.
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timezone

import requests

# ── Binance CMS API (public, no auth) ───────────────────────────────
CMS_CATALOG_URL = "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query"
CMS_DETAIL_URL = "https://www.binance.com/bapi/composite/v1/public/cms/article/detail/query"

# (name, catalogId, pages_to_fetch). Catalog IDs confirmed against the CMS API:
#   161 = Delisting, 49 = Latest Binance News, 157 = Maintenance Updates
RELEVANT_CATALOGS = [
    ("delisting", 161, 2),
    ("news", 49, 1),
    ("maintenance", 157, 1),
]

USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) FundingScanner/2.0"
REQUEST_TIMEOUT = 10
MAX_DETAIL_FETCHES = 8
CACHE_TTL_SECONDS = 900  # 15 minutes
MAX_ANNOUNCEMENT_AGE_DAYS = 30  # ignore announcements older than this

WORKDIR = os.path.dirname(os.path.abspath(__file__))
DISK_CACHE_FILE = os.path.join(WORKDIR, ".announcements_cache.json")

# ── Text classification ─────────────────────────────────────────────
# Severe bearish patterns. Order matters only for the category label priority.
CRITICAL_PATTERNS = [
    ("delisting", re.compile(r"delist")),
    ("settlement", re.compile(r"settle")),
    ("removal", re.compile(r"\bremove\b|\bremoval\b|\bremoved\b")),
    ("contract adjustment", re.compile(r"contract\s+adjust|contract\s+migration|contract\s+switch|adjust\s+.*contract")),
    ("risk warning", re.compile(r"risk\s+warning|risk\s+alert|risk\s+control")),
    ("margin/leverage adjustment", re.compile(
        r"leverage\s+adjust|reduce\s+leverage|adjust\s+leverage|leverage\s+reduc|"
        r"margin\s+adjust|margin\s+tier|position\s+limit|reduce\s+maximum\s+leverage")),
]

BULLISH_PATTERNS = [
    re.compile(r"will\s+list|\blisting\b|launch|new\s+trading\s+pair|now\s+available|"
               r"add\s+support|resume|re-?list"),
]

# Announcements that are clearly about spot/margin books only (not futures)
# should not block a futures symbol unless the title also mentions futures terms.
SPOT_ONLY_HINTS = (
    "spot trading pair", "spot trading pairs", "margin trading pair",
    "margin trading pairs", "margin and loan", "binance loans", "cross margin",
    "isolated margin", "binance alpha", "loans",
)
FUTURES_SPECIFIC_HINTS = (
    "futures", "perpetual", "contract", "usdⓢ-m", "usd-m", "coin-m",
    "funding rate", "funding", "mark price", "position limit",
    "settle", "settlement", "leverage", "margin tier",
)

# Tokens that are never treated as bare coin symbols.
STOP_TOKENS = {
    "BINANCE", "FUTURES", "WILL", "ON", "THE", "AND", "NOTICE", "OF", "SPOT",
    "MARGIN", "LOAN", "TRADING", "PAIR", "PAIRS", "PERPETUAL", "CONTRACT",
    "CONTRACTS", "USD", "USDT", "USDC", "BUSD", "FDUSD", "USDS", "BNB", "BTC",
    "ETH", "DELIST", "DELISTING", "DELISTED", "REMOVE", "REMOVAL", "REMOVED",
    "SETTLE", "SETTLEMENT", "FOR", "TO", "FROM", "ALL", "NEW", "LISTING",
    "LIST", "LAUNCH", "SUPPORT", "SUPPORTS", "ADD", "ADDS", "UPDATED", "UPDATE",
    "UPDATES", "ANNOUNCEMENT", "ANNOUNCEMENTS", "FELLOW", "BINANCIANS",
    "COMPLETES", "COMPLETE", "GENERAL", "EXCHANGE", "PRODUCTS", "SERVICES",
    "REGION", "NOT", "AVAILABLE", "IS", "ARE", "WE", "OUR", "THIS", "WITH",
    "PERIODICALLY", "REVIEW", "ASSET", "DIGITAL", "REVIEWS", "IMPORTANT",
    "RATE", "RATES", "FUNDING", "SCHEDULED", "UPGRADE", "STOCK", "STOCKS",
    "NETWORK", "WALLET", "MAINTENANCE", "EARN", "YIELD", "ARENA", "WEEK",
    "OFFERS", "REWARDS", "TIME", "LIMITED", "LEVERAGE", "PORTFOLIO",
    "SELECTED", "UNDER", "TICK", "SIZE", "MULTIPLE", "HARD", "FORK",
    "UP", "HOLD", "HOLDINGS", "SECURITIES", "DIVIDEND", "EURO", "EUR",
    "STABLE", "STABLECOIN", "DISCONTINUE", "DISCONTINUATION", "SUSPEND",
}

# Listing/delisting verbs — bare coin symbols are only extracted from titles
# that use one of these, so English prose in article bodies is never mistaken
# for a ticker.
LIST_CONTEXT_RE = re.compile(
    r"delist|list|listing|remove|removal|settle|settlement|add|launch|suspend",
    re.IGNORECASE,
)

# ── Symbol extraction ───────────────────────────────────────────────
# Quoted futures/spot symbols, e.g. STORJUSDT, 1000PEPEUSDT, ETHUSDC, BTCUSDT.
QUOTED_SYMBOL_RE = re.compile(
    r"\b(\d{0,3}[A-Z]{2,15}(?:USDT|USDC|BUSD|FDUSD|USDS|BTC|ETH|BNB))\b"
)

DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
EVENT_TIME_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})\s*(?:\(?\s*UTC\s*\)?)?", re.IGNORECASE
)


def _http_get_json(url, params=None, timeout=REQUEST_TIMEOUT):
    """GET a Binance CMS endpoint with a short retry/backoff. Raises on failure."""
    last_err = None
    for attempt in range(3):
        try:
            resp = requests.get(
                url, params=params, timeout=timeout,
                headers={"User-Agent": USER_AGENT},
            )
            if resp.status_code == 429:
                # Rate limited — back off longer and keep trying.
                last_err = RuntimeError(f"429 rate limited: {url}")
                time.sleep(2 * (attempt + 1))
                continue
            resp.raise_for_status()
            return resp.json()
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(1.0 * (attempt + 1))
    raise last_err


def _body_to_text(body_str):
    """Binance article bodies are string-encoded JSON rich text. Extract plain text."""
    if not body_str:
        return ""
    try:
        data = json.loads(body_str)
    except (TypeError, ValueError):
        return str(body_str)

    parts = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("node") == "text":
                parts.append(node.get("text", "") or "")
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    return "\n".join(p for p in parts if p)


def _to_base(symbol):
    """Normalize STORJUSDT / STORJ/USDT / STORJ to the base asset STORJ."""
    s = str(symbol or "").upper().replace("/", "")
    for quote in ("USDT", "USDC", "BUSD", "FDUSD", "USDS", "BTC", "ETH", "BNB"):
        if s.endswith(quote) and len(s) > len(quote):
            return s[: -len(quote)]
    return s


def _extract_symbols(title, body=""):
    """Extract base-asset symbols (e.g. STORJ) from a title + plain-text body.

    Quoted symbols (e.g. STORJUSDT) are taken from both title and body — they
    are precise.  Bare tickers (e.g. ``ICX`` in "Delist ICX, SCRT, STORJ") are
    only taken from the title and only when a listing/delisting verb is present,
    so free-form article prose never pollutes the symbol map.
    """
    found = set()

    # 1) Quoted symbols with a quote asset — precise, safe from title + body.
    for token in QUOTED_SYMBOL_RE.findall(f"{title} {body}".upper()):
        found.add(_to_base(token))

    # 2) Bare uppercase tokens only from list/delist/settle style titles.
    if LIST_CONTEXT_RE.search(title):
        for token in re.findall(r"[A-Z0-9]{2,}", title.upper()):
            if token in STOP_TOKENS:
                continue
            if re.fullmatch(r"\d+", token):
                continue
            if re.search(r"[A-Z]", token) and 2 <= len(token) <= 10:
                found.add(token)

    return sorted(found)


def _looks_futures_relevant(title):
    """Whether a title is worth an extra detail request (symbol or futures term)."""
    if _extract_symbols(title):
        return True
    low = title.lower()
    return any(h in low for h in FUTURES_SPECIFIC_HINTS)


def _parse_event_time(text):
    """Return an event time string like '2026-08-26 09:00 UTC' or a bare date."""
    m = EVENT_TIME_RE.search(text)
    if m:
        return f"{m.group(1)} {m.group(2)} UTC"
    m = DATE_RE.search(text)
    if m:
        return m.group(1)
    return None


def _classify(title, body=""):
    """Classify an announcement → (impact, critical, category, trade_allowed).

    Keywords are matched against the full title + body, but the spot/margin-only
    downgrade is decided on the *title* alone — margin/loan delisting articles use
    the same vocabulary ("leverage", "margin tier", ...) in their bodies, so the
    body must not flip a spot notice into a futures block.
    """
    text = f"{title}\n{body}".lower()
    title_low = title.lower()

    critical_categories = [cat for cat, pat in CRITICAL_PATTERNS if pat.search(text)]
    is_bullish = any(pat.search(text) for pat in BULLISH_PATTERNS)

    if critical_categories:
        spot_only = any(h in title_low for h in SPOT_ONLY_HINTS) and not any(
            h in title_low for h in FUTURES_SPECIFIC_HINTS
        )
        if spot_only:
            # Spot/margin-only removal notices are not a futures contract event.
            return "neutral", False, "spot/margin-only notice", True

        category = critical_categories[0]
        return "bearish", True, category, False

    if is_bullish:
        return "bullish", False, "listing/support", True

    return "neutral", False, "general news", True


def _event_ts(event_time_str):
    """Parse an event-time string back to a UTC epoch for recency filtering."""
    if not event_time_str:
        return None
    m = re.match(r"(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})", event_time_str)
    if m:
        try:
            dt = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M")
            return dt.replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            pass
    m = re.match(r"(\d{4}-\d{2}-\d{2})", event_time_str)
    if m:
        try:
            dt = datetime.strptime(m.group(1), "%Y-%m-%d")
            return dt.replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            pass
    return None


def parse_announcement(title, body="", release_date_ms=0, catalog="news"):
    """Parse one announcement into a normalized dict."""
    text = _body_to_text(body) if body else ""
    symbols = _extract_symbols(title, text)
    impact, critical, category, trade_allowed = _classify(title, text)
    published_at = ""
    published_ts = None
    if release_date_ms:
        published_ts = release_date_ms / 1000
        try:
            published_at = datetime.fromtimestamp(
                published_ts, tz=timezone.utc
            ).strftime("%Y-%m-%d %H:%M:%S UTC")
        except (OSError, OverflowError, ValueError):
            published_at = ""

    event_time = _parse_event_time(f"{title} {text}")

    return {
        "catalog": catalog,
        "title": title,
        "symbols": symbols,
        "impact": impact,
        "critical": critical,
        "trade_allowed": trade_allowed,
        "category": category,
        "reason": f"Binance announcement: {title}",
        "published_at": published_at,
        "event_time": event_time,
        # internal fields used only for recency filtering (stripped later)
        "_published_ts": published_ts,
        "_event_ts": _event_ts(event_time),
    }


# ── Fetching ────────────────────────────────────────────────────────
_cache = {"fetched_at": 0.0, "announcements": None}


def _load_cache():
    """Return cached announcements if fresh (memory first, then disk)."""
    if _cache["announcements"] is not None:
        if time.time() - _cache["fetched_at"] < CACHE_TTL_SECONDS:
            return _cache["announcements"]
    try:
        if os.path.exists(DISK_CACHE_FILE):
            with open(DISK_CACHE_FILE) as f:
                payload = json.load(f)
            if time.time() - payload.get("fetched_at", 0) < CACHE_TTL_SECONDS:
                _cache["announcements"] = payload.get("announcements", [])
                _cache["fetched_at"] = payload.get("fetched_at", 0)
                return _cache["announcements"]
    except (OSError, ValueError):
        pass
    return None


def _save_cache(announcements):
    """Persist to disk and memory (best effort — never raises)."""
    _cache["announcements"] = announcements
    _cache["fetched_at"] = time.time()
    try:
        with open(DISK_CACHE_FILE, "w") as f:
            json.dump({"fetched_at": _cache["fetched_at"], "announcements": announcements}, f)
    except OSError:
        pass


def fetch_announcements(catalogs=None, page_size=20, detail_limit=MAX_DETAIL_FETCHES,
                        use_cache=True):
    """Fetch recent relevant announcements from the Binance CMS API.

    Returns a list of normalized announcement dicts. Never raises — on any
    failure it returns the last fresh cache (if available) or ``[]``.
    """
    if use_cache:
        cached = _load_cache()
        if cached is not None:
            return cached

    if catalogs is None:
        catalogs = RELEVANT_CATALOGS

    articles = []
    seen_codes = set()
    for name, catalog_id, pages in catalogs:
        for page_no in range(1, pages + 1):
            try:
                data = _http_get_json(
                    CMS_CATALOG_URL,
                    params={"type": 1, "catalogId": catalog_id,
                            "pageNo": page_no, "pageSize": page_size},
                )
            except Exception as e:  # noqa: BLE001
                sys.stderr.write(
                    f"[announcements] catalog {name}({catalog_id}) page {page_no} "
                    f"failed: {e}\n"
                )
                continue
            for cat in (data.get("data") or {}).get("catalogs", []) or []:
                for art in cat.get("articles", []) or []:
                    code = art.get("code", "")
                    if not code or code in seen_codes:
                        continue
                    seen_codes.add(code)
                    articles.append({
                        "code": code,
                        "title": art.get("title", ""),
                        "releaseDate": art.get("releaseDate", 0),
                        "catalog": name,
                    })

    # Fetch article bodies only for announcements that look futures-relevant.
    details = {}
    fetched = 0
    for art in articles:
        if fetched >= detail_limit:
            break
        if not _looks_futures_relevant(art["title"]):
            continue
        try:
            data = _http_get_json(
                CMS_DETAIL_URL, params={"articleCode": art["code"]}
            )
            body = (data.get("data") or {}).get("body", "") or ""
            if body:
                details[art["code"]] = body
                fetched += 1
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(
                f"[announcements] detail {art['code']} failed: {e}\n"
            )

    parsed = []
    for art in articles:
        body = details.get(art["code"], "")
        parsed.append(parse_announcement(
            art["title"], body, art.get("releaseDate", 0), art["catalog"]
        ))

    # Drop stale announcements: keep only ones whose event time is in the
    # future / recent past, or that were published within the age window.
    cutoff = time.time() - MAX_ANNOUNCEMENT_AGE_DAYS * 86400
    parsed = [
        a for a in parsed
        if (a.get("_published_ts") and a["_published_ts"] >= cutoff)
        or (a.get("_event_ts") and a["_event_ts"] >= cutoff)
    ]

    # Sort newest first (releaseDate desc) for deterministic ordering.
    parsed.sort(key=lambda a: a.get("published_at") or "", reverse=True)

    if parsed:
        _save_cache(parsed)
    else:
        # No fresh data — fall back to the last cached snapshot if present.
        cached = _load_cache()
        if cached is not None:
            return cached

    return parsed


# ── Merging into scanner rows ───────────────────────────────────────
def build_announcement_map(announcements=None):
    """Build {base_symbol: aggregated announcement fields} from a list.

    Aggregation rules:
      * any critical bearish announcement → ``trade_allowed=False``,
        ``critical=True``, ``impact=bearish``;
      * bullish wins over neutral, bearish wins over everything.
    """
    if announcements is None:
        announcements = fetch_announcements()

    result = {}
    for a in announcements:
        # Expose only public fields (drop the internal _ts recency fields).
        public = {k: v for k, v in a.items() if not k.startswith("_")}
        for base in a.get("symbols", []):
            key = base.upper()
            entry = result.get(key)
            if entry is None:
                entry = {
                    "announcements": [],
                    "impact": "neutral",
                    "critical": False,
                    "trade_allowed": True,
                    "reason": None,
                }
                result[key] = entry
            entry["announcements"].append(public)

            if a.get("impact") == "bearish":
                entry["impact"] = "bearish"
                if a.get("critical"):
                    entry["critical"] = True
                    entry["trade_allowed"] = False
                    if entry["reason"] is None:
                        entry["reason"] = a.get("reason") or a.get("title")
            elif a.get("impact") == "bullish" and entry["impact"] != "bearish":
                entry["impact"] = "bullish"

    return result


def apply_announcements(rows, announcement_map=None):
    """Merge announcement fields into every symbol row (in place). Returns rows.

    Fields added to each row:
      announcements, announcement_impact, announcement_critical,
      trade_allowed, announcement_reason.
    Rows without announcements keep ``trade_allowed=True``.
    """
    if announcement_map is None:
        announcement_map = build_announcement_map()

    for row in rows:
        symbol = str(row.get("symbol", "") or "").upper()
        base = _to_base(symbol)
        entry = announcement_map.get(base) or announcement_map.get(symbol)
        if entry:
            row["announcements"] = entry["announcements"]
            row["announcement_impact"] = entry["impact"]
            row["announcement_critical"] = entry["critical"]
            row["trade_allowed"] = entry["trade_allowed"]
            row["announcement_reason"] = entry["reason"]
        else:
            row["announcements"] = []
            row["announcement_impact"] = None
            row["announcement_critical"] = False
            row["trade_allowed"] = True
            row["announcement_reason"] = None

    return rows
