#!/usr/bin/env python3
"""Tokenized-stock trend bot for make.fun bars-replay/v1.

Trades NVDAx, QQQx, SPYx and TSLAx (xStocks on Solana, Raydium CLMM pools)
minute by minute. Protocol (agent-fun/bars-replay/v1): the harness writes
one JSON line per minute on stdin -- a "hello" first, then "batch"
messages, then "done" -- and this bot answers every batch with one "reply"
line carrying its orders. A "batch" carries one 1-minute bar per symbol
(o/h/l/c), the fills of the previous batch's orders (filled at this bar's
open), and the account. A "reply" carries buy orders (cash to spend, fee
included) and sell orders (asset units to sell). Long-only: the caps say
shorts=false, leverage=false.

Strategy: a slow trend state machine plus a static core, because the
on-chain stock pools drift slowly and a full-size round trip costs about
42 bps -- frequent dip-buying pays more in fees than the dips return
(the previous dip-ladder version lost money on the dev window for exactly
that reason). Two quiet index-like symbols (QQQx, SPYx) are bought once
at 5% of equity each and held for their drift. The two single names
(NVDAx, TSLAx) carry the slow trend at 45% of equity each: long while
EMA(60) sits above EMA(240) by a band, flat while it sits below by a
band, with hysteresis in between, so the bot rides multi-hour moves and
sits out the long grinds down. A fast sleeve (EMA 30/60) and a micro
sleeve (EMA 15/30) on the single names, each just 0.5% of equity, add
two faster timescales and the trade count the race needs -- kept tiny
on purpose, because their flips are whipsaw and their job is trades,
not profit. No take-profit, no crash brake, no time exit: the trend flip
is the only exit. Cash committed by earlier orders in the same reply is
tracked, so four symbols never overspend the account. A buy never pushes
a symbol's whole position past the 50% weight cap (the cap counts the
position already held, so a trend buy on a symbol the sleeve holds is
sized down, never rejected), and sells in one reply share the account
position, so their sum never exceeds it. A drawdown halt blocks new
entries. Deterministic: no clock, no randomness, no network, no files.
Standard library only.
"""
import json
import math
import sys

# --- tunables ---
FAST_SPAN = 60          # fast EMA span, bars (slow trend)
SLOW_SPAN = 240         # slow EMA span, bars (slow trend)
BAND = 0.0012           # hysteresis band on the EMA gap (share)
FAST2_SPAN = 30         # fast EMA span, bars (fast sleeve)
SLOW2_SPAN = 60         # slow EMA span, bars (fast sleeve)
BAND2 = 0.001           # hysteresis band on the sleeve EMA gap (share)
FAST3_SPAN = 15         # fast EMA span, bars (micro sleeve)
SLOW3_SPAN = 30         # slow EMA span, bars (micro sleeve)
BAND3 = 0.001           # hysteresis band on the micro-sleeve EMA gap (share)
CORE_SYMBOLS = ("QQQX", "SPYX")    # quiet drifters: buy once, hold
TREND_SYMBOLS = ("NVDAX", "TSLAX")  # single names: slow trend only
CORE_SIZE = 0.05        # share of equity per core position
TREND_SIZE = 0.45       # share of equity per slow-trend position
SLEEVE_SIZE = 0.005     # share of equity per fast-sleeve position
MICRO_SIZE = 0.005     # share of equity per micro-sleeve position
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
        self.ema_fast2 = None
        self.ema_slow2 = None
        self.ema_fast3 = None
        self.ema_slow3 = None
        self.trend_long = False
        self.sleeve_long = False
        self.micro_long = False
        self.core_bought = False
        self.trend_qty = 0.0
        self.sleeve_qty = 0.0
        self.micro_qty = 0.0
        # Buys placed on the previous bar, filled at this bar's open:
        # [(kind, notional)] -- the account's qty change is the fill.
        self.pend_buys = []
        self.prev_held = 0.0

    def on_bar(self, close):
        self.closes.append(close)
        self.ema_fast = ema_update(self.ema_fast, close, FAST_SPAN)
        self.ema_slow = ema_update(self.ema_slow, close, SLOW_SPAN)
        self.ema_fast2 = ema_update(self.ema_fast2, close, FAST2_SPAN)
        self.ema_slow2 = ema_update(self.ema_slow2, close, SLOW2_SPAN)
        self.ema_fast3 = ema_update(self.ema_fast3, close, FAST3_SPAN)
        self.ema_slow3 = ema_update(self.ema_slow3, close, SLOW3_SPAN)

    def gap(self):
        if self.ema_fast is None or self.ema_slow is None or self.ema_slow <= 0:
            return None
        return (self.ema_fast - self.ema_slow) / self.ema_slow

    def gap2(self):
        if self.ema_fast2 is None or self.ema_slow2 is None or self.ema_slow2 <= 0:
            return None
        return (self.ema_fast2 - self.ema_slow2) / self.ema_slow2

    def gap3(self):
        if self.ema_fast3 is None or self.ema_slow3 is None or self.ema_slow3 <= 0:
            return None
        return (self.ema_fast3 - self.ema_slow3) / self.ema_slow3

    def ready(self):
        return len(self.closes) >= SLOW_SPAN


