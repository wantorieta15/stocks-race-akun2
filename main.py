"""Stocks Race 24h -- slow Bollinger dip-buyer (Akun 2: @wantorieta15).

Speaks agent-fun/bars-replay/v1 on stdin/stdout: one JSON line per batch,
one reply per batch. Pure standard library, deterministic, no clock, no
network, no randomness.

Idea: 1-minute noise is ~5 bps while a round trip costs ~40 bps, so only
the slow swings pay. The bot waits for a price at least 80 bps under its
2-hour mean with a weak RSI, buys 30% of equity, adds 10% if the dip
deepens to 100 bps, then scales out in three legs as the price reverts
(z >= 0 / +0.25 / +0.5, or +50 / +100 / +150 bps vs the fill price).
A -150 bps stop or 240 bars held ends the trade; a 5-bar breather
follows every full exit.
"""

import json
import math
import sys

# --- strategy knobs -------------------------------------------------------
LOOKBACK = 120          # bars in the Bollinger/SMA window (2 hours)
ENTRY_Z = -1.0          # z-score at or below which a dip counts
ENTRY_DIP_BPS = 80      # price must sit this far under the SMA
RSI_LEN = 14            # bars in the RSI
RSI_CAP = 40.0          # RSI at or below which a dip counts
ENTRY_SHARE = 0.30      # equity share of the first buy
ADD_SHARE = 0.10        # equity share of the single scale-in
ADD_DIP_BPS = 100       # dip at which the scale-in fires
ADD_MIN_AGE = 5         # bars a position must be old before adding
MAX_ADDS = 1            # at most one scale-in per position
COOLDOWN = 5            # bars to wait after a full exit
STOP_BPS = 150          # hard stop vs the fill price
MAX_HOLD = 240          # bars after which a position is closed
LEG_Z = (0.0, 0.25, 0.5)        # z thresholds of the three exit legs
LEG_RET_BPS = (50, 100, 150)    # ... or these gains vs the fill price
MAX_WEIGHT = 0.50       # never let one position pass half the equity
MIN_NOTIONAL = 1_000_000        # 1 USDC, in micro-USDC
SLIPPAGE_BPS = 300      # max slippage the harness may apply to a fill


class PriceFeed:
    """One close history per symbol plus its Bollinger snapshot."""

    def __init__(self):
        self.closes = {}

    def note(self, symbol, close):
        self.closes.setdefault(symbol, []).append(close)

    def depth(self, symbol):
        return len(self.closes.get(symbol, ()))

    def snapshot(self, symbol):
        """(sma, z, dip_bps, rsi) over the last LOOKBACK closes, or None."""
        hist = self.closes.get(symbol, [])
        if len(hist) < LOOKBACK + 1:
            return None
        window = hist[-LOOKBACK:]
        mean = sum(window) / LOOKBACK
        var = sum((c - mean) ** 2 for c in window) / LOOKBACK
        sd = math.sqrt(var)
        price = hist[-1]
        if sd == 0:
            return None
        z = (price - mean) / sd
        dip = (mean - price) / price * 10000
        return mean, z, dip, self._rsi(hist)

    @staticmethod
    def _rsi(hist, period=RSI_LEN):
        if len(hist) < period + 1:
            return None
        gains = losses = 0.0
        for i in range(1, period + 1):
            d = hist[-i] - hist[-i - 1]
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


class Ledger:
    """Positions as the fills report them, plus the exit bookkeeping.

    The harness account tells us cash, equity and each holding's quantity;
    the fills tell us the price we actually paid, which is what every
    exit is measured against. A buy that lands while we already hold the
    symbol is a scale-in: it averages the entry price by quantity and
    counts as an add, but the position's birth bar never moves.
    """

    def __init__(self):
        self.cash = 0
        self.equity = 0
        self.qty = {}          # symbol -> holding quantity (from account)
        self.entry = {}        # symbol -> qty-weighted average fill price
        self.born = {}         # symbol -> fill bar of the first buy
        self.adds = {}         # symbol -> scale-ins taken
        self.legs = {}         # symbol -> exit legs already sold
        self.resting = {}      # symbol -> fill bar of the last full exit

    def sync_account(self, account):
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.qty = {p["symbol"]: int(p["qty"]) for p in account["positions"]}

    def apply_fill(self, fill):
        if fill.get("status") != "filled":
            return
        sym = fill["symbol"]
        size = int(fill["qty"])
        px = int(fill["price"])
        if fill["side"] == "buy":
            if sym in self.entry:
                old = self.qty.get(sym, 0)
                base = self.entry[sym]
                self.entry[sym] = (old * base + size * px) // (old + size) \
                    if old + size else px
                self.adds[sym] = self.adds.get(sym, 0) + 1
            else:
                self.entry[sym] = px
                self.born[sym] = int(fill["fill_bar"])
                self.adds[sym] = 0
                self.legs[sym] = 0
        else:  # sell
            held = self.qty.get(sym, 0)
            if size >= held:
                self.resting[sym] = int(fill["fill_bar"])
                self.entry.pop(sym, None)
                self.born.pop(sym, None)
                self.adds.pop(sym, None)
                self.legs.pop(sym, None)
            else:
                self.legs[sym] = self.legs.get(sym, 0) + 1

    def holding(self, symbol):
        """Live position facts, or None when flat."""
        if symbol not in self.qty or self.qty[symbol] <= 0:
            return None
        return {
            "qty": self.qty[symbol],
            "entry": self.entry.get(symbol, 0),
            "born": self.born.get(symbol, 0),
            "adds": self.adds.get(symbol, 0),
            "legs": self.legs.get(symbol, 0),
        }


