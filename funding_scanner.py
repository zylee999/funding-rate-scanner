#!/usr/bin/env python3
"""
Binance Futures Funding Rate Scanner
=====================================
Scans all USDT perpetual futures pairs for funding rate arbitrage opportunities.
Calculates OI/MC ratio, highlights extreme funding rates, supports multi-source
market cap data with automatic fallback.

Usage:
    python funding_scanner.py                    # default scan
    python funding_scanner.py --sort oi_mc       # sort by OI/MC ratio
    python funding_scanner.py --min-mc 10M       # filter min market cap
    python funding_scanner.py --funding-threshold 0.05  # only >5% funding rate
    python funding_scanner.py --watch            # continuous refresh mode
    python funding_scanner.py --export results.csv
    python funding_scanner.py --top 20           # show top 20 only
"""

import argparse
import asyncio
import csv
import json
import os
import signal
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

import requests
from rich import box
from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.progress import (BarColumn, Progress, SpinnerColumn,
                           TaskProgressColumn, TextColumn)
from rich.table import Table
from rich.text import Text

# ── Constants ──────────────────────────────────────────────
BINANCE_FUTURES_INFO = "https://fapi.binance.com/fapi/v1/exchangeInfo"
BINANCE_PREMIUM_INDEX = "https://fapi.binance.com/fapi/v1/premiumIndex"
BINANCE_OPEN_INTEREST = "https://fapi.binance.com/fapi/v1/openInterest"
BINANCE_TICKER_24HR = "https://fapi.binance.com/fapi/v1/ticker/24hr"
BINANCE_LONG_SHORT = "https://fapi.binance.com/futures/data/globalLongShortAccountRatio"

COINGECKO_API = "https://api.coingecko.com/api/v3"
COINPAPRIKA_API = "https://api.coinpaprika.com/v1"

REQUEST_TIMEOUT = 15
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) FundingScanner/1.0"

console = Console()

# ── Data Model ─────────────────────────────────────────────
@dataclass
class CoinData:
    symbol: str
    base_asset: str
    mark_price: float = 0.0
    funding_rate: float = 0.0
    next_funding_time: int = 0
    open_interest_usd: float = 0.0
    volume_24h: float = 0.0
    price_change_pct: float = 0.0
    market_cap: float = 0.0
    mc_source: str = ""
    oi_mc_ratio: float = 0.0


# ── Retry utility ──────────────────────────────────────────
def _retry(func, max_retries=3, base_delay=1.0):
    """Retry wrapper with exponential backoff for HTTP calls."""
    import functools
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        last_err = None
        for attempt in range(max_retries + 1):
            try:
                return func(*args, **kwargs)
            except Exception as e:
                last_err = e
                if attempt < max_retries:
                    delay = base_delay * (2 ** attempt)
                    console.print(f"[yellow]  ⚠ {func.__name__} attempt {attempt+1} failed, retrying in {delay:.1f}s...[/yellow]")
                    time.sleep(delay)
        raise last_err
    return wrapper


# ── API Layer ──────────────────────────────────────────────
def _get_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT})
    return s


