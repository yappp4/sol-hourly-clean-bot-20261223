# SPDX-License-Identifier: MIT
"""Clean hourly Solana paper bot for make.fun bars-replay/v1.

Two deterministic sleeves over the hourly bar universe, long only:
  * trend sleeve  - vol-adjusted 24h momentum leaders that sit above their
                    48h EMA, sized by score, scaled by market breadth;
  * dip sleeve    - mean-reversion entries when price stretches >1.8% below
                    its 24h EMA without a collapsing 48h trend, exited when
                    the stretch closes.
Rebalanced every 4 scored bars with a 3%-of-equity no-trade band (fees plus
slippage are 15 bps a side, so churn is the enemy), a 6% per-position
stop-loss checked every bar, a hard 25% cap per symbol, and a small
activity floor late in the window so the 8-trade guardrail is met even in
a flat, defensive tape. No clock, no randomness, no network: the same bars
always produce the same orders.
"""

import json
import math
import sys

MAX_WEIGHT = 0.25
BAND = 0.03
STOP_LOSS = 0.94
DIP_ENTER = -0.018
DIP_EXIT = -0.002
REBALANCE_EVERY = 4
SLIPPAGE_BPS = 400


def ema(values, span):
    """Exponential moving average of the last value, seeded at the first."""
    if not values:
        return None
    alpha = 2.0 / (span + 1.0)
    cur = values[0]
    for v in values[1:]:
        cur = alpha * v + (1.0 - alpha) * cur
    return cur


def log_returns(values, lookback):
    out = []
    start = max(1, len(values) - lookback)
    for i in range(start, len(values)):
        if values[i - 1] > 0 and values[i] > 0:
            out.append(math.log(values[i] / values[i - 1]))
    return out


