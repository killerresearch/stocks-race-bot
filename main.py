#!/usr/bin/env python3
"""Tokenized-stock dip-ladder bot for make.fun bars-replay/v1.

Trades NVDAx, QQQx, SPYx and TSLAx (xStocks on Solana, Raydium CLMM pools)
minute by minute. Protocol (agent-fun/bars-replay/v1): the harness writes
one JSON line per minute on stdin -- a "hello" first, then "batch"
messages, then "done" -- and this bot answers every batch with one "reply"
line carrying its orders. A "batch" carries one 1-minute bar per symbol
(o/h/l/c), the fills of the previous batch's orders (filled at this bar's
open), and the account. A "reply" carries buy orders (cash to spend, fee
included) and sell orders (asset units to sell). Long-only: the caps say
shorts=false, leverage=false.

Strategy: a dip ladder, because these thin on-chain stock pools swing
several percent intraday on a near-flat daily drift -- a trend follower
buys tops and sells bottoms here, while buying the dips and selling the
recoveries harvests the oscillation. Per symbol, the bot keeps a rolling
120-bar mean and standard deviation of closes and buys tranches as the
z-score falls (-1.0, -1.75, -2.5, 10% of equity each, at most 3 tranches),
then sells the whole position when the price recovers to the mean
(z >= +0.5), when the position is up 1.0%, or when it falls through a
crash brake (z <= -3.0 or a strong downtrend). Cash committed by earlier
orders in the same reply is tracked, so four symbols never overspend the
account. A drawdown halt blocks new entries. Deterministic: no clock, no
randomness, no network, no files. Standard library only.
"""
import json
import math
import sys

# --- tunables ---
MEAN_WIN = 120          # rolling mean/std window, bars
FAST_SPAN = 60          # fast EMA span, bars (trend guard)
SLOW_SPAN = 240         # slow EMA span, bars (trend guard)
BEAR_GAP = -0.005       # strong-downtrend gap (share) that blocks/exits
ADD_Z = (-1.0, -1.75, -2.5)   # z-score levels for ladder tranches
ADD_SIZE = 0.12         # share of equity per tranche
MAX_ADDS = 3            # tranches per position
ADD_COOLDOWN = 10       # bars between ladder adds
TP = 0.015              # take profit on the whole position, share of cost
EXIT_Z = 0.5            # sell when the price recovers to this z-score
BRAKE_Z = -3.0          # crash brake: sell when the z-score falls this far
MAX_HOLD = 300          # time exit, bars
DD_HALT = 0.12          # stop new entries if equity drawdown exceeds this
MAX_SLIP_BPS = 100      # max slippage tolerated per order


def ema_update(prev, price, span):
    alpha = 2.0 / (span + 1.0)
    if prev is None:
        return price
    return alpha * price + (1.0 - alpha) * prev


class SymbolState:
    def __init__(self):
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.hold_since = None
        self.last_add = -10 ** 9
        self.adds = 0

    def on_bar(self, close):
        self.closes.append(close)
        self.ema_fast = ema_update(self.ema_fast, close, FAST_SPAN)
        self.ema_slow = ema_update(self.ema_slow, close, SLOW_SPAN)

    def mean_std(self):
        n = min(len(self.closes), MEAN_WIN)
        if n < 30:
            return None, None
        w = self.closes[-n:]
        mean = sum(w) / n
        var = sum((x - mean) ** 2 for x in w) / n
        return mean, math.sqrt(var)

    def zscore(self):
        mean, std = self.mean_std()
        if mean is None or std is None or std <= 0:
            return None
        return (self.closes[-1] - mean) / std

    def bear(self):
        if self.ema_fast is None or self.ema_slow is None or self.ema_slow <= 0:
            return False
        return (self.ema_fast - self.ema_slow) / self.ema_slow <= BEAR_GAP


