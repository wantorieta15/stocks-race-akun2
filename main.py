"""Mean-reversion bot for the Make Fun stocks race (agent-fun/bars-replay/v1).

Strategy (written from scratch for account 2, @wantorieta15):
  Slow Bollinger mean reversion on 1-minute closes of NVDAX / QQQX / SPYX / TSLAX.
  - Entry: price at least 80 bps below its 120-bar simple moving average, with
    Bollinger z-score <= -1.0 and RSI(14) <= 40. One position per symbol,
    sized at 30% of equity. A single scale-in adds 10% of equity if the dip
    deepens to 100 bps below the 120-bar SMA.
  - Exit in three legs as the price reverts: sell 1/3 at z >= 0 (or +50 bps),
    sell 1/2 of the rest at z >= +0.25 (or +100 bps), sell the rest at
    z >= +0.5 (or +150 bps). Hard stop at -150 bps vs average entry, or after
    240 bars held. 5-bar cooldown after a full exit.
  - Nothing is traded before 120 bars of history exist, during warm-up
    batches, or on the final batch's rejection window (the harness rejects
    those orders; they are simply never sent twice).
  - Fully deterministic: integer prices from the bars, float statistics over
    fixed windows, no clock, no randomness, no environment reads, no network.
    Standard library only.

Wire protocol (implemented here directly, no vendored shim):
  stdin: one JSON line per message (hello, batch..., done).
  stdout: exactly one {"type": "reply", "seq": N, "orders": [...]} per batch.
  Amounts are u64 decimal strings; prices are ints at price_scale 7,
  quantities ints at qty_scale 8, quote amounts ints at quote_scale 6
  (micro-USDC). A position's value in micro-USDC is qty * price // 10**9.
"""

import json
import math
import sys

PROTOCOL = "agent-fun/bars-replay/v1"

# --- Strategy parameters (tuned on the dev window's first 960 bars,
#     validated on the last 480 bars out of sample; see README) ---
BB_LEN = 120            # Bollinger / SMA window, in 1-minute bars
Z_ENTRY = -1.0          # enter when z-score <= this
MIN_DIP_BPS = 80        # ... and price is this far below the SMA (bps)
RSI_LEN = 14
RSI_MAX = 40            # ... and RSI(14) is at most this
SIZE_FRAC_BPS = 3000    # first buy: 30% of equity
ADD_DIP_BPS = 100       # scale in when the dip deepens to this (bps)
ADD_FRAC_BPS = 1000     # scale-in size: 10% of equity
MAX_ADDS = 1
Z_LEG1 = 0.0            # leg 1: sell 1/3 at z >= this, or +50 bps
RET_LEG1_BPS = 50
Z_LEG2 = 0.25           # leg 2: sell 1/2 of the rest at z >= this, or +100 bps
RET_LEG2_BPS = 100
Z_LEG3 = 0.5            # leg 3: sell the rest at z >= this, or +150 bps
RET_LEG3_BPS = 150
STOP_BPS = 150          # hard stop vs average entry (bps)
MAX_HOLD_BARS = 240     # hard exit after this many bars held
COOLDOWN_BARS = 5       # bars to wait after a full exit before re-entering
MAX_SLIPPAGE_BPS = 300  # max move from the latest close a fill may take
MIN_NOTIONAL = 1000000  # 1 USDC, in micro-USDC


def rsi(closes, period=RSI_LEN):
    """RSI over the last `period` moves; None when not enough history."""
    if len(closes) < period + 1:
        return None
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        d = closes[-i] - closes[-i - 1]
        if d > 0:
            gains += d
        else:
            losses -= d
    if losses == 0:
        return 100.0
    if gains == 0:
        return 0.0
    rs = (gains / period) / (losses / period)
    return 100.0 - 100.0 / (1.0 + rs)