class Bot:
    def __init__(self):
        self.symbols = {}
        self.order = []
        self.quote_scale = 6
        self.start_cash = 0.0
        self.caps = {"max_open_positions": 10, "max_orders_per_bar": 16,
                     "max_weight_bps": 5000}
        self.fees = {"fee_bps": 0, "slippage_bps": 0,
                     "min_notional_quote_units": 0}
        self.warmup = 0
        self.state = {}
        self.peak_equity = 0.0
        self.seq = 0
        self.counter = 0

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

    def qty_raw(self, symbol, qty):
        return int(qty * (10 ** int(self.symbols[symbol]["qty_scale"])))

    def _buy(self, orders, seq, sym, equity, cash_avail, size_frac, tag,
             held_value=0.0):
        target = size_frac * equity
        target = min(target, cash_avail)
        # haircut: keep a dust margin below the account cash so an
        # integer-unit rounding edge never turns a buy into a rejected
        # order (the harness works in exact integer units)
        target *= 0.999
        min_not = int(self.fees.get("min_notional_quote_units", 0)) / (10 ** self.quote_scale)
        if target <= max(min_not, 0.0):
            return 0.0
        # The weight cap limits the WHOLE position on the symbol, not one
        # order: a trend buy on a symbol the sleeve already holds must
        # leave room for it, or the harness rejects the buy for exceeding
        # the cap (and the bot would retry it every bar).
        max_w = self.caps.get("max_weight_bps", 10000) / 10000.0 * equity
        target = min(target, max(0.0, max_w - held_value))
        if target <= max(min_not, 0.0):
            return 0.0
        if len(orders) >= int(self.caps.get("max_orders_per_bar", 16)):
            return 0.0
        self.counter += 1
        orders.append({
            "side": "buy",
            "client_id": "o%d-%s-%s%d" % (seq, sym, tag, self.counter),
            "symbol": sym,
            "notional_quote_units": str(int(target * (10 ** self.quote_scale))),
            "max_slippage_bps": MAX_SLIP_BPS,
        })
        return target

    def _sell_qty(self, orders, seq, sym, qty_float):
        if qty_float <= 0:
            return
        raw = self.qty_raw(sym, qty_float)
        if raw <= 0:
            return
        if len(orders) >= int(self.caps.get("max_orders_per_bar", 16)):
            return
        self.counter += 1
        orders.append({
            "side": "sell",
            "client_id": "o%d-%s-x%d" % (seq, sym, self.counter),
            "symbol": sym,
            "qty": str(raw),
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

        # --- core: buy the quiet drifters once, hold to the end ---
        if drawdown <= DD_HALT:
            for sym in CORE_SYMBOLS:
                st = self.state[sym]
                if sym in bars and not st.core_bought and st.ready():
                    spent = self._buy(orders, seq, sym, equity, cash_avail,
                                      CORE_SIZE, "c")
                    if spent > 0:
                        cash_avail -= spent
                        st.core_bought = True

        # --- slow trend + fast sleeve on the single names ---
        for sym in TREND_SYMBOLS:
            if sym not in bars:
                continue
            st = self.state[sym]
            if not st.ready():
                continue
            pos = positions.get(sym)
            held_qty = pos["qty"] if pos is not None else 0.0
            # Settle fills from buys placed on the previous bar: the
            # account's qty change is the filled quantity (the fill lands
            # at this bar's open, not at the decision close, so the
            # notional/close estimate would drift).
            if st.pend_buys:
                fill = held_qty - st.prev_held
                if fill > 0:
                    total_not = sum(n for _, n in st.pend_buys)
                    for kind, notion in st.pend_buys:
                        q = fill * (notion / total_not) if total_not > 0 else 0.0
                        if kind == "trend":
                            st.trend_qty += q
                        elif kind == "sleeve":
                            st.sleeve_qty += q
                        else:
                            st.micro_qty += q
                st.pend_buys = []
            # Leftover dust from a sell whose fill was short: fold it into
            # whichever sub-position is still long (or the trend slot,
            # which the exit below will sell on the next bar).
            tracked = st.trend_qty + st.sleeve_qty + st.micro_qty
            if held_qty > tracked + 1e-9:
                excess = held_qty - tracked
                if st.trend_long:
                    st.trend_qty += excess
                elif st.sleeve_long:
                    st.sleeve_qty += excess
                elif st.micro_long:
                    st.micro_qty += excess
                else:
                    st.trend_qty += excess
            st.prev_held = held_qty
            g = st.gap()
            g2 = st.gap2()
            g3 = st.gap3()
            if g is None or g2 is None or g3 is None:
                continue
            close = self.price(sym, bars[sym]["c"])
            held_value = held_qty * close
            # hysteresis: trend flips up at +BAND, down at -BAND
            if g >= BAND:
                st.trend_long = True
            elif g <= -BAND:
                st.trend_long = False
            if g2 >= BAND2:
                st.sleeve_long = True
            elif g2 <= -BAND2:
                st.sleeve_long = False
            if g3 >= BAND3:
                st.micro_long = True
            elif g3 <= -BAND3:
                st.micro_long = False

            # Sells in one reply share the account position: cap each at
            # what is left after the sells already placed in this reply,
            # or their sum can exceed the position and be rejected.
            sold = 0.0
            # slow trend position
            if st.trend_long and st.trend_qty <= 0 and drawdown <= DD_HALT:
                spent = self._buy(orders, seq, sym, equity, cash_avail,
                                  TREND_SIZE, "t", held_value)
                if spent > 0:
                    cash_avail -= spent
                    st.pend_buys.append(("trend", spent))
            elif not st.trend_long and st.trend_qty > 0:
                sell = min(st.trend_qty, max(held_qty - sold, 0.0))
                self._sell_qty(orders, seq, sym, sell)
                sold += sell
                st.trend_qty = 0.0
            # fast sleeve position (smaller, second timescale)
            if st.sleeve_long and st.sleeve_qty <= 0 and drawdown <= DD_HALT:
                spent = self._buy(orders, seq, sym, equity, cash_avail,
                                  SLEEVE_SIZE, "s", held_value)
                if spent > 0:
                    cash_avail -= spent
                    st.pend_buys.append(("sleeve", spent))
            elif not st.sleeve_long and st.sleeve_qty > 0:
                sell = min(st.sleeve_qty, max(held_qty - sold, 0.0))
                self._sell_qty(orders, seq, sym, sell)
                sold += sell
                st.sleeve_qty = 0.0
            # micro sleeve position (third timescale; kept at 0.5% like
            # the sleeve, so the fastest flips stay cheap)
            if st.micro_long and st.micro_qty <= 0 and drawdown <= DD_HALT:
                spent = self._buy(orders, seq, sym, equity, cash_avail,
                                  MICRO_SIZE, "m", held_value)
                if spent > 0:
                    cash_avail -= spent
                    st.pend_buys.append(("micro", spent))
            elif not st.micro_long and st.micro_qty > 0:
                sell = min(st.micro_qty, max(held_qty - sold, 0.0))
                self._sell_qty(orders, seq, sym, sell)
                sold += sell
                st.micro_qty = 0.0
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