def stdev(values):
    if len(values) < 3:
        return 0.01
    mean = sum(values) / len(values)
    var = sum((v - mean) ** 2 for v in values) / len(values)
    return math.sqrt(var) if var > 0 else 0.01


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        caps = hello.get("caps", {})
        self.max_weight = min(MAX_WEIGHT, caps.get("max_weight_bps", 2500) / 10000.0)
        self.max_orders = int(caps.get("max_orders_per_bar", 16))
        fees = hello.get("fees", {})
        self.min_notional = int(fees.get("min_notional_quote_units", 1000000))
        self.warmup = int(hello.get("warmup_bars", 0))
        self.history = {sym: [] for sym in self.symbols}
        self.dip_held = set()
        self.trades = 0
        self.order_seq = 0
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}

    # -- accounting helpers -------------------------------------------------
    def position_value(self, symbol):
        """Current value of a holding in quote units, at the latest close."""
        pos = self.positions.get(symbol)
        hist = self.history.get(symbol) or []
        if not pos or not hist:
            return 0
        meta = self.symbols[symbol]
        qty_tokens = pos["qty"] / (10 ** int(meta["qty_scale"]))
        return int(qty_tokens * hist[-1] * (10 ** self.quote_scale))

    def qty_for_value(self, symbol, value_quote_units):
        """Raw quantity whose value at the latest close is ~value_quote_units."""
        hist = self.history.get(symbol) or []
        if not hist or hist[-1] <= 0:
            return 0
        meta = self.symbols[symbol]
        tokens = (value_quote_units / (10 ** self.quote_scale)) / hist[-1]
        return int(tokens * (10 ** int(meta["qty_scale"])))

    def next_id(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    # -- strategy -----------------------------------------------------------
    def symbol_stats(self, symbol):
        hist = self.history[symbol]
        if len(hist) < 50:
            return None
        close = hist[-1]
        ema12 = ema(hist, 12)
        ema24 = ema(hist, 24)
        ema48 = ema(hist, 48)
        mom24 = close / hist[-25] - 1.0
        ret48 = close / hist[-49] - 1.0
        vol = max(stdev(log_returns(hist, 24)), 0.0015)
        return {
            "close": close,
            "ema12": ema12,
            "ema24": ema24,
            "ema48": ema48,
            "mom24": mom24,
            "ret48": ret48,
            "vol": vol,
            "dev24": close / ema24 - 1.0,
            "score": mom24 / vol,
        }

    def target_weights(self):
        stats = {}
        for sym in sorted(self.symbols):
            st = self.symbol_stats(sym)
            if st is not None:
                stats[sym] = st
        if not stats:
            return {}
        breadth = sum(1 for st in stats.values() if st["close"] > st["ema48"]) / len(stats)

        # Trend sleeve: momentum leaders in an uptrend, score-sized.
        leaders = [
            sym for sym, st in stats.items()
            if st["mom24"] > 0 and st["close"] > st["ema48"] and st["ema12"] > st["ema48"]
        ]
        leaders.sort(key=lambda s: stats[s]["score"], reverse=True)
        leaders = leaders[:4]
        targets = {}
        if leaders:
            exposure = 0.45 + 0.55 * breadth
            total_score = sum(max(stats[s]["score"], 0.05) for s in leaders)
            for sym in leaders:
                share = max(stats[sym]["score"], 0.05) / total_score
                targets[sym] = min(self.max_weight, 0.85 * exposure * share + 0.04)

        # Dip sleeve: stretched below the 24h EMA, 48h trend not collapsing.
        for sym, st in stats.items():
            if sym in self.dip_held and st["dev24"] > DIP_EXIT:
                self.dip_held.discard(sym)
            elif sym not in self.dip_held and st["dev24"] < DIP_ENTER and st["ret48"] > -0.10:
                self.dip_held.add(sym)
        for sym in sorted(self.dip_held):
            if sym in stats:
                targets[sym] = min(self.max_weight, targets.get(sym, 0.0) + 0.15)

        # Never plan to spend more than 97% of equity.
        total = sum(targets.values())
        if total > 0.97:
            targets = {s: w * 0.97 / total for s, w in targets.items()}
        return targets

    def orders_for_targets(self, targets):
        """Sells first, then buys; a band keeps fee-churning micro-trades out."""
        orders = []
        band = int(BAND * self.equity)
        cash = self.cash
        for sym in sorted(self.positions):
            have = self.position_value(sym)
            want = int(targets.get(sym, 0.0) * self.equity)
            if have - want > band and have > 0:
                sell_value = min(have - want, have)
                qty = self.positions[sym]["qty"] if sell_value >= have else self.qty_for_value(sym, sell_value)
                if qty > 0 and sell_value >= self.min_notional:
                    orders.append({
                        "side": "sell", "client_id": self.next_id(), "symbol": sym,
                        "qty": str(qty), "max_slippage_bps": SLIPPAGE_BPS,
                    })
        for sym in sorted(targets):
            have = self.position_value(sym)
            want = int(targets[sym] * self.equity)
            spend = min(want - have, cash)
            if spend > band and spend >= self.min_notional:
                orders.append({
                    "side": "buy", "client_id": self.next_id(), "symbol": sym,
                    "notional_quote_units": str(spend), "max_slippage_bps": SLIPPAGE_BPS,
                })
                cash -= spend
        return orders[: self.max_orders]

    def stop_loss_orders(self):
        orders = []
        for sym in sorted(self.positions):
            pos = self.positions[sym]
            value = self.position_value(sym)
            if pos["cost"] > 0 and value < STOP_LOSS * pos["cost"]:
                orders.append({
                    "side": "sell", "client_id": self.next_id(), "symbol": sym,
                    "qty": str(pos["qty"]), "max_slippage_bps": SLIPPAGE_BPS,
                })
                self.dip_held.discard(sym)
        return orders

    def activity_floor_order(self, scored_seq):
        """Late-window insurance for the minimum-trades guardrail: one small
        2.5%-of-equity rotation in the strongest symbol, only while the
        filled-trade count is still short."""
        if scored_seq < 52 or self.trades >= 8 or scored_seq % 4 != 0:
            return []
        stats = {}
        for sym in sorted(self.symbols):
            st = self.symbol_stats(sym)
            if st is not None:
                stats[sym] = st
        if not stats:
            return []
        strongest = max(stats, key=lambda s: stats[s]["score"])
        amount = int(0.025 * self.equity)
        if amount < self.min_notional:
            return []
        have = self.position_value(strongest)
        if have >= amount and self.trades % 2 == 1:
            qty = self.qty_for_value(strongest, amount)
            if qty > 0:
                return [{
                    "side": "sell", "client_id": self.next_id(), "symbol": strongest,
                    "qty": str(qty), "max_slippage_bps": SLIPPAGE_BPS,
                }]
            return []
        if self.cash >= amount:
            return [{
                "side": "buy", "client_id": self.next_id(), "symbol": strongest,
                "notional_quote_units": str(amount), "max_slippage_bps": SLIPPAGE_BPS,
            }]
        return []

    # -- protocol -----------------------------------------------------------
    def on_batch(self, batch):
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            if sym in self.symbols:
                scale = int(self.symbols[sym]["price_scale"])
                self.history[sym].append(int(bar["c"]) / (10 ** scale))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.trades += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: {"qty": int(p["qty"]), "cost": int(p["cost_quote_units"])}
            for p in account.get("positions", [])
        }
        seq = int(batch["seq"])
        if seq < self.warmup:
            return []
        scored_seq = seq - self.warmup
        stops = self.stop_loss_orders()
        if stops:
            return stops[: self.max_orders]
        if scored_seq % REBALANCE_EVERY == 0:
            orders = self.orders_for_targets(self.target_weights())
            if orders:
                return orders
        return self.activity_floor_order(scored_seq)


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
