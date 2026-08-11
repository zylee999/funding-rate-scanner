#!/usr/bin/env python3
"""Real-time position monitor — checks every 10s, closes at SL/TP via market order."""
import ccxt, json, os, sys, time

API_KEY = "REMOVED_ROTATE_KEY"
API_SECRET = "REMOVED_ROTATE_SECRET"

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "monitor_state.json")

def load():
    if os.path.exists(STATE_FILE):
        return json.load(open(STATE_FILE))
    return {}

def save(s):
    json.dump(s, open(STATE_FILE, "w"), indent=2, default=str)

ex = ccxt.binance({
    'apiKey': API_KEY, 'secret': API_SECRET,
    'options': {'defaultType': 'future'}, 'enableRateLimit': True,
})
ex.load_markets()

state = load()
print(f"[monitor] Started, watching {len(state)} known positions")

while True:
    try:
        ps = ex.fetch_positions()
        for p in ps:
            contracts = abs(float(p.get('contracts', 0)))
            if contracts == 0:
                # Position closed — remove from state
                sym = p['symbol']
                if sym in state:
                    del state[sym]
                    save(state)
                continue

            sym = p['symbol']
            entry = float(p.get('entryPrice', 0))
            pnl = float(p.get('unrealizedPnl', 0))

            # First time seeing this position — record entry
            if sym not in state:
                state[sym] = {'entry': entry, 'notified': False}
                save(state)
                continue

            if entry <= 0:
                continue

            t = ex.fetch_ticker(sym)
            price = float(t['last'])
            pct = (price - entry) / entry
            if p['side'] == 'short':
                pct = -pct

            # Check TP (+15%) or SL (-10%)
            if pct >= 0.15:
                print(f"[monitor] TP TRIGGERED {sym}: +{pct:.1%} — closing")
                ex.create_order(sym, 'market', 'sell', contracts,
                              None, {'reduceOnly': True})
                del state[sym]
                save(state)
            elif pct <= -0.10 and not state[sym].get('notified'):
                print(f"[monitor] SL TRIGGERED {sym}: {pct:.1%} — closing")
                ex.create_order(sym, 'market', 'sell', contracts,
                              None, {'reduceOnly': True})
                del state[sym]
                save(state)
            elif pct <= -0.07 and not state[sym].get('notified'):
                state[sym]['notified'] = True
                save(state)
                print(f"[monitor] WARNING {sym}: {pct:.1%} — approaching -10% SL")

        time.sleep(10)
    except KeyboardInterrupt:
        break
    except Exception as e:
        print(f"[monitor] Error: {e}")
        time.sleep(10)
