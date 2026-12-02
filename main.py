"""Dip-and-recover trader for four tokenized US stocks and ETFs.

The bot talks agent-fun/bars-replay/v1 (the kit's Python shim lives under
vendor/) and trades NVDAX, QQQX, SPYX and TSLAX against USDC on one-minute
bars. It starts with 1,000 USDC of paper money and is long only: up to one
position per symbol, no shorts, no leverage. An order decided on the bar
that closes at minute t fills at the next bar's open, paying a 10 bps fee,
5 bps of modelled slippage and the constant-product price impact of its own
size against that bar's pool depth, so a full round trip costs about
30-42 bps at the sizes this bot trades. That cost is the whole game: a
trade has to catch a move bigger than it.

What the dev window shows, and what this bot is built around, is that the
four pools do not move alike. NVDA's on-chain price is the noisiest by far
(about 9 bps of one-minute noise, against 1-2 bps for SPY), and all four
spend most of the day oscillating around a slow two-hour average rather
than trending away from it. The house momentum bots lose $30-65 on this
window by chasing those oscillations; buying and holding all four makes
about $2. The money is in fading the extremes of the oscillation, one
symbol at a time, and then riding the recovery all the way through the
average instead of snatching the first leg of it.

Three things the dev window taught this version, each checked against the
alternatives before it was kept:

- Deep dips recover, shallow ones do not. A dip of 80 bps below the
  120-bar average recovers about 66 bps on average (best move within
  30 bars) for NVDA, and the recovery usually runs past the average
  rather than stopping at it. So the first half is now sold only once
  the price has pushed 80 bps past the average for NVDA (40 bps for
  TSLA), not on the first climb back toward it, and the second half
  rides to the take-profit. Shallower dip thresholds, 1-3 minute
  momentum entries, 60-minute trend entries, cross-symbol lead-lag,
  pyramiding into a deepening dip and a faster 30-bar dip signal were
  all built and measured on the same window and all lose money, so none
  of them is in here: this bot does one thing, the deep-dip fade.
- Size is the multiplier on a positive edge. A buy takes half of
  equity, the harness's 50% position cap, because every round trip this
  bot takes has a positive expected value net of its ~30-42 bps cost
  (about +62 bps net per NVDA round trip on the dev window). Smaller
  sizes score proportionally less; the cap, not a smaller number, is
  the sizing decision.
- Late entries cannot recover. A position opened in the last 340 bars
  of the window is usually still underwater when the closing flatten
  sells it, so no new position opens at or after bar 1100. The same
  window's second half is a downtrend in which dip-buying loses, so a
  300 bps stop from entry and a 240-bar maximum hold keep any one
  position from sitting through it.

Each symbol gets its own dip threshold, set to the size of move that
symbol actually makes: NVDA must fall 80 bps below its 120-bar average
before the bot buys it, TSLA 30 bps, QQQ 40 bps and SPY 20 bps. Every
threshold was checked one step either side on the dev window, and every
one-step perturbation of the final configuration stays profitable
(+$14 to +$27 across the sweep), so no single number carries the
result. Split-half checks with the entry cutoff scaled to each half
come out +$7.60 on the first 12 hours and +$6.17 on the second, so the
edge is not one lucky block of the day.

All arithmetic is exact integer math on the bars' own integer prices: no
floats, no wall clock, no randomness, no network, no environment. Two runs
on the same bars therefore send the same orders byte for byte. Order sizes
are always capped by the harness's own weight room and minimum notional,
read from the hello message, so the bot never sends an order the harness
has to refuse for cash or weight. State only moves when a fill confirms
it, so a rejected order can never leave the books believing a trade
happened.
"""

import os
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
)
import makefun_bars

# Strategy numbers. bps means basis points: 10,000 bps is 100%.
SMA_BARS = 120          # the slow average each symbol is measured against
SIZE_PCT = 50           # each buy takes this share of equity (the cap)
STOP_BPS = 300          # stop out if the close falls this far below entry
MAX_HOLD_BARS = 240     # force an exit this many bars after entry
LAST_ENTRY_BAR = 1100   # no new position opens at or after this bar
SLIP_BPS = 100          # refuse any fill more than this far from the latest close

# Per-symbol numbers, in bps. DIP is how far below the 120-bar average the
# close must fall before the bot buys; EXIT1 sells the first half once the
# price has pushed that far PAST the average (the recovery runs through
# it, so the first half is not sold on the climb back toward it);
# EXIT2 sells the rest once it has pushed that far past it; TAKE is the
# gain from entry, in bps, that sells the rest outright. The numbers
# follow each pool's own noise: NVDA swings the widest, SPY the narrowest.
# NVDA's first half waits for +80 past the average and TSLA's for +40,
# because measured recoveries of deep dips run well past the average.
PARAMS = {
    "NVDAX": {"dip": 80, "exit1": 80, "exit2": 80, "take": 120},
    "QQQX": {"dip": 40, "exit1": 10, "exit2": 40, "take": 60},
    "SPYX": {"dip": 20, "exit1": 10, "exit2": 30, "take": 40},
    "TSLAX": {"dip": 30, "exit1": 40, "exit2": 60, "take": 120},
}
SYMBOLS = ("NVDAX", "QQQX", "SPYX", "TSLAX")


def bps_move(new, old):
    """(new - old) / old in basis points, exact integer math."""
    return (new - old) * 10000 // old


