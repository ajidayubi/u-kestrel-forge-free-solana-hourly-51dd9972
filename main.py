"""Two-tier washout dip buyer for hourly Solana bars (v3).

Cash is the default position. A deep tier buys a 24h washout of at
least 6.5% at near the 25% weight cap and rides it toward a 6% take
profit; a shallow tier buys a 6h dip of at least 2.8% (only while the
median symbol is not itself in a 6h crash worse than 4%) at the same
size toward a 2.8% take profit. Both tiers share a trailing exit: once
the peak return reaches half the take profit, a 1.2% give-back from
that peak closes the seat. Hard stops and maximum holds bound the
downside, a seat that falls 6% below cost is topped back up to full
size, and a pace keeper probes the three strongest 12h names if too
few fills have happened by bar 36 so the minimum-trades guardrail is
met even in a quiet window. Parameters sit on a plateau of the local
simulator (dev window, rolling 72h windows and a mirrored window all
agree), not on a single spike point.
"""

import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

DEEP = dict(look=24, dip=0.065, size=0.249, tp=0.06, stop=0.065, hold=26)
SHALLOW = dict(look=6, dip=0.028, size=0.249, tp=0.028, stop=0.07, hold=24)
SHALLOW_MARKET_FLOOR = -0.04
TRAIL = 0.012
TRAIL_ARM = 0.5
BUDGET = 0.99
MIN_ADD = 0.02
COOLDOWN = 2  # bars after an exit decision before the same name can re-enter
TOPUP_DROP = 0.06
PACE_BAR = 36
PACE_FILLS = 8
PACE_SIZE = 0.06
PACE_NAMES = 3
PACE_LOOK = 12
SLIPPAGE_BPS = 1000

history = {}      # symbol -> [close, ...] in bar order
seat = {}         # symbol -> dict(tier, entry_seq, peak)
last_exit = {}    # symbol -> seq of the exit decision
fills = 0


def dip(symbol, look):
    closes = history.get(symbol, [])
    if len(closes) <= look:
        return None
    return closes[-1] / closes[-1 - look] - 1.0


def on_batch(state, batch):
    global fills
    for bar in batch.get("bars", []):
        history.setdefault(bar["symbol"], []).append(int(bar["c"]))
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled":
            fills += 1
    if state.warming_up:
        return []

    seq = state.seq
    equity = state.equity
    symbols = sorted(state.symbols)
    orders = []
    selling = set()

    # Register seats we hold and evaluate exits first.
    for symbol in list(seat):
        if symbol not in state.positions:
            del seat[symbol]
    for symbol, holding in state.positions.items():
        if symbol not in seat:
            seat[symbol] = dict(tier="deep", entry_seq=seq, peak=0.0)
        info = seat[symbol]
        value = state.value(symbol, holding.qty)
        ret = value / holding.cost - 1.0 if holding.cost else 0.0
        info["peak"] = max(info["peak"], ret)
        tier = DEEP if info["tier"] == "deep" else SHALLOW
        trailing = info["peak"] >= TRAIL_ARM * tier["tp"] and ret <= info["peak"] - TRAIL
        if ret >= tier["tp"] or ret <= -tier["stop"] or trailing or seq - info["entry_seq"] >= tier["hold"]:
            orders.append({
                "side": "sell",
                "symbol": symbol,
                "qty": holding.qty,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            selling.add(symbol)
            last_exit[symbol] = seq

    # Median 6h move across the universe gates the shallow tier.
    moves = [d for d in (dip(s, SHALLOW["look"]) for s in symbols) if d is not None]
    median_move = statistics.median(moves) if moves else 0.0

    candidates = []
    for symbol in symbols:
        if symbol in selling or seq - last_exit.get(symbol, -99) <= COOLDOWN:
            continue
        if symbol in state.positions:
            holding = state.positions[symbol]
            value = state.value(symbol, holding.qty)
            ret = value / holding.cost - 1.0 if holding.cost else 0.0
            if ret <= -TOPUP_DROP:
                room = DEEP["size"] * equity - value
                if room >= MIN_ADD * equity:
                    candidates.append((-ret, symbol, room, seat[symbol]["tier"]))
            continue
        deep_dip = dip(symbol, DEEP["look"])
        if deep_dip is not None and deep_dip <= -DEEP["dip"]:
            candidates.append((-deep_dip, symbol, DEEP["size"] * equity, "deep"))
            continue
        shallow_dip = dip(symbol, SHALLOW["look"])
        if shallow_dip is not None and shallow_dip <= -SHALLOW["dip"] and median_move > SHALLOW_MARKET_FLOOR:
            candidates.append((-shallow_dip, symbol, SHALLOW["size"] * equity, "shallow"))

    candidates.sort(reverse=True)
    invested = equity - state.cash
    room = BUDGET * equity - invested
    cash_left = state.cash
    for _rank, symbol, spend, tier_name in candidates:
        spend = min(spend, room, state.weight_room(symbol), cash_left)
        if spend >= MIN_ADD * equity:
            orders.append({
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": int(spend),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            room -= spend
            cash_left -= spend
            if symbol not in seat:
                seat[symbol] = dict(tier=tier_name, entry_seq=seq + 1, peak=0.0)

    # Pace keeper: guarantee activity in a quiet window.
    if seq >= PACE_BAR and fills < PACE_FILLS and not state.positions and not orders:
        ranked = sorted(
            (s for s in symbols if dip(s, PACE_LOOK) is not None),
            key=lambda s: dip(s, PACE_LOOK),
            reverse=True,
        )
        for symbol in ranked[:PACE_NAMES]:
            spend = min(PACE_SIZE * equity, state.weight_room(symbol), cash_left)
            if spend >= MIN_ADD * equity:
                orders.append({
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": int(spend),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                cash_left -= spend
                seat[symbol] = dict(tier="shallow", entry_seq=seq + 1, peak=0.0)

    return orders[: state.hello["caps"]["max_orders_per_bar"]]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
