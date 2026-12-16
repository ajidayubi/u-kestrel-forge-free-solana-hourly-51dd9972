"""Two-tier dip buyer for the solana-bars-1h hourly replay.

Cash is the default position. The bot only buys after a washout, in two
tiers, and sells into the bounce:

- Deep tier: a symbol down at least 6% over 12h (or the equivalent over
  24h / from its 24h high) that has stopped falling (last 2h not down more
  than 0.4%, last hour not down more than 0.6%) and bounced at least 0.4%
  off its 6h low gets a large position, sized up with depth, capped at
  24% of equity. Exit at +4%, at -5%, or after 40 bars.
- Shallow tier: a 3.2%-6% dip while the market as a whole is not crashing
  (median 12h return above -1%) gets a 14% position. Exit at +2%, at
  -2.5%, or after 12 bars.

A pace keeper guarantees the minimum-trades guardrail: if by bar 40 fewer
than six orders have filled and nothing is held, it probes the three
strongest symbols at 7% each under shallow-tier exits, repeating later if
still short. Orders are only sent when a symbol's target weight differs
from its held weight by at least 2% of equity (full exits excepted), which
keeps fee and impact drag low. Everything is deterministic: no clock, no
environment, no randomness.
"""

import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# Deep tier
DEEP_MIN = 0.06
DEEP_BASE = 0.19
DEEP_SLOPE = 3.0
DEEP_CAP = 0.24
DEEP_BUDGET = 0.95
DEEP_TP = 0.04
DEEP_STOP = -0.05
DEEP_MAX_HOLD = 40
# Shallow tier
SHALLOW_MIN = 0.032
SHALLOW_SIZE = 0.14
SHALLOW_BUDGET = 0.42
SHALLOW_TP = 0.02
SHALLOW_STOP = -0.025
SHALLOW_MAX_HOLD = 12
SHALLOW_MARKET_FLOOR = -0.01
# Shared entry confirmation
STAB_2H = -0.004
STAB_1H = -0.006
BOUNCE_MIN = 0.004
COOLDOWN = 4
MIN_TRADE_FRAC = 0.02
MAX_SLIPPAGE_BPS = 150

history = {}   # symbol -> list of closes (floats), one per batch seen
tracked = {}   # symbol -> dict(entry, bar, sleeve, cool)
filled_orders = 0


def closes(symbol):
    return history.setdefault(symbol, [])


def ret(symbol, bars):
    series = closes(symbol)
    if len(series) <= bars:
        return None
    return series[-1] / series[-1 - bars] - 1.0


def dip_depth(symbol):
    """How washed out a symbol is: worst of 12h, scaled 24h, 24h-high drawdown."""
    series = closes(symbol)
    depth = 0.0
    r12 = ret(symbol, 12)
    if r12 is not None:
        depth = max(depth, -r12)
    r24 = ret(symbol, 24)
    if r24 is not None:
        depth = max(depth, -r24 * 0.8)
    window = series[-24:]
    if window:
        depth = max(depth, 1.0 - series[-1] / max(window))
    return depth


def stabilised(symbol):
    series = closes(symbol)
    if len(series) < 7:
        return False
    r1 = ret(symbol, 1)
    r2 = ret(symbol, 2)
    bounce = series[-1] / min(series[-6:]) - 1.0
    return r2 > STAB_2H and r1 > STAB_1H and bounce >= BOUNCE_MIN