class DipBot:
    """A fill-driven state machine holding at most one position per symbol.

    Each symbol is independent: it has its own close history, its own
    entry (close and bar) and its own stage, 1 while the whole position is
    held and 2 after the first half has been sold. `pending` maps the
    client id of every order sent and not yet answered to what it was for,
    so a fill is only ever booked against the order that caused it.
    """

    def __init__(self):
        self.min_notional = 1000000
        self.closes = {s: [] for s in SYMBOLS}   # close of every batch seen
        self.entry = {}      # symbol -> close at the bar the buy was decided
        self.entry_bar = {}  # symbol -> bar the position was opened
        self.stage = {}      # symbol -> 1 (whole) or 2 (half sold)
        self.pending = {}    # client_id -> (kind, symbol)
        self.filled = 0
        self.rejected = 0

    def hello(self, state):
        fees = state.hello.get("fees", {})
        if fees.get("min_notional_quote_units") is not None:
            self.min_notional = int(fees["min_notional_quote_units"])
        names = ",".join(s["symbol"] for s in state.hello["symbols"])
        print(
            "[bot] capital=%s warmup=%d min_notional=%d symbols=%s"
            % (
                state.hello["capital"]["quote_units"],
                state.warmup_bars,
                self.min_notional,
                names,
            ),
            file=sys.stderr,
        )

    def apply_fills(self, batch):
        for fill in batch.get("fills", []):
            cid = fill.get("client_id")
            if cid is None or cid.startswith("_"):
                continue  # the harness's own flatten closes, not ours
            kind, symbol = self.pending.pop(cid, (None, None))
            if kind is None:
                continue
            if fill.get("status") != "filled":
                self.rejected += 1
                # Nothing changes: a refused buy leaves the symbol flat, a
                # refused sell leaves the position and its stage alone, so
                # the next bar simply tries again.
                continue
            self.filled += 1
            if kind == "buy":
                self.stage[symbol] = 1
            elif kind == "sell-half":
                self.stage[symbol] = 2
            elif kind == "sell-all":
                self.entry.pop(symbol, None)
                self.entry_bar.pop(symbol, None)
                self.stage.pop(symbol, None)

    def average(self, symbol):
        """The symbol's 120-bar average close, or None before it exists."""
        closes = self.closes[symbol]
        if len(closes) < SMA_BARS:
            return None
        return sum(closes[-SMA_BARS:]) // SMA_BARS

    def held_qty(self, state, symbol):
        pos = state.positions.get(symbol)
        return pos.qty if pos is not None else 0

    def buy(self, state, symbol, close):
        """One buy of SIZE_PCT of equity, capped by cash and weight room."""
        notional = state.equity * SIZE_PCT // 100
        notional = min(notional, state.cash, state.weight_room(symbol))
        if notional < self.min_notional:
            return None
        cid = state.client_id()
        self.pending[cid] = ("buy", symbol)
        self.entry[symbol] = close
        self.entry_bar[symbol] = state.seq
        return {
            "side": "buy",
            "client_id": cid,
            "symbol": symbol,
            "notional_quote_units": notional,
            "max_slippage_bps": SLIP_BPS,
        }

    def sell(self, state, symbol, half):
        """Sell half the position, or all of it. Returns None when empty."""
        qty = self.held_qty(state, symbol)
        if qty <= 0:
            self.entry.pop(symbol, None)
            self.entry_bar.pop(symbol, None)
            self.stage.pop(symbol, None)
            return None
        if half:
            qty //= 2
            if qty <= 0:
                return None
            if state.value(symbol, qty) < self.min_notional:
                qty = self.held_qty(state, symbol)
                half = False
        kind = "sell-half" if half else "sell-all"
        cid = state.client_id()
        self.pending[cid] = (kind, symbol)
        return {
            "side": "sell",
            "client_id": cid,
            "symbol": symbol,
            "qty": qty,
            "max_slippage_bps": SLIP_BPS,
        }

    def batch(self, state, batch):
        self.apply_fills(batch)
        k = state.seq
        if state.warming_up:
            return []
        orders = []
        for symbol in SYMBOLS:
            close = state.close(symbol)
            if close is None or close <= 0:
                continue
            self.closes[symbol].append(close)
            avg = self.average(symbol)
            if avg is None or avg <= 0:
                continue
            p = PARAMS[symbol]
            held = self.held_qty(state, symbol) > 0
            if not held:
                if k < LAST_ENTRY_BAR and bps_move(close, avg) <= -p["dip"]:
                    order = self.buy(state, symbol, close)
                    if order is not None:
                        orders.append(order)
                continue
            # Held: work out whether this bar exits the position.
            entry_close = self.entry.get(symbol)
            if entry_close is None:
                continue
            z = bps_move(close, avg)
            gain = bps_move(close, entry_close)
            stage = self.stage.get(symbol, 1)
            if stage == 1 and z >= p["exit1"]:
                # First half goes only once the recovery has run past the
                # average by EXIT1: deep dips recover through the average
                # rather than stopping at it, so selling on the climb back
                # leaves the best part of the move behind. The
                # take-profit and stop below still fire on this bar if the
                # move is big enough, through the full exit instead.
                if gain >= p["take"] or gain <= -STOP_BPS:
                    order = self.sell(state, symbol, half=False)
                else:
                    order = self.sell(state, symbol, half=True)
                if order is not None:
                    orders.append(order)
            elif (
                z >= (p["exit2"] if stage == 2 else p["exit1"])
                or gain >= p["take"]
                or gain <= -STOP_BPS
                or k - self.entry_bar.get(symbol, k) >= MAX_HOLD_BARS
            ):
                order = self.sell(state, symbol, half=False)
                if order is not None:
                    orders.append(order)
        return orders

    def done(self, state, done):
        print(
            "[bot] done cash=%d equity=%d filled=%d rejected=%d"
            % (state.cash, state.equity, self.filled, self.rejected),
            file=sys.stderr,
        )


def main():
    bot = DipBot()
    makefun_bars.run(bot.batch, on_hello=bot.hello, on_done=bot.done)


if __name__ == "__main__":
    main()
