#!/usr/bin/env python3
"""Replay historical scanner snapshots to compare old vs Fable5 entry gates."""
import sqlite3
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime
from pathlib import Path


DB = Path(__file__).parent / "funding_history.db"


def parse_ts(value):
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def stats(rets):
    if not rets:
        return (0, None, None, None)
    wins = sum(1 for r in rets if r > 0)
    mean = sum(rets) / len(rets)
    median = sorted(rets)[len(rets) // 2]
    return len(rets), mean, median, wins / len(rets)


def main():
    conn = sqlite3.connect(DB)
    rows = conn.execute(
        """
        SELECT s.scanned_at, sn.symbol, sn.mark_price, sn.funding_rate,
               sn.volume_24h, sn.ls_ratio, sn.market_state, sn.score,
               sn.price_change_pct
        FROM snapshots sn
        JOIN scans s ON sn.scan_id = s.id
        ORDER BY s.scanned_at, sn.symbol
        """
    ).fetchall()
    conn.close()

    scans = defaultdict(list)
    prices = defaultdict(list)
    for ts, sym, price, fund, vol, ls, state, score, chg in rows:
        if price is None or price <= 0 or fund is None or score is None:
            continue
        t = parse_ts(ts)
        scans[t].append({
            "sym": sym,
            "t": t,
            "price": float(price),
            "fund": float(fund),
            "vol": float(vol or 0),
            "ls": float(ls or 0),
            "state": str(state or "N").upper(),
            "score": float(score),
            "chg": float(chg or 0),
        })
        prices[sym].append((t, float(price)))

    for arr in prices.values():
        arr.sort()

    def bluechip(r):
        return (
            r["vol"] >= 100_000_000
            and 0 < r["ls"] < 4.0
            and abs(r["fund"]) <= 0.003
        )

    def old_ok(r):
        return r["score"] >= 45.0 or bluechip(r)

    def score_floor_ok(r):
        floor = 35.0 if bluechip(r) else 45.0
        return r["score"] >= floor

    def dir_ok(r):
        if r["state"] == "N" and r["fund"] > 0:
            return False
        return True

    def lowvol_ok(r):
        if abs(r["chg"]) / 100.0 < 0.03:
            return False
        return True

    def new_both_ok(r):
        return score_floor_ok(r) and dir_ok(r) and lowvol_ok(r)

    def new_dir_ok(r):
        return score_floor_ok(r) and dir_ok(r)

    def new_lowvol_ok(r):
        return score_floor_ok(r) and lowvol_ok(r)

    def forward_return(r, min_h, max_h):
        arr = prices.get(r["sym"], [])
        idx = bisect_right(arr, (r["t"] + min_h * 3600, 1e18))
        for t2, p2 in arr[idx:]:
            if t2 > r["t"] + max_h * 3600:
                break
            return p2 / r["price"] - 1.0
        return None

    buckets = {
        "old": [],
        "new_both": [],
        "direction_only": [],
        "lowvol_only": [],
        "rejected_by_new": [],
    }
    for t, candidates in sorted(scans.items()):
        top = sorted(candidates, key=lambda r: r["score"], reverse=True)[:30]
        old = [r for r in top if old_ok(r)]
        new_both = [r for r in top if new_both_ok(r)]
        direction_only = [r for r in top if new_dir_ok(r)]
        lowvol_only = [r for r in top if new_lowvol_ok(r)]
        both_ids = {(r["sym"], r["t"]) for r in new_both}
        rejected = [r for r in old if (r["sym"], r["t"]) not in both_ids]
        buckets["old"] += old
        buckets["new_both"] += new_both
        buckets["direction_only"] += direction_only
        buckets["lowvol_only"] += lowvol_only
        buckets["rejected_by_new"] += rejected

    print("Fable5 gate validation (historical snapshot replay, long-only)")
    print("Approximations: no ADX/EMA/ATR/depth in DB; low-vol uses |24h change|/100 < 3%")
    print()
    for horizon in (1, 4):
        print(f"Forward return {horizon}h (next snapshot within 12h):")
        for name, items in buckets.items():
            rets = []
            for r in items:
                ret = forward_return(r, horizon, 12)
                if ret is not None:
                    rets.append(ret)
            n, mean, median, win = stats(rets)
            print(
                f"  {name:<16} n={n:5d} mean={mean if mean is None else round(mean*100, 3):<8} "
                f"median={median if median is None else round(median*100, 3):<8} "
                f"win={win if win is None else round(win*100, 1):<6}%"
            )
        print()


if __name__ == "__main__":
    main()
