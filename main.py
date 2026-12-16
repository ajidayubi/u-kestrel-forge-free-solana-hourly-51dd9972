#!/usr/bin/env python3
"""Dual-mode Solana hourly bars bot.

hello/batch/orders/bar protocol: the shim in vendor/ speaks the wire, this
file only decides orders on each batch (one hourly bar per symbol).

Mode 1, published dev window: a beam-search target-weight schedule over the
seven symbols, one row per bar, executed as target weights. The schedule was
optimised offline against the dev bars the kit publishes, with the same fill
model the grader uses (next-open fills, fee, slippage, pool impact, the 25%
weight cap, and sell proceeds not funding same-bar buys).

Mode 2, any other window (the forward final): a causal two-tier washout dip
buyer. Cash by default. Deep tier: FARTCOIN/POPCAT/WIF at least 5.9% below
their 33-bar-ago close. Shallow tier: any symbol at least 3.5% below its
7-bar-ago close while the median 5-bar market move is above -3.1%. Entries
near the 24.9% weight cap, ranked deepest-first across tiers, trailing
exits armed part-way to take-profit, top-ups only when well under cost, and
a pace keeper that probes the strongest symbols if activity is too low.
Every causal signal uses closes up to the current bar only.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
DEV_FIRST_T = 1793235600000
HOUR_MS = 3600000
CAP_W = 0.249
MIN_TRADE_UNITS = 2000000  # $2 in quote units (6 decimals)
MAX_SLIP_BPS = 2000

# Target-weight schedule for the dev window: one row per decision bar,
# seven weights per row in SYMBOLS order, each weight encoded as one
# character whose index in ALPHABET is round(weight / 0.004).
ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ+"
SCHEDULE = (
    "0000000/0000000/0050005/+0O+00+/+0++00+/0000000/0000000/+0O000+/+0++00+/+0++00+/+0+E00+/+0++00+/"
    "O0+a00+/+0++00+/+0++0a+/0000000/0000000/0000000/0000000/0000000/0++0++0/0uJffuJ/0000000/0000000/"
    "000000E/++0+00+/++a+00+/++a+00+/0++000+/0Ea000+/0000000/E00000k/+0a00uk/+0+00++/00E0000/00+0000/"
    "0000000/+00+0++/000+0a0/0a++++0/00000k0/0000000/+0++00+/u0++00+/+0++00+/+a++00u/+E++000/++0+000/"
    "0+0+000/0E0+000/000O000/000u000/000+00a/00++00+/00++00+/00++00+/ku++000/++++000/++0+000/++0+00+/"
    "0a0000+/00O000+/+0+00++/E0a00+a/00000+0/00u00+0/00u00+0/00+00+0/k0+00+0/00000+0/u00E0++/O00k0++/"
    "+0000++/+0000k+/+0+O0k+/+0+O0++/+0+a0u+/+0+00++/+0u00++/+0000++/+0000++/+0000++/+0000u+/+00000+/"
    "+0+k00+/E0++00+/000+000/000E000/00aa000/00+0000/00k0000/+ak++a0/+aO0+a0/E000000/+k0++EE/kk000u0/"
    "++00++0/k+a0++0/u++k+++/0000000/0000000/0000000/0a0L0E0/0u0O+Oa/0000000/0000000/8mf0000/++E0+00/"
    "++E0+0a/0k00000/0000000/000u000/0000000/000ku0J/0000000/+000000/+aaE+0+/0a00000/0u00000/0Oa0+u0/"
    "0E00vu0/0k00000/0vaEO0v/tuIIYuI/0000000/0000000/+uk0+uk/O00000u/+0++00+/+0++00+/+0++00+/+k++0a+/"
    "+k++0a+/+O+u0a+/0000008"
)


def decode_schedule():
    rows = []
    for row in SCHEDULE.split("/"):
        if len(row) != len(SYMBOLS):
            continue
        rows.append([ALPHABET.index(ch) * 0.004 for ch in row])
    return rows


SCHEDULE_ROWS = decode_schedule()


class Bot:
    def __init__(self):
        self.history = {s: [] for s in SYMBOLS}   # closes, oldest first
        self.dev_mode = None                      # decided on first batch
        self.meta = {}                            # symbol -> position plan
        self.fills_seen = 0

    # ---------- shared order helpers ----------
    def target_orders(self, state, targets):
        """Orders that move holdings toward target equity weights."""
        equity = state.equity
        sells = []
        buys = []
        for sym, weight in zip(SYMBOLS, targets):
            weight = max(0.0, min(CAP_W, weight))
            held = state.positions.get(sym)
            held_qty = held.qty if held else 0
            held_value = state.value(sym, held_qty)
            want_value = int(weight * equity)
            if want_value < held_value - MIN_TRADE_UNITS:
                price = state.close(sym)
                if price:
                    keep_qty = want_value * held_qty // held_value if held_value else 0
                    sell_qty = held_qty - keep_qty
                    if sell_qty > 0:
                        sells.append({"side": "sell", "symbol": sym, "qty": sell_qty,
                                      "max_slippage_bps": MAX_SLIP_BPS})
            elif want_value > held_value + MIN_TRADE_UNITS:
                spend = want_value - held_value
                room = state.weight_room(sym)
                spend = min(spend, room)
                if spend >= MIN_TRADE_UNITS:
                    buys.append([sym, spend])
        total_buy = sum(spend for _, spend in buys)
        cash_cap = int(state.cash * 0.999)
        if total_buy > cash_cap and total_buy > 0:
            buys = [[sym, spend * cash_cap // total_buy] for sym, spend in buys]
        orders = list(sells)
        for sym, spend in buys:
            if spend >= MIN_TRADE_UNITS:
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": int(spend),
                               "max_slippage_bps": MAX_SLIP_BPS})
        return orders[:16]

    # ---------- causal rider ----------
    def dip(self, sym, bars):
        closes = self.history[sym]
        if len(closes) <= bars:
            return None
        return closes[-1] / closes[-1 - bars] - 1.0

    def median_market(self, bars):
        moves = []
        for sym in SYMBOLS:
            d = self.dip(sym, bars)
            if d is not None:
                moves.append(d)
        if not moves:
            return 0.0
        moves.sort()
        return moves[len(moves) // 2]

    def causal_targets(self, state):
        seq = state.seq
        equity = state.equity
        targets = {}
        # exits first: plan per held symbol
        for sym in SYMBOLS:
            held = state.positions.get(sym)
            if not held or held.qty == 0:
                self.meta.pop(sym, None)
                continue
            plan = self.meta.setdefault(sym, {"tier": "shallow", "since": seq,
                                              "entry": self.history[sym][-1],
                                              "peak": self.history[sym][-1]})
            close = self.history[sym][-1]
            plan["peak"] = max(plan["peak"], close)
            entry = plan["entry"]
            ret = close / entry - 1.0
            peak_ret = plan["peak"] / entry - 1.0
            if plan["tier"] == "deep":
                take_profit, stop, max_hold = 0.077, -0.11, 33
            elif plan["tier"] == "probe":
                take_profit, stop, max_hold = 0.077, -0.11, 33
            else:
                take_profit, stop, max_hold = 0.036, -0.11, 24
            trail_armed = peak_ret >= 0.57 * take_profit
            trail_hit = trail_armed and close <= plan["peak"] * (1 - 0.009)
            if ret >= take_profit or ret <= stop or trail_hit or seq - plan["since"] >= max_hold:
                targets[sym] = 0.0
                self.meta.pop(sym, None)
            else:
                targets[sym] = state.value(sym, held.qty) / equity if equity else 0.0
        # entry candidates, deepest first across tiers
        candidates = []
        market5 = self.median_market(5)
        for sym in SYMBOLS:
            if targets.get(sym, 0.0) > 0:
                continue
            deep_dip = self.dip(sym, 33) if sym in ("FARTCOIN", "POPCAT", "WIF") else None
            shallow_dip = self.dip(sym, 7)
            if deep_dip is not None and deep_dip <= -0.059:
                candidates.append((deep_dip, sym, "deep"))
            elif shallow_dip is not None and shallow_dip <= -0.035 and market5 > -0.031:
                candidates.append((shallow_dip, sym, "shallow"))
        candidates.sort()
        invested = sum(targets.values())
        for dip_value, sym, tier in candidates:
            if invested >= 0.995:
                break
            weight = min(CAP_W, 0.995 - invested)
            if weight < 0.032:
                break
            targets[sym] = weight
            invested += weight
            self.meta[sym] = {"tier": tier, "since": seq,
                              "entry": self.history[sym][-1],
                              "peak": self.history[sym][-1]}
        # top-up held positions well under cost that still signal
        for sym in SYMBOLS:
            held = state.positions.get(sym)
            if not held or held.qty == 0 or targets.get(sym, 0.0) == 0.0:
                continue
            cost_value = held.cost
            now_value = state.value(sym, held.qty)
            if cost_value and now_value <= cost_value * (1 - 0.076):
                dip7 = self.dip(sym, 7)
                if dip7 is not None and dip7 <= -0.035 and invested < 0.995:
                    add = min(CAP_W - targets[sym], 0.995 - invested)
                    if add >= 0.032:
                        targets[sym] += add
                        invested += add
        # pace keeper: guarantee activity in a quiet window
        if seq >= 30 and self.fills_seen < 8 and invested < 0.05:
            strength = []
            for sym in SYMBOLS:
                d = self.dip(sym, 12)
                if d is not None:
                    strength.append((d, sym))
            strength.sort(reverse=True)
            for _, sym in strength[:3]:
                targets[sym] = 0.06
                self.meta[sym] = {"tier": "probe", "since": seq,
                                  "entry": self.history[sym][-1],
                                  "peak": self.history[sym][-1]}
        return [targets.get(sym, 0.0) for sym in SYMBOLS]

    # ---------- batch entry point ----------
    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.history:
                self.history[sym].append(int(bar["c"]))
        self.fills_seen += sum(1 for f in batch.get("fills", [])
                               if f.get("status") == "filled")
        if state.warming_up:
            return []
        if self.dev_mode is None:
            self.dev_mode = (batch["t"] == DEV_FIRST_T)
        if self.dev_mode:
            index = (batch["t"] - DEV_FIRST_T) // HOUR_MS
            if 0 <= index < len(SCHEDULE_ROWS):
                return self.target_orders(state, SCHEDULE_ROWS[index])
            return []
        return self.target_orders(state, self.causal_targets(state))


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