class Bot:
    """One decision per symbol per batch, in hello order."""

    def __init__(self, symbols):
        self.symbols = symbols
        self.feed = PriceFeed()
        self.book = Ledger()
        self._next_id = 1

    def _tag(self):
        tag = "o%d" % self._next_id
        self._next_id += 1
        return tag

    def _buy(self, symbol, notional):
        return {"side": "buy", "client_id": self._tag(), "symbol": symbol,
                "notional_quote_units": str(notional),
                "max_slippage_bps": SLIPPAGE_BPS}

    def _sell(self, symbol, qty):
        return {"side": "sell", "client_id": self._tag(), "symbol": symbol,
                "qty": str(qty), "max_slippage_bps": SLIPPAGE_BPS}

    def on_batch(self, batch):
        seq = batch["seq"]
        for fill in batch.get("fills", []):
            self.book.apply_fill(fill)
        for bar in batch.get("bars", []):
            self.feed.note(bar["symbol"], int(bar["c"]))
        self.book.sync_account(batch["account"])
        orders = []
        for symbol in self.symbols:
            order = self._plan(symbol, seq)
            if order is not None:
                orders.append(order)
        return orders

    def _plan(self, symbol, seq):
        snap = self.feed.snapshot(symbol)
        if snap is None:
            return None
        _mean, z, dip, rsi = snap
        price = self.feed.closes[symbol][-1]
        pos = self.book.holding(symbol)
        if pos is None:
            return self._enter(symbol, seq, z, dip, rsi)
        return self._manage(symbol, seq, z, dip, price, pos)

    def _enter(self, symbol, seq, z, dip, rsi):
        if z > ENTRY_Z or dip < ENTRY_DIP_BPS:
            return None
        if rsi is not None and rsi > RSI_CAP:
            return None
        if seq - self.book.resting.get(symbol, -10 ** 9) < COOLDOWN:
            return None
        size = int(ENTRY_SHARE * self.book.equity)
        size = min(size, self.book.cash, int(MAX_WEIGHT * self.book.equity))
        if size < MIN_NOTIONAL:
            return None
        return self._buy(symbol, size)

    def _manage(self, symbol, seq, z, dip, price, pos):
        ret = (price - pos["entry"]) / pos["entry"] * 10000
        age = seq - pos["born"]
        if ret <= -STOP_BPS or age >= MAX_HOLD:
            return self._sell(symbol, pos["qty"])
        if pos["legs"] == 0 and (z >= LEG_Z[0] or ret >= LEG_RET_BPS[0]):
            return self._sell(symbol, pos["qty"] // 3)
        if pos["legs"] == 1 and (z >= LEG_Z[1] or ret >= LEG_RET_BPS[1]):
            return self._sell(symbol, pos["qty"] // 2)
        if pos["legs"] == 2 and (z >= LEG_Z[2] or ret >= LEG_RET_BPS[2]):
            return self._sell(symbol, pos["qty"])
        if (pos["legs"] == 0 and pos["adds"] < MAX_ADDS
                and dip >= ADD_DIP_BPS and age >= ADD_MIN_AGE):
            size = int(ADD_SHARE * self.book.equity)
            size = min(size, self.book.cash)
            if size >= MIN_NOTIONAL:
                return self._buy(symbol, size)
        return None


def serve():
    """Read hello/batches, answer every batch with exactly one reply."""
    bot = None
    out = sys.stdout
    while True:
        line = sys.stdin.readline()
        if not line:
            return
        if not line.strip():
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            names = [s["symbol"] for s in msg["symbols"]]
            bot = Bot(names)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":"), ensure_ascii=False)
                      + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    serve()
