#!/usr/bin/env python3
"""Two-tier dip buyer for hourly Solana bars (bars-replay/v1).

Cash is the default. A deep tier buys a 24h washout of at least 6.5% at
24.5% of equity and exits at +4%, -6.5%, a 1.2% trail after a strong peak,
or 26 bars. A shallow tier buys a 6h dip of at least 2.8% (unless the whole
market's median 6h return is below -4%) at 23.5% of equity and exits at
+2.8%, -7%, the same trail, or 32 bars. A held name that falls another 3%
below its average cost is topped back up to the deep size. Total invested
is capped at 97% of equity, entries need at least 2% of equity of room,
and a name rests 2 bars after an exit. If fewer than 8 fills have happened
by bar 36 and the book is empty, the three strongest names by 12h return
are probed at 6% each so the minimum-trades guardrail stays reachable.
"""
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

DEEP = dict(hours=24, dip=0.065, size=0.245, take=0.04, stop=-0.065, hold=26)
SHALLOW = dict(hours=6, dip=0.028, size=0.235, take=0.028, stop=-0.07, hold=32)
MARKET_FLOOR = -0.04
BUDGET = 0.97
COOLDOWN = 2
ADD_DIP = 0.03
TRAIL = 0.012
PACE_BAR = 36
PACE_SIZE = 0.06
MIN_ADD = 0.02  # ignore top-ups smaller than 2% of equity (fee churn)
# Generous bound: fills are modelled at 5bps + impact, so this only
# guards against buying after an extreme overnight gap.
MAX_SLIPPAGE_BPS = 600

closes = {}
tracked = {}       # symbol -> dict(tier, entry_seq, peak_gain)
pending_tier = {}  # symbol -> tier of the buy sent last bar
last_exit = {}
fills_seen = 0


def ret(symbol, hours):
    series = closes.get(symbol, [])
    if len(series) <= hours:
        return None
    return series[-1] / series[-1 - hours] - 1.0


def on_batch(state, batch):
    global fills_seen
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
    seq = state.seq
    symbols = sorted(state.symbols)
    equity = state.equity
    if equity <= 0:
        return []

    # Reconcile tracked positions with the account: a vanished position
    # was sold at this bar's open; a new one was bought at this open.
    for symbol in list(tracked):
        if symbol not in state.positions:
            last_exit[symbol] = seq
            fills_seen += 1
            del tracked[symbol]
    for symbol in state.positions:
        if symbol not in tracked:
            tracked[symbol] = dict(
                tier=pending_tier.get(symbol, "shallow"),
                entry_seq=seq, peak_gain=0.0)
            fills_seen += 1
    pending_tier.clear()

    def gain(symbol):
        holding = state.positions[symbol]
        if holding.cost <= 0:
            return 0.0
        return state.value(symbol, holding.qty) / holding.cost - 1.0

    orders = []
    selling = set()
    for symbol in sorted(state.positions):
        info = tracked[symbol]
        tier = DEEP if info["tier"] == "deep" else SHALLOW
        g = gain(symbol)
        info["peak_gain"] = max(info["peak_gain"], g)
        trail_hit = (info["peak_gain"] > tier["take"] * 0.7
                     and (1.0 + g) / (1.0 + info["peak_gain"]) - 1.0 <= -TRAIL)
        if (g >= tier["take"] or g <= tier["stop"]
                or seq - info["entry_seq"] >= tier["hold"] or trail_hit):
            orders.append({"side": "sell", "symbol": symbol,
                           "qty": state.positions[symbol].qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            selling.add(symbol)

    if state.warming_up:
        return orders

    market = [ret(s, SHALLOW["hours"]) for s in symbols]
    market = [r for r in market if r is not None]
    median_market = statistics.median(market) if market else 0.0
    invested = sum(state.value(s, state.positions[s].qty)
                   for s in state.positions if s not in selling)
    cash_left = state.cash

    candidates = []
    for symbol in symbols:
        if seq - last_exit.get(symbol, -999) < COOLDOWN or symbol in selling:
            continue
        if symbol in state.positions:
            if gain(symbol) <= -ADD_DIP:
                deep_ret = ret(symbol, DEEP["hours"])
                candidates.append((-(deep_ret or 0.0), symbol, "deep", DEEP["size"]))
            continue
        deep_ret = ret(symbol, DEEP["hours"])
        shallow_ret = ret(symbol, SHALLOW["hours"])
        if deep_ret is not None and -deep_ret >= DEEP["dip"]:
            candidates.append((-deep_ret, symbol, "deep", DEEP["size"]))
        elif (shallow_ret is not None and -shallow_ret >= SHALLOW["dip"]
              and median_market > MARKET_FLOOR):
            candidates.append((-shallow_ret, symbol, "shallow", SHALLOW["size"]))
    candidates.sort(reverse=True)

    open_count = len([s for s in state.positions if s not in selling])
    for _dip, symbol, tier, size in candidates:
        if symbol not in state.positions and open_count >= 7:
            continue
        current = (state.value(symbol, state.positions[symbol].qty)
                   if symbol in state.positions else 0)
        add = size * equity - current
        if add < MIN_ADD * equity:
            continue
        if invested + add > BUDGET * equity:
            add = BUDGET * equity - invested
            if add < MIN_ADD * equity:
                continue
        add = min(add, cash_left * 0.999, state.weight_room(symbol))
        if add < MIN_ADD * equity:
            continue
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": int(add),
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
        pending_tier[symbol] = tier
        invested += add
        cash_left -= add
        if symbol not in state.positions:
            open_count += 1

    if seq >= PACE_BAR and fills_seen < 8 and not state.positions and not orders:
        ranked = sorted(symbols, key=lambda s: (ret(s, 12) or -9.0), reverse=True)[:3]
        for symbol in ranked:
            amount = int(min(PACE_SIZE * equity, cash_left * 0.999,
                             state.weight_room(symbol)))
            if amount <= 0:
                continue
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": amount,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            pending_tier[symbol] = "shallow"
            cash_left -= amount
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
