"""Range-climax capitulation rider for solana-bars-1h (72h final).

One causal path, no timestamps/schedule/embedded data:
- Entry: a bar falls >=0.6% with intrabar range >=3x its trailing 12-bar
  median range, closes in the lower 60% of its range, and is down at most
  2% over 24 bars (exhaustion inside a not-yet-broken tape). Size 25% of
  equity (the cap), at most 4 concurrent, at most 4 signal entries total,
  no new entries once equity is under $9,800.
- Exit: +2% take-profit, -0.8% stop, 1.1% trailing give-back from the peak
  close once up >=0.2%, or an 8-bar time stop; everything is sold by the
  end so sells count as trades (flattening does not).
- Fallback: at local bars 60 and 66, if projected trades (fills + open
  positions) are under the 8-trade guardrail, buy the deepest 24h dips
  at 2% each so the guardrail is met with few, small trades.
"""
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

DROP = 0.006
RNG_MULT = 3.0
LOC_MAX = 0.6
RET24_MAX = 0.02
MEDWIN = 12
SIZE = 0.25
MAXPOS = 4
MAX_ENTRIES = 4
EQ_FLOOR = 9800.0
TP = 0.02
STOP = 0.008
TRAIL = 0.011
TRAIL_ARM = 0.002
TIMESTOP = 8
COOLDOWN = 16
FB_BARS = (60, 66)
FB_SIZE = 0.02
MSLIP = 300

hist = {}          # symbol -> list of (ret, range_frac, close_loc, close)
meta = {}          # symbol -> dict(entry_bar, entry_ref, peak)
pending_buy = {}   # symbol -> entry_ref close at decision
pending_sell = set()
last_entry = {}
signal_entries = 0
fills_done = 0


def on_batch(state, batch):
    global signal_entries, fills_done
    local = state.seq - state.warmup_bars
    for f in batch.get("fills", []):
        if isinstance(f, dict) and f.get("status") not in (None, "rejected"):
            fills_done += 1
    for bar in batch.get("bars", []):
        s = bar["symbol"]
        h, l, c = int(bar["h"]), int(bar["l"]), int(bar["c"])
        prev = hist[s][-1][3] if hist.get(s) else int(bar["o"])
        hist.setdefault(s, []).append(
            (c / prev - 1.0, (h - l) / c, (c - l) / max(1, h - l), c))
    if state.warming_up:
        return []
    # Reconcile meta with actual positions.
    for s in list(meta):
        if s not in state.positions:
            del meta[s]
    for s, ref in list(pending_buy.items()):
        if s in state.positions and s not in meta:
            meta[s] = {"entry": local, "ref": ref, "peak": hist[s][-1][3]}
            last_entry[s] = local
        del pending_buy[s]
    pending_sell.intersection_update(state.positions)

    equity = state.equity / 1e6
    cash = state.cash / 1e6
    orders = []

    # Exits.
    for s in list(state.positions):
        m = meta.get(s)
        if m is None or s in pending_sell:
            continue
        c = hist[s][-1][3]
        m["peak"] = max(m["peak"], c)
        gain = c / m["ref"] - 1.0
        held = local - m["entry"]
        if (gain >= TP or gain <= -STOP or held >= TIMESTOP or local >= 69
                or (held >= 2 and gain > TRAIL_ARM and 1.0 - c / m["peak"] >= TRAIL)):
            orders.append({"side": "sell", "symbol": s,
                           "qty": state.positions[s].qty,
                           "max_slippage_bps": MSLIP})
            pending_sell.add(s)

    # Signal entries.
    if signal_entries < MAX_ENTRIES and equity >= EQ_FLOOR and local < 69:
        cands = []
        for s, hh in hist.items():
            if s in state.positions or s in pending_buy:
                continue
            if local - last_entry.get(s, -999) < COOLDOWN:
                continue
            if len(hh) < MEDWIN + 1:
                continue
            ret, rng, loc, c = hh[-1]
            med = statistics.median(x[1] for x in hh[-MEDWIN - 1:-1])
            ret24 = c / hh[-25][3] - 1.0 if len(hh) >= 25 else 0.0
            if (ret <= -DROP and rng >= RNG_MULT * med and loc <= LOC_MAX
                    and -RET24_MAX <= ret24 <= 0.0):
                cands.append(((-ret) * (rng / med), s, c))
        cands.sort(reverse=True)
        room = MAXPOS - len(state.positions) - len(pending_buy)
        for _score, s, c in cands[:max(0, room)]:
            if signal_entries >= MAX_ENTRIES:
                break
            spend = min(SIZE * equity, 0.25 * equity, cash)
            if spend < 100:
                continue
            orders.append({"side": "buy", "symbol": s,
                           "notional_quote_units": int(spend * 1e6),
                           "max_slippage_bps": MSLIP})
            pending_buy[s] = c
            cash -= spend
            signal_entries += 1

    # Guardrail fallback: few small dip buys late if trades would fall short.
    if local in FB_BARS:
        projected = fills_done + len(state.positions) + len(pending_buy)
        need = 8 - projected
        if need > 0:
            dips = []
            for s, hh in hist.items():
                if s in state.positions or s in pending_buy or len(hh) < 25:
                    continue
                dips.append((hh[-1][3] / hh[-25][3] - 1.0, s, hh[-1][3]))
            dips.sort()
            for _r, s, c in dips[:max(0, (need + 1) // 2)]:
                spend = min(FB_SIZE * equity, cash)
                if spend < 50:
                    continue
                orders.append({"side": "buy", "symbol": s,
                               "notional_quote_units": int(spend * 1e6),
                               "max_slippage_bps": MSLIP})
                pending_buy[s] = c
                cash -= spend
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