def _do_fetch_binance_usdt_symbols() -> list[str]:
    """Return all USDT perpetual futures symbols from Binance."""
    resp = _get_session().get(BINANCE_FUTURES_INFO, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    symbols = []
    for s in data["symbols"]:
        if (
            s["quoteAsset"] == "USDT"
            and s["contractType"] == "PERPETUAL"
            and s["status"] == "TRADING"
        ):
            symbols.append(s["symbol"])
    return sorted(symbols)

fetch_binance_usdt_symbols = _retry(_do_fetch_binance_usdt_symbols)


def _do_fetch_binance_premium_index() -> dict[str, dict]:
    """Fetch funding rate + mark price for all symbols in one call."""
    resp = _get_session().get(BINANCE_PREMIUM_INDEX, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    return {item["symbol"]: item for item in resp.json()}

fetch_binance_premium_index = _retry(_do_fetch_binance_premium_index)


def _do_fetch_binance_open_interest(symbol: str) -> tuple[str, float]:
    """Fetch open interest in USD for a single symbol. Returns (symbol, oi_value)."""
    try:
        resp = _get_session().get(
            BINANCE_OPEN_INTEREST, params={"symbol": symbol}, timeout=REQUEST_TIMEOUT
        )
        resp.raise_for_status()
        return symbol, float(resp.json()["openInterest"])
    except Exception:
        return symbol, 0.0

fetch_binance_open_interest = _retry(_do_fetch_binance_open_interest, max_retries=2)


def _do_fetch_binance_24hr_tickers() -> dict[str, dict]:
    """Fetch 24hr ticker data for volume and price change."""
    resp = _get_session().get(BINANCE_TICKER_24HR, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    return {item["symbol"]: item for item in resp.json()}

fetch_binance_24hr_tickers = _retry(_do_fetch_binance_24hr_tickers)


def fetch_binance_long_short_ratio(symbol: str, period: str = "5m") -> tuple[str, float]:
    """Fetch long/short account ratio. Uses API key auth. Rate-limited to avoid 403."""
    try:
        headers = {}
        api_key = os.environ.get("BINANCE_API_KEY", "")
        if api_key:
            headers["X-MBX-APIKEY"] = api_key
        time.sleep(0.02)
        resp = _get_session().get(
            BINANCE_LONG_SHORT, params={"symbol": symbol, "period": period, "limit": 1},
            timeout=5, headers=headers  # short timeout: don't hang the scan on blocked endpoint
        )
        resp.raise_for_status()
        data = resp.json()
        if data:
            return symbol, float(data[0].get("longShortRatio", 0))
    except Exception:
        pass
    return symbol, 0.0

# fetch_binance_long_short_ratio is used in ThreadPoolExecutor — no _retry wrapper


def fetch_market_caps_coingecko(symbols: list[str]) -> dict[str, float]:
    """Fetch market caps from CoinGecko. Maps Binance symbols to market caps."""
    console.print("[dim]  CoinGecko: fetching market caps...[/dim]")

    coins_resp = _get_session().get(
        f"{COINGECKO_API}/coins/list", timeout=REQUEST_TIMEOUT
    )
    if coins_resp.status_code == 429:
        raise Exception("CoinGecko 429: rate limited")
    coins_resp.raise_for_status()
    all_coins = coins_resp.json()

    symbol_to_id: dict[str, str] = {}
    for coin in all_coins:
        sym = coin["symbol"].upper()
        if sym not in symbol_to_id:
            symbol_to_id[sym] = coin["id"]

    needed_ids: list[str] = []
    symbol_to_coin_id: dict[str, str] = {}
    for symbol in symbols:
        base = symbol.replace("USDT", "")
        if base in symbol_to_id:
            cid = symbol_to_id[base]
            needed_ids.append(cid)
            symbol_to_coin_id[symbol] = cid

    if not needed_ids:
        return {}

    result: dict[str, float] = {}
    per_page = 250
    for page in range(1, (len(needed_ids) // per_page) + 2):
        ids_chunk = ",".join(needed_ids[(page - 1) * per_page : page * per_page])
        if not ids_chunk:
            break
        resp = _get_session().get(
            f"{COINGECKO_API}/coins/markets",
            params={
                "vs_currency": "usd",
                "ids": ids_chunk,
                "order": "market_cap_desc",
                "per_page": per_page,
                "page": 1,
                "sparkline": "false",
            },
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code == 429:
            raise Exception("CoinGecko 429: rate limited")
        resp.raise_for_status()
        for coin in resp.json():
            mc = coin.get("market_cap", 0) or 0
            for sym, cid in symbol_to_coin_id.items():
                if cid == coin["id"]:
                    result[sym] = mc

    return result


def fetch_market_caps_coinpaprika(symbols: list[str]) -> dict[str, float]:
    """Fallback: fetch market caps from CoinPaprika."""
    console.print("[dim]  CoinPaprika: fetching market caps (fallback)...[/dim]")

    resp = _get_session().get(f"{COINPAPRIKA_API}/tickers", timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    tickers = resp.json()

    symbol_mc: dict[str, float] = {}
    for ticker in tickers:
        sym = ticker.get("symbol", "").upper()
        mc = ticker.get("quotes", {}).get("USD", {}).get("market_cap", 0) or 0
        if sym and mc > 0:
            symbol_mc[sym] = mc

    result: dict[str, float] = {}
    for symbol in symbols:
        base = symbol.replace("USDT", "")
        if base in symbol_mc:
            result[symbol] = symbol_mc[base]

    return result



# ── Orderbook Depth ─────────────────────────────────────────
BINANCE_DEPTH = "https://fapi.binance.com/fapi/v1/depth"

def fetch_orderbook_depth(symbol: str, limit: int = 10) -> dict:
    """Fetch L10 orderbook and return {bid_depth_0_5pct, ask_depth_0_5pct}.
    
    bid_depth_0_5pct = cumulative USD value of bids within 0.5% of best bid.
    ask_depth_0_5pct = cumulative USD value of asks within 0.5% of best ask.
    """
    try:
        resp = _get_session().get(
            BINANCE_DEPTH,
            params={"symbol": symbol, "limit": limit},
            timeout=REQUEST_TIMEOUT
        )
        resp.raise_for_status()
        data = resp.json()
        
        bids = [(float(b[0]), float(b[1])) for b in data.get("bids", [])]
        asks = [(float(a[0]), float(a[1])) for a in data.get("asks", [])]
        
        if not bids or not asks:
            return {"bid_depth_0_5pct": 0.0, "ask_depth_0_5pct": 0.0}
        
        best_bid = bids[0][0]
        best_ask = asks[0][0]
        bid_threshold = best_bid * 0.995  # within 0.5%
        ask_threshold = best_ask * 1.005
        
        bid_depth = sum(qty * price for price, qty in bids if price >= bid_threshold)
        ask_depth = sum(qty * price for price, qty in asks if price <= ask_threshold)
        
        return {"bid_depth_0_5pct": round(bid_depth, 2), "ask_depth_0_5pct": round(ask_depth, 2)}
    except Exception:
        return {"bid_depth_0_5pct": 0.0, "ask_depth_0_5pct": 0.0}

# ── Core Logic ─────────────────────────────────────────────
def build_coin_data(
    symbols: list[str],
    premium_data: dict[str, dict],
    ticker_data: dict[str, dict],
    market_caps: dict[str, float],
    mc_source: str,
) -> list[CoinData]:
    """Assemble CoinData objects from raw API responses."""
    coins: list[CoinData] = []
    for symbol in symbols:
        premium = premium_data.get(symbol, {})
        ticker = ticker_data.get(symbol, {})

        mark_price = float(premium.get("markPrice", 0) or 0)
        funding_rate = float(premium.get("lastFundingRate", 0) or 0)
        next_funding_time = int(premium.get("nextFundingTime", 0) or 0)
        volume_24h = float(ticker.get("quoteVolume", 0) or 0)
        price_change_pct = float(ticker.get("priceChangePercent", 0) or 0)
        mc = market_caps.get(symbol, 0.0)

        coin = CoinData(
            symbol=symbol,
            base_asset=symbol.replace("USDT", ""),
            mark_price=mark_price,
            funding_rate=funding_rate,
            next_funding_time=next_funding_time,
            volume_24h=volume_24h,
            price_change_pct=price_change_pct,
            market_cap=mc,
            mc_source=mc_source if mc > 0 else "",
        )
        coins.append(coin)
    return coins


def enrich_open_interest(coins: list[CoinData]) -> None:
    """Fetch OI for each coin concurrently and compute OI/MC ratio."""
    console.print("[dim]  Binance: fetching open interest (parallel, 30 workers)...[/dim]")

    symbol_to_coin = {c.symbol: c for c in coins}

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("OI", total=len(coins))

        with ThreadPoolExecutor(max_workers=30) as executor:
            futures = {
                executor.submit(fetch_binance_open_interest, c.symbol): c.symbol
                for c in coins
            }
            for future in as_completed(futures):
                try:
                    symbol, oi = future.result()
                    symbol_to_coin[symbol].open_interest_usd = oi
                except Exception:
                    pass
                progress.advance(task)

    for coin in coins:
        if coin.market_cap > 0 and coin.open_interest_usd > 0:
            coin.oi_mc_ratio = coin.open_interest_usd / coin.market_cap


def sort_coins(
    coins: list[CoinData], sort_by: str, reverse: bool = True
) -> list[CoinData]:
    """Sort coins by the given field."""
    key_map = {
        "funding": lambda c: abs(c.funding_rate),
        "funding_raw": lambda c: c.funding_rate,
        "oi_mc": lambda c: c.oi_mc_ratio,
        "mc": lambda c: c.market_cap,
        "volume": lambda c: c.volume_24h,
        "price_change": lambda c: abs(c.price_change_pct),
    }
    return sorted(coins, key=key_map.get(sort_by, key_map["funding"]), reverse=reverse)


def filter_coins(
    coins: list[CoinData],
    min_mc: float = 0,
    max_mc: float = float("inf"),
    funding_threshold: float = 0.0,
    min_oi_mc: float = 0.0,
    negative_only: bool = False,
    positive_only: bool = False,
) -> list[CoinData]:
    """Apply filters to the coin list."""
    result = coins
    if min_mc > 0:
        result = [c for c in result if c.market_cap >= min_mc]
    if max_mc is not None and max_mc < float("inf"):
        result = [c for c in result if c.market_cap <= max_mc]
    if funding_threshold > 0:
        result = [c for c in result if abs(c.funding_rate) >= funding_threshold]
    if min_oi_mc > 0:
        result = [c for c in result if c.oi_mc_ratio >= min_oi_mc]
    if negative_only:
        result = [c for c in result if c.funding_rate < 0]
    if positive_only:
        result = [c for c in result if c.funding_rate > 0]
    return result


# ── Display ────────────────────────────────────────────────
def format_funding_rate(rate: float) -> Text:
    """Color-code funding rate."""
    abs_rate = abs(rate)
    pct = f"{rate * 100:+.4f}%"

    if abs_rate >= 0.005:
        color = "green" if rate > 0 else "red"
        style = "bold"
    elif abs_rate >= 0.001:
        color = "green" if rate > 0 else "red"
        style = ""
    else:
        color = "dim"
        style = ""

    return Text(pct, style=f"{style} {color}" if style else color)


def format_oi_mc(ratio: float) -> Text:
    """Color-code OI/MC ratio."""
    pct = f"{ratio * 100:.1f}%"
    if ratio >= 2.0:
        return Text(pct, style="bold red reverse")
    elif ratio >= 1.0:
        return Text(pct, style="bold red")
    elif ratio >= 0.5:
        return Text(pct, style="yellow")
    elif ratio > 0:
        return Text(pct, style="dim")
    else:
        return Text("N/A", style="dim")


def format_mc(mc: float) -> str:
    """Human-readable market cap."""
    if mc >= 1_000_000_000:
        return f"${mc / 1_000_000_000:.2f}B"
    elif mc >= 1_000_000:
        return f"${mc / 1_000_000:.2f}M"
    elif mc >= 1_000:
        return f"${mc / 1_000:.1f}K"
    elif mc > 0:
        return f"${mc:.0f}"
    return "N/A"


def format_volume(vol: float) -> str:
    """Human-readable volume."""
    if vol >= 1_000_000_000:
        return f"${vol / 1_000_000_000:.1f}B"
    elif vol >= 1_000_000:
        return f"${vol / 1_000_000:.1f}M"
    elif vol >= 1_000:
        return f"${vol / 1_000:.0f}K"
    return f"${vol:.0f}"


def build_table(coins: list[CoinData], title: str = "") -> Table:
    """Build a Rich table from coin data."""
    table = Table(
        title=title,
        box=box.ROUNDED,
        header_style="bold cyan",
        border_style="grey50",
        show_lines=False,
        row_styles=["", "dim"],
    )
    table.add_column("#", style="dim", width=4, justify="right")
    table.add_column("Symbol", style="bold white", min_width=10)
    table.add_column("Price", justify="right", min_width=8)
    table.add_column("MC", justify="right", min_width=8)
    table.add_column("OI/MC", justify="right", min_width=7)
    table.add_column("Funding Rate", justify="right", min_width=10)
    table.add_column("24h Vol", justify="right", min_width=8)
    table.add_column("24h %", justify="right", min_width=7)
    table.add_column("MC Src", style="dim", min_width=5)

    for i, coin in enumerate(coins, 1):
        price_str = (
            f"${coin.mark_price:.4f}" if coin.mark_price < 1 else f"${coin.mark_price:.2f}"
        )
        vol_str = format_volume(coin.volume_24h)
        change_str = f"{coin.price_change_pct:+.1f}%"

        table.add_row(
            str(i),
            coin.symbol,
            price_str,
            format_mc(coin.market_cap),
            format_oi_mc(coin.oi_mc_ratio),
            format_funding_rate(coin.funding_rate),
            vol_str,
            change_str,
            coin.mc_source[:4] if coin.mc_source else "-",
        )

    return table


# ── Main Orchestration ─────────────────────────────────────
def scan(args: argparse.Namespace) -> list[CoinData]:
    """Run one full scan cycle."""
    console.print()
    console.print("[bold cyan]🔍 Binance Funding Rate Scanner[/bold cyan]")
    console.print(f"[dim]{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}[/dim]")
    console.print()

    # 1. Symbols
    console.print("[bold]Step 1:[/bold] Fetching USDT perpetual symbols...")
    try:
        symbols = fetch_binance_usdt_symbols()
        console.print(f"[green]  ✓ Found {len(symbols)} trading pairs[/green]")
    except Exception as e:
        console.print(f"[red]  ✗ Failed: {e}[/red]")
        return []

    # 2. Premium index (funding rate + mark price)
    console.print("[bold]Step 2:[/bold] Fetching funding rates & mark prices...")
    try:
        premium_data = fetch_binance_premium_index()
        console.print(f"[green]  ✓ Got data for {len(premium_data)} pairs[/green]")
    except Exception as e:
        console.print(f"[red]  ✗ Failed: {e}[/red]")
        return []

    # 3. 24hr ticker
    console.print("[bold]Step 3:[/bold] Fetching 24hr volume & price changes...")
    try:
        ticker_data = fetch_binance_24hr_tickers()
        console.print(f"[green]  ✓ Got data for {len(ticker_data)} pairs[/green]")
    except Exception as e:
        console.print(f"[yellow]  ⚠ Failed: {e}, continuing without 24hr data[/yellow]")
        ticker_data = {}

    # 4. Market caps
    console.print("[bold]Step 4:[/bold] Fetching market caps...")
    market_caps: dict[str, float] = {}
    mc_source = ""

    if not args.no_coingecko:
        try:
            market_caps = fetch_market_caps_coingecko(symbols)
            mc_source = "CG"
            console.print(f"[green]  ✓ CoinGecko: {len(market_caps)} market caps[/green]")
        except Exception as e:
            console.print(f"[yellow]  ⚠ CoinGecko failed: {e}[/yellow]")

    if not market_caps and not args.no_coinpaprika:
        try:
            market_caps = fetch_market_caps_coinpaprika(symbols)
            mc_source = "CP"
            console.print(f"[green]  ✓ CoinPaprika: {len(market_caps)} market caps[/green]")
        except Exception as e:
            console.print(f"[yellow]  ⚠ CoinPaprika failed: {e}[/yellow]")

    if not market_caps:
        console.print("[yellow]  ⚠ No market cap data. OI/MC will show N/A.[/yellow]")

    # 5. Build coin data
    console.print("[bold]Step 5:[/bold] Assembling data...")
    coins = build_coin_data(symbols, premium_data, ticker_data, market_caps, mc_source)

    # 6. OI (concurrent)
    console.print("[bold]Step 6:[/bold] Fetching open interest...")
    enrich_open_interest(coins)
    oi_count = sum(1 for c in coins if c.open_interest_usd > 0)
    console.print(f"[green]  ✓ OI fetched for {oi_count}/{len(coins)} pairs[/green]")
    console.print()

    # 7. Filter
    coins = filter_coins(
        coins,
        min_mc=args.min_mc,
        max_mc=args.max_mc,
        funding_threshold=args.funding_threshold,
        min_oi_mc=args.min_oi_mc,
        negative_only=args.negative,
        positive_only=args.positive,
    )

    # 8. Sort
    coins = sort_coins(coins, args.sort, reverse=not args.ascending)

    # 9. Limit
    if args.top:
        coins = coins[: args.top]

    return coins


def export_results(coins: list[CoinData], path: str, fmt: str = "csv") -> None:
    """Export results to file."""
    if fmt == "csv":
        with open(path, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([
                "Symbol", "Mark Price", "Market Cap", "OI (USD)",
                "OI/MC Ratio", "Funding Rate", "24h Volume", "24h Change %", "MC Source"
            ])
            for c in coins:
                writer.writerow([
                    c.symbol, c.mark_price, c.market_cap, c.open_interest_usd,
                    c.oi_mc_ratio, c.funding_rate, c.volume_24h, c.price_change_pct,
                    c.mc_source
                ])
    elif fmt == "json":
        data = [
            {
                "symbol": c.symbol,
                "mark_price": c.mark_price,
                "market_cap": c.market_cap,
                "open_interest_usd": c.open_interest_usd,
                "oi_mc_ratio": c.oi_mc_ratio,
                "funding_rate": c.funding_rate,
                "volume_24h": c.volume_24h,
                "price_change_pct": c.price_change_pct,
                "mc_source": c.mc_source,
            }
            for c in coins
        ]
        with open(path, "w") as f:
            json.dump(data, f, indent=2)

    console.print(f"[green]✓ Exported {len(coins)} records to {path}[/green]")


def parse_mc(value: str) -> float:
    """Parse market cap value like '10M', '1.5B', '500K' into float."""
    value = value.strip().upper()
    multipliers = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}
    for suffix, mult in multipliers.items():
        if value.endswith(suffix):
            return float(value[:-1]) * mult
    return float(value)


async def watch_mode(args: argparse.Namespace, interval: int = 30) -> None:
    """Run scanner continuously with live-updating display."""
    console.clear()
    console.print("[bold cyan]📡 Watch Mode — Ctrl+C to exit[/bold cyan]")
    console.print(f"[dim]Refreshing every {interval}s[/dim]")

    coins = scan(args)
    if not coins:
        return

    table = build_table(coins, f"Binance Futures — {datetime.now().strftime('%H:%M:%S')}")

    with Live(table, console=console, refresh_per_second=4, screen=False) as live:
        while True:
            try:
                await asyncio.sleep(interval)
                coins = scan(args)
                if coins:
                    table = build_table(
                        coins,
                        f"Binance Futures — {datetime.now().strftime('%H:%M:%S')} — {len(coins)} pairs"
                    )
                    live.update(table)
            except asyncio.CancelledError:
                break
            except KeyboardInterrupt:
                break
            except Exception as e:
                console.print(f"[red]Scan error: {e}[/red]")
                await asyncio.sleep(5)


# ── CLI ────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        description="Binance Futures Funding Rate Scanner",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python funding_scanner.py                           # default scan
  python funding_scanner.py --sort oi_mc --top 20     # top OI/MC ratios
  python funding_scanner.py --funding-threshold 0.05  # funding >= 5%
  python funding_scanner.py --negative --top 10       # most negative funding
  python funding_scanner.py --min-mc 10M              # MC >= $10M
  python funding_scanner.py --watch --interval 60     # refresh every 60s
  python funding_scanner.py --export results.json     # export to JSON
        """,
    )

    parser.add_argument("--sort", default="funding",
                        choices=["funding", "funding_raw", "oi_mc", "mc", "volume", "price_change"],
                        help="Sort by column (default: funding rate magnitude)")
    parser.add_argument("--ascending", action="store_true",
                        help="Sort ascending instead of descending")
    parser.add_argument("--top", type=int, default=0,
                        help="Show only top N results")

    parser.add_argument("--min-mc", type=parse_mc, default=0,
                        help="Minimum market cap (e.g. 10M, 1.5B, 500K)")
    parser.add_argument("--max-mc", type=parse_mc,
                        help="Maximum market cap")
    parser.add_argument("--funding-threshold", type=float, default=0.0,
                        help="Minimum absolute funding rate (e.g. 0.01 = 1%%)")
    parser.add_argument("--min-oi-mc", type=float, default=0.0,
                        help="Minimum OI/MC ratio (e.g. 0.5 = 50%%)")
    parser.add_argument("--negative", action="store_true",
                        help="Show only negative funding rates")
    parser.add_argument("--positive", action="store_true",
                        help="Show only positive funding rates")

    parser.add_argument("--no-coingecko", action="store_true",
                        help="Skip CoinGecko, go straight to CoinPaprika")
    parser.add_argument("--no-coinpaprika", action="store_true",
                        help="Skip CoinPaprika fallback")

    parser.add_argument("--watch", action="store_true",
                        help="Continuous watch mode with live updates")
    parser.add_argument("--interval", type=int, default=30,
                        help="Refresh interval in seconds for watch mode (default: 30)")

    parser.add_argument("--export", type=str, default="",
                        help="Export results to file (.csv or .json)")

    args = parser.parse_args()

    if args.watch:
        try:
            asyncio.run(watch_mode(args, args.interval))
        except KeyboardInterrupt:
            console.print("\n[yellow]👋 Stopped.[/yellow]")
        return

    coins = scan(args)

    if not coins:
        console.print("[red]No data retrieved. Check your connection and try again.[/red]")
        return

    coin_count = len(coins)
    neg_count = sum(1 for c in coins if c.funding_rate < 0)
    pos_count = sum(1 for c in coins if c.funding_rate > 0)

    title = (
        f"Binance USDT Perpetuals — {coin_count} pairs "
        f"({neg_count} neg / {pos_count} pos)"
    )
    table = build_table(coins, title)
    console.print(table)

    if coins:
        max_neg = min(coins, key=lambda c: c.funding_rate)
        max_pos = max(coins, key=lambda c: c.funding_rate)
        max_oi_mc = max(coins, key=lambda c: c.oi_mc_ratio)

        console.print()
        summary = Text()
        summary.append("📊 Summary:\n", style="bold")
        summary.append("  Most negative funding: ", style="dim")
        summary.append(f"{max_neg.symbol} ", style="bold white")
        summary.append(format_funding_rate(max_neg.funding_rate))
        summary.append("\n  Most positive funding: ", style="dim")
        summary.append(f"{max_pos.symbol} ", style="bold white")
        summary.append(format_funding_rate(max_pos.funding_rate))
        summary.append("\n  Highest OI/MC: ", style="dim")
        summary.append(f"{max_oi_mc.symbol} ", style="bold white")
        summary.append(format_oi_mc(max_oi_mc.oi_mc_ratio))
        console.print(summary)

    if args.export:
        path = args.export
        fmt = "json" if path.endswith(".json") else "csv"
        export_results(coins, path, fmt)

    console.print()


if __name__ == "__main__":
    main()