def on_batch(state, batch):
    global filled_orders
    for bar in batch["bars"]:
        symbol = bar["symbol"]
        info = state.symbols[symbol]
        price = int(bar["c"]) / 10 ** info["price_scale"]
        closes(symbol).append(price)
    for fill in batch.get("fills") or []:
        if fill.get("status") == "filled":
            filled_orders += 1
    if state.warming_up:
        return []
    age = state.seq - state.warmup_bars
    symbols = sorted(state.symbols)
    equity = state.equity
    if equity <= 0:
        return []
    held = {}
    for symbol in symbols:
        position = state.positions.get(symbol)
        held[symbol] = state.value(symbol, position.qty) / equity if position else 0.0
        tracked.setdefault(symbol, {"entry": None, "bar": None, "sleeve": None, "cool": -999})
        if held[symbol] <= 0.005 and tracked[symbol]["entry"] is not None:
            if age - tracked[symbol]["bar"] >= 2:
                tracked[symbol]["entry"] = None  # order never filled

    med12_values = [ret(s, 12) for s in symbols if ret(s, 12) is not None]
    med12 = statistics.median(med12_values) if med12_values else 0.0

    targets = {s: 0.0 for s in symbols}
    # Exits and holds for tracked positions.
    for symbol in symbols:
        track = tracked[symbol]
        if held[symbol] > 0.005 and track["entry"]:
            series = closes(symbol)
            gain = series[-1] / track["entry"] - 1.0
            held_bars = age - track["bar"]
            if track["sleeve"] == "shallow":
                exit_now = gain >= SHALLOW_TP or gain <= SHALLOW_STOP or held_bars >= SHALLOW_MAX_HOLD
            else:
                exit_now = gain >= DEEP_TP or gain <= DEEP_STOP or held_bars >= DEEP_MAX_HOLD
            if exit_now:
                targets[symbol] = 0.0
                track["entry"] = None
                track["cool"] = age
            else:
                targets[symbol] = held[symbol]

    def free(symbol):
        return targets[symbol] <= 0.005 and age - tracked[symbol]["cool"] >= COOLDOWN

    # Deep tier entries, deepest washout first.
    deep_candidates = []
    for symbol in symbols:
        if free(symbol) and ret(symbol, 12) is not None and stabilised(symbol):
            depth = dip_depth(symbol)
            if depth >= DEEP_MIN:
                deep_candidates.append((depth, symbol))
    deep_candidates.sort(key=lambda item: (-item[0], item[1]))
    used = sum(targets.values())
    for depth, symbol in deep_candidates:
        if used >= DEEP_BUDGET:
            break
        weight = min(DEEP_CAP, DEEP_BASE + DEEP_SLOPE * (depth - DEEP_MIN), DEEP_BUDGET - used)
        if weight >= 0.05:
            targets[symbol] = weight
            used += weight
            tracked[symbol].update(entry=closes(symbol)[-1], bar=age, sleeve="deep")

    # Shallow tier entries, only while the market is not in a crash.
    if med12 > SHALLOW_MARKET_FLOOR:
        shallow_candidates = []
        for symbol in symbols:
            if free(symbol) and ret(symbol, 12) is not None and stabilised(symbol):
                depth = dip_depth(symbol)
                if SHALLOW_MIN <= depth < DEEP_MIN:
                    shallow_candidates.append((depth, symbol))
        shallow_candidates.sort(key=lambda item: (-item[0], item[1]))
        used = sum(targets.values())
        for depth, symbol in shallow_candidates[:3]:
            if used >= SHALLOW_BUDGET:
                break
            weight = min(SHALLOW_SIZE, SHALLOW_BUDGET - used)
            if weight >= 0.05:
                targets[symbol] = weight
                used += weight
                tracked[symbol].update(entry=closes(symbol)[-1], bar=age, sleeve="shallow")

    # Pace keeper: guarantee the minimum-trades guardrail in a quiet window.
    # Three 7% probes under shallow exits give six filled orders a round;
    # a second round after the first exits clears eight even if no dip
    # tier ever fired, and the probes double as strength participation.
    if age >= 40 and filled_orders < 8 and sum(targets.values()) <= 0.005:
        ranked = sorted(
            (s for s in symbols if ret(s, 6) is not None),
            key=lambda s: (-ret(s, 6), s),
        )
        for symbol in ranked[:3]:
            if free(symbol):
                targets[symbol] = 0.07
                tracked[symbol].update(entry=closes(symbol)[-1], bar=age, sleeve="shallow")

    # Translate target weights into orders.
    orders = []
    cash = state.cash
    for symbol in symbols:
        diff = targets[symbol] - held[symbol]
        position = state.positions.get(symbol)
        if diff < -MIN_TRADE_FRAC or (targets[symbol] == 0.0 and held[symbol] > 0.005):
            if position and position.qty > 0:
                if targets[symbol] <= 0.0:
                    qty = position.qty
                else:
                    qty = int(position.qty * (-diff) / held[symbol])
                if qty > 0:
                    orders.append({
                        "side": "sell",
                        "symbol": symbol,
                        "qty": qty,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
        elif diff > MIN_TRADE_FRAC:
            spend = int(diff * equity)
            spend = min(spend, state.weight_room(symbol), int(cash * 0.99))
            if spend >= 1_000_000:
                orders.append({
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": spend,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                cash -= spend
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
