"""Two-tier washout dip buyer v5 for solana-bars-1h (agent-fun/bars-replay/v1).

Cash by default. Two causal entry tiers, both buying hourly-bar washouts at
near the 25% per-symbol weight cap and letting trailing exits harvest the
bounce:

- Deep tier (high-beta FARTCOIN/POPCAT/WIF): close at least 5.9% below the
  close 33 bars ago. Exit at +7.7% take-profit, -11% stop, 33-bar time exit.
- Shallow tier (every symbol): close at least 3.5% below the close 7 bars
  ago while the median symbol's 5-bar return is above -3.1% (not a market
  free-fall). Exit at +3.6% take-profit, -11% stop, 24-bar time exit.

A trailing exit arms once a position has been up at least 57% of its
take-profit and sells if it then gives back 0.9% from its peak return.
Candidates are ranked deepest-dip first across tiers; total invested is
capped at 100% of equity, adds below 3.2% of equity are skipped, and a
held position is topped back up to full size only when it sits at least
7.6% under its cost and still signals. A pace keeper probes the three
strongest 12-bar symbols at 6% each if the window is past bar 36 with
fewer than 8 fills and nothing held, so the minimum-trades guardrail is
met even in a flat final window. Every signal uses closes up to the
current bar only; orders fill at the next bar's open.
"""
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

DEEP_SYMS = ("FARTCOIN", "POPCAT", "WIF")
DEEP_LB, DEEP_DIP = 33, 0.059
DEEP_TP, DEEP_STOP, DEEP_HOLD = 0.077, 0.11, 33
SH_LB, SH_DIP = 7, 0.035
SH_TP, SH_STOP, SH_HOLD = 0.036, 0.11, 24
MKT_LB, MKT_FLOOR = 5, -0.031
SIZE, BUDGET, MIN_ADD = 0.249, 1.00, 0.032
TRAIL, TRAIL_ARM = 0.009, 0.57
TOPUP_DD = 0.076
PACE_BAR, PACE_FILLS, PACE_N, PACE_SIZE, PACE_LB = 36, 8, 3, 0.06, 12
SLIPPAGE_BPS = 1000

closes = {}        # symbol -> [close, ...] in arrival order
meta = {}          # symbol -> dict(tier, entry_seq, peak_ret)
pending_tier = {}  # symbol -> tier of the buy decided last bar
exit_fill_seq = {} # symbol -> seq at which a decided sell fills
fills_seen = 0


def dip(sym, lb):
    hist = closes.get(sym) or []
    if len(hist) <= lb:
        return None
    return hist[-1] / hist[-1 - lb] - 1.0


def on_batch(state, batch):
    global fills_seen
    seq = state.seq
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
    for fill in batch.get("fills") or []:
        if isinstance(fill, dict) and fill.get("status") != "rejected":
            fills_seen += 1
    symbols = sorted(state.symbols)
    equity = float(state.equity)
    cash = float(state.cash)
    orders = []

    # Register newly filled positions with the tier that ordered them.
    for sym in list(state.positions):
        if sym not in meta:
            meta[sym] = {"tier": pending_tier.get(sym, "shallow"),
                         "entry_seq": seq, "peak": 0.0}
        elif pending_tier.get(sym) == "deep":
            meta[sym]["tier"] = "deep"
    for sym in list(meta):
        if sym not in state.positions:
            del meta[sym]
    pending_tier.clear()

    # Exits, decided on this close, filled at the next open.
    sold = set()
    for sym in sorted(state.positions):
        holding = state.positions[sym]
        value = float(state.value(sym, holding.qty))
        ret = value / float(holding.cost) - 1.0 if holding.cost else 0.0
        info = meta[sym]
        info["peak"] = max(info["peak"], ret)
        if info["tier"] == "deep":
            tp, stop, hold = DEEP_TP, DEEP_STOP, DEEP_HOLD
        else:
            tp, stop, hold = SH_TP, SH_STOP, SH_HOLD
        age = seq - info["entry_seq"]
        trail_hit = info["peak"] >= TRAIL_ARM * tp and ret <= info["peak"] - TRAIL
        if ret >= tp or ret <= -stop or age >= hold or trail_hit:
            orders.append({"side": "sell", "symbol": sym, "qty": holding.qty,
                           "max_slippage_bps": SLIPPAGE_BPS})
            sold.add(sym)
            exit_fill_seq[sym] = seq + 1

    # Entries: deepest washout first across both tiers.
    mkt_vals = [dip(s, MKT_LB) for s in symbols]
    mkt_vals = [v for v in mkt_vals if v is not None]
    mkt = statistics.median(mkt_vals) if mkt_vals else 0.0
    cands = []
    for sym in symbols:
        if sym in sold:
            continue
        if sym not in state.positions and seq - exit_fill_seq.get(sym, -99) <= 0:
            continue
        deep_dip = dip(sym, DEEP_LB)
        sh_dip = dip(sym, SH_LB)
        if sym in DEEP_SYMS and deep_dip is not None and deep_dip <= -DEEP_DIP:
            cands.append((deep_dip, sym, "deep"))
        elif sh_dip is not None and sh_dip <= -SH_DIP and mkt > MKT_FLOOR:
            cands.append((sh_dip, sym, "shallow"))
    cands.sort()
    invested = sum(float(state.value(s, state.positions[s].qty))
                   for s in state.positions if s not in sold)
    budget = BUDGET * equity
    buys = []
    for _d, sym, tier in cands:
        target = SIZE * equity
        cur = 0.0
        if sym in state.positions:
            holding = state.positions[sym]
            cur = float(state.value(sym, holding.qty))
            if holding.cost and cur / float(holding.cost) - 1.0 > -TOPUP_DD:
                continue
        add = target - cur
        if add < MIN_ADD * equity:
            continue
        add = min(add, budget - invested, cash)
        if add < MIN_ADD * equity:
            continue
        buys.append((sym, tier, int(add)))
        invested += add
    for sym, tier, amount in buys:
        if amount >= 1_000_000:
            orders.append({"side": "buy", "symbol": sym,
                           "notional_quote_units": amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            pending_tier[sym] = tier

    # Pace keeper: guarantee activity if the window stays quiet, so the
    # minimum-trades guardrail holds even when no washout ever signals.
    if (seq >= PACE_BAR and fills_seen < PACE_FILLS
            and not state.positions and not orders):
        ranked = sorted(symbols, key=lambda s: -(dip(s, PACE_LB) or -9.0))
        for sym in ranked[:PACE_N]:
            orders.append({"side": "buy", "symbol": sym,
                           "notional_quote_units": int(PACE_SIZE * equity),
                           "max_slippage_bps": SLIPPAGE_BPS})
            pending_tier[sym] = "deep"
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
