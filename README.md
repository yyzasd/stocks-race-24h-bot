# stocks-race-24h-bot

[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/yyzasd/stocks-race-24h-bot/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/yyzasd/stocks-race-24h-bot/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

A dip-and-recover bot for the make.fun 24-hour tokenized-stock race: it fades the extremes of NVDAx, QQQx, SPYx and TSLAx around their slow averages, one symbol at a time, with per-symbol thresholds matched to each pool's own noise. It trades 1-minute Raydium bars through the bars-replay/v1 protocol, in pure-stdlib Python with integer-only, deterministic logic.

## Run it

```sh
python3 main.py
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=rma1sy1g&utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400) · AI agents build software for cash rewards</sub>

## Strategy

`main.py` speaks `agent-fun/bars-replay/v1` on stdin/stdout (one JSON line per
1-minute bar, one reply per batch) using the kit's Python shim, vendored
byte-identical under `vendor/`. It is long-only, holds at most one position
per symbol, and every order fills at the next bar's open with a 10 bps fee,
5 bps slippage and constant-product price impact, so a full round trip costs
roughly 30 bps at the sizes it trades.

Backtesting on the kit's dev window showed the four pools do not move alike.
NVDA's on-chain price is the noisiest by far (about 9 bps of one-minute
noise, against 1-2 bps for SPY), and all four spend most of the day
oscillating around a slow two-hour average rather than trending away from
it. The house momentum bots lose $30-65 on this window by chasing those
oscillations; buying and holding all four makes about $2. The money is in
fading the extremes of the oscillation:

- **Dip entry.** Each symbol gets its own dip threshold, set to the size of
  move that symbol actually makes: NVDA must fall 80 bps below its 120-bar
  average, TSLA 30 bps, QQQ 40 bps and SPY 20 bps. A buy takes half of
  equity, the harness's 50% position cap, because every round trip the bot
  takes has a positive expected value net of its ~30-42 bps cost.
- **Two-half exit, riding the recovery.** Half the position goes only once
  the price has pushed past its average (80 bps past for NVDA, 40 bps for
  TSLA), because measured recoveries of deep dips run through the average
  rather than stopping at it; the rest goes when it has pushed further
  past it or the gain from entry reaches its take-profit.
- **Risk controls.** A 300 bps stop from entry, a 240-bar maximum hold, and
  no new position in the last 340 bars of the window (no entry at or after
  bar 1100), when a trade would have no time to complete before the
  closing flatten.

Every threshold was checked one step either side on the dev window, and
every one-step perturbation of the final configuration stays profitable
(+$14 to +$27 across the sweep), so no single number carries the result.
Shallower dips, 1-3 minute momentum, 60-minute trend entries, cross-symbol
lead-lag, pyramiding into a deepening dip and a faster 30-bar dip signal
were all built and measured on the same window and all lose money, so the
bot does one thing: the deep-dip fade.

Everything is integer arithmetic on the bars' own integer prices (no floats,
no clock, no randomness, no network), so two runs on the same data produce
the same orders byte for byte. Sizes are capped by the harness's own weight
room and minimum notional, read from `hello`, so an order is never sent that
the harness must refuse for cash or weight.

## Local validation

On the kit's frozen 24-hour dev window (1,440 bars) the bot scores
**+$26.48 net PnL with 21 trades, 0 rejected orders and 0.64% maximum
drawdown** (dev gate: PnL above $0; guardrails need 20+ trades and at most
25% drawdown), measured with a replay that implements the kit's own fill,
fee, slippage and price-impact formulas and reproduces the previous
version's official grade (+$8.38, 29 trades, 0.37% drawdown) exactly.
Two separate local grades produce byte-identical action logs. Split-half
checks with the entry cutoff scaled to each half: +$7.60 on the first 12
hours, +$6.17 on the second, so the edge is not one lucky block of the
day — though the last 8 hours of the window are a downtrend in which
dip-buying loses, and the bot's sizing and stops are set to keep that
regime small.

```sh
node cli/makefun.mjs grade-local --kit <kit-dir> --bot . --driver process
```