def bollinger(closes, length=BB_LEN):
    """(sma, std, z) of the last close against the last `length` closes."""
    window = closes[-length:]
    n = len(window)
    sma = sum(window) / n
    var = sum((x - sma) ** 2 for x in window) / n
    sd = math.sqrt(var)
    if sd == 0:
        return sma, sd, 0.0
    return sma, sd, (closes[-1] - sma) / sd


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.closes = {s: [] for s in self.symbols}
        self.latest_close = {}
        self.positions = {}   # symbol -> {"qty": int, "cost": int}
        # Local per-position trade state, keyed by symbol. Created on a buy
        # fill, cleared when the account shows the position fully closed.
        self.state = {}       # symbol -> {"entry_price": int, "entry_bar": int,
        #                     "adds": int, "legs": int}
        self.last_exit_bar = {s: -10 ** 9 for s in self.symbols}
        self.seq = -1
        self.next_id = 1
        self.pending = {}     # client_id -> ("buy"|"add"|"sell", symbol)

    # -- account ---------------------------------------------------------
    def apply_account(self, account):
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {}
        for p in account["positions"]:
            self.positions[p["symbol"]] = {
                "qty": int(p["qty"]),
                "cost": int(p["cost_quote_units"]),
            }
        # Drop local state for symbols no longer held.
        for sym in list(self.state):
            if sym not in self.positions:
                del self.state[sym]

    def apply_fills(self, fills, seq):
        """Fold the previous batch's fills into local trade state."""
        for f in fills:
            if f.get("status") != "filled":
                self.pending.pop(f.get("client_id", ""), None)
                continue
            kind, sym = self.pending.pop(f.get("client_id", ""), (None, None))
            if kind is None or sym is None:
                continue
            price = int(f["price"])
            qty = int(f["qty"])
            if kind in ("buy", "add"):
                st = self.state.get(sym)
                if st is None:
                    self.state[sym] = {"entry_price": price, "entry_bar": int(f["fill_bar"]),
                                       "adds": 0, "legs": 0}
                else:
                    old_qty = self.positions.get(sym, {}).get("qty", 0)
                    # Quantity-weighted average entry price.
                    if old_qty > 0:
                        st["entry_price"] = (old_qty * st["entry_price"] + qty * price) // (old_qty + qty)
                    if kind == "add":
                        st["adds"] += 1
            elif kind == "sell":
                st = self.state.get(sym)
                if st is not None:
                    # self.positions still holds the previous batch's account
                    # here (apply_account runs after apply_fills), so the
                    # fill emptied the position iff it sold all of it.
                    old_qty = self.positions.get(sym, {}).get("qty", 0)
                    if qty >= old_qty:
                        self.last_exit_bar[sym] = seq
                        del self.state[sym]
                    else:
                        st["legs"] += 1

    # -- decisions -------------------------------------------------------
    def decide(self, seq):
        orders = []
        if self.warmup_bars and seq < self.warmup_bars:
            return orders
        for sym in self.symbols:
            closes = self.closes[sym]
            if len(closes) < BB_LEN:
                continue
            price = closes[-1]
            sma, _sd, z = bollinger(closes)
            dip_bps = (sma - price) * 10000.0 / price if price else 0.0
            held = self.positions.get(sym)
            if held is None:
                if seq - self.last_exit_bar[sym] < COOLDOWN_BARS:
                    continue
                r = rsi(closes)
                if z <= Z_ENTRY and dip_bps >= MIN_DIP_BPS and (r is None or r <= RSI_MAX):
                    size = SIZE_FRAC_BPS * self.equity // 10000
                    size = min(size, self.cash)
                    if size >= MIN_NOTIONAL:
                        orders.append(self._buy(sym, size, "buy"))
            else:
                st = self.state.get(sym)
                if st is None:
                    # Position exists but no fill was seen for it (should not
                    # happen); rebuild from the account's cost basis.
                    qty = held["qty"]
                    entry_price = held["cost"] * 10 ** 9 // qty if qty else price
                    st = {"entry_price": entry_price, "entry_bar": seq,
                          "adds": 0, "legs": 0}
                    self.state[sym] = st
                ret_bps = (price - st["entry_price"]) * 10000.0 / st["entry_price"]
                age = seq - st["entry_bar"]
                qty = held["qty"]
                if ret_bps <= -STOP_BPS or age >= MAX_HOLD_BARS:
                    orders.append(self._sell(sym, qty))
                elif st["legs"] == 0 and (z >= Z_LEG1 or ret_bps >= RET_LEG1_BPS):
                    orders.append(self._sell(sym, qty // 3))
                elif st["legs"] == 1 and (z >= Z_LEG2 or ret_bps >= RET_LEG2_BPS):
                    orders.append(self._sell(sym, qty // 2))
                elif st["legs"] >= 2 and (z >= Z_LEG3 or ret_bps >= RET_LEG3_BPS):
                    orders.append(self._sell(sym, qty))
                elif (st["legs"] == 0 and st["adds"] < MAX_ADDS
                        and dip_bps >= ADD_DIP_BPS and age >= 5):
                    size = ADD_FRAC_BPS * self.equity // 10000
                    size = min(size, self.cash)
                    if size >= MIN_NOTIONAL:
                        orders.append(self._buy(sym, size, "add"))
        return orders

    def _buy(self, sym, notional, kind):
        cid = "o%d" % self.next_id
        self.next_id += 1
        self.pending[cid] = (kind, sym)
        return {"side": "buy", "client_id": cid, "symbol": sym,
                "notional_quote_units": str(notional),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _sell(self, sym, qty):
        if qty <= 0:
            return None
        cid = "o%d" % self.next_id
        self.next_id += 1
        self.pending[cid] = ("sell", sym)
        return {"side": "sell", "client_id": cid, "symbol": sym,
                "qty": str(qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}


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
            if msg.get("protocol") != PROTOCOL:
                raise SystemExit("unsupported protocol: %r" % (msg.get("protocol"),))
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            bot.seq = msg["seq"]
            for bar in msg["bars"]:
                sym = bar["symbol"]
                if sym in bot.closes:
                    bot.closes[sym].append(int(bar["c"]))
                    bot.latest_close[sym] = int(bar["c"])
            bot.apply_fills(msg.get("fills", []), msg["seq"])
            bot.apply_account(msg["account"])
            orders = [o for o in bot.decide(msg["seq"]) if o is not None]
            reply = json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                               separators=(",", ":"), ensure_ascii=False)
            if len(reply.encode("utf-8")) > 65536:
                raise SystemExit("reply over 64 KiB")
            out.write(reply + "\n")
            out.flush()
        elif kind == "done":
            if bot is not None:
                bot.apply_account(msg["account"])
            return 0
        else:
            raise SystemExit("unknown message type: %r" % (kind,))
    raise SystemExit("input ended before done")


if __name__ == "__main__":
    sys.exit(main())