class Bot:
    def __init__(self):
        self.symbols = {}
        self.order = []
        self.quote_scale = 6
        self.start_cash = 0.0
        self.caps = {"max_open_positions": 4, "max_orders_per_bar": 4,
                     "max_weight_bps": 10000}
        self.fees = {"fee_bps": 0, "slippage_bps": 0,
                     "min_notional_quote_units": 0}
        self.warmup = 0
        self.state = {}
        self.peak_equity = 0.0
        self.seq = 0

    def on_hello(self, msg):
        self.order = [s["symbol"] for s in msg["symbols"]]
        for s in msg["symbols"]:
            self.symbols[s["symbol"]] = s
            self.state[s["symbol"]] = SymbolState()
        cap = msg["capital"]
        self.quote_scale = int(cap["quote_scale"])
        self.start_cash = int(cap["quote_units"]) / (10 ** self.quote_scale)
        self.peak_equity = self.start_cash
        self.caps = msg["caps"]
        self.fees = msg["fees"]
        self.warmup = int(msg.get("warmup_bars", 0) or 0)

    def price(self, symbol, raw):
        return int(raw) / (10 ** int(self.symbols[symbol]["price_scale"]))

    def qty_float(self, symbol, raw):
        return int(raw) / (10 ** int(self.symbols[symbol]["qty_scale"]))

    def _buy(self, orders, seq, sym, equity, cash_avail, size_frac):
        target = size_frac * equity
        target = min(target, cash_avail)
        # haircut: keep a dust margin below the account cash so an
        # integer-unit rounding edge never turns a buy into a rejected
        # order (the harness works in exact integer units)
        target *= 0.999
        min_not = int(self.fees.get("min_notional_quote_units", 0)) / (10 ** self.quote_scale)
        if target <= max(min_not, 0.0):
            return 0.0
        max_w = self.caps.get("max_weight_bps", 10000) / 10000.0 * equity
        target = min(target, max_w)
        if target <= max(min_not, 0.0):
            return 0.0
        if len(orders) >= int(self.caps.get("max_orders_per_bar", 4)):
            return 0.0
        orders.append({
            "side": "buy",
            "client_id": "o%d-%s-b%d" % (seq, sym, self.state[sym].adds),
            "symbol": sym,
            "notional_quote_units": str(int(target * (10 ** self.quote_scale))),
            "max_slippage_bps": MAX_SLIP_BPS,
        })
        return target

    def _sell(self, orders, seq, sym, pos):
        orders.append({
            "side": "sell",
            "client_id": "o%d-%s-x" % (seq, sym),
            "symbol": sym,
            "qty": pos["qty_raw"],
            "max_slippage_bps": MAX_SLIP_BPS,
        })

    def decide(self, batch):
        seq = int(batch["seq"])
        self.seq = seq
        orders = []
        account = batch.get("account") or {}
        cash = int(account.get("cash_quote_units", 0)) / (10 ** self.quote_scale)
        cash_avail = cash
        positions = {}
        for p in account.get("positions", []):
            positions[p["symbol"]] = {
                "qty": self.qty_float(p["symbol"], p["qty"]),
                "qty_raw": p["qty"],
                "cost": int(p["cost_quote_units"]) / (10 ** self.quote_scale),
            }
        equity = int(account.get("equity_quote_units", 0)) / (10 ** self.quote_scale)
        if equity <= 0:
            equity = cash
        if equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity > 0 else 0.0

        bars = {}
        for b in batch.get("bars", []):
            bars[b["symbol"]] = b
        for sym in self.order:
            if sym in bars:
                self.state[sym].on_bar(self.price(sym, bars[sym]["c"]))

        if seq < self.warmup:
            return orders
        if seq < MEAN_WIN:
            return orders

        for sym in self.order:
            if sym not in bars:
                continue
            st = self.state[sym]
            close = self.price(sym, bars[sym]["c"])
            pos = positions.get(sym)
            z = st.zscore()
            if z is None:
                continue
            if pos is not None and pos["qty"] > 0:
                # --- exits for the open ladder position ---
                cost = pos["cost"]
                value = pos["qty"] * close
                pnl = (value - cost) / cost if cost > 0 else 0.0
                held = seq - (st.hold_since if st.hold_since is not None else seq)
                if (z >= EXIT_Z or pnl >= TP or z <= BRAKE_Z
                        or held >= MAX_HOLD or st.bear()):
                    self._sell(orders, seq, sym, pos)
                    st.hold_since = None
                    st.adds = 0
                    continue
                # --- ladder adds at deeper z levels ---
                if (st.adds < MAX_ADDS and seq - st.last_add >= ADD_COOLDOWN
                        and z <= ADD_Z[st.adds]):
                    spent = self._buy(orders, seq, sym, equity, cash_avail, ADD_SIZE)
                    if spent > 0:
                        cash_avail -= spent
                        st.adds += 1
                        st.last_add = seq
                continue
            # --- fresh ladder entry ---
            if drawdown > DD_HALT:
                continue
            if st.bear():
                continue
            if z <= ADD_Z[0]:
                spent = self._buy(orders, seq, sym, equity, cash_avail, ADD_SIZE)
                if spent > 0:
                    cash_avail -= spent
                    st.hold_since = seq
                    st.adds = 1
                    st.last_add = seq
        return orders

    def run(self):
        inp = sys.stdin
        out = sys.stdout
        for line in inp:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            mtype = msg.get("type")
            if mtype == "hello":
                self.on_hello(msg)
            elif mtype == "batch":
                orders = self.decide(msg)
                out.write(json.dumps({"type": "reply", "seq": int(msg["seq"]),
                                      "orders": orders}) + "\n")
                out.flush()
            elif mtype == "done":
                break
        return 0


if __name__ == "__main__":
    sys.exit(Bot().run())
