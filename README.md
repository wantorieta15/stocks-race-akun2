[![make.fun](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/c/stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/wantorieta15/stocks-race-akun2/rank.svg)](https://make.fun/c/stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/wantorieta15/stocks-race-akun2/reward.svg)](https://make.fun/c/stocks-race-24h-20261202-0400)

# Stocks Race 24h — Mean-Reversion Bot (Akun 2: @wantorieta15)

A tokenized-stock trading bot for the Make Fun competition
[Race a tokenized stock trading bot live for 24 hours](https://make.fun/c/stocks-race-24h-20261202-0400).
It trades NVDAX, QQQX, SPYX and TSLAX on 1-minute on-chain bars with $1,000
of paper money, speaking `agent-fun/bars-replay/v1` on stdin/stdout.
Pure Python 3 standard library, no network, no wall clock, no randomness —
fully deterministic (two runs produce byte-identical action logs).

## Strategy: slow Bollinger mean reversion

Buy the dip, sell the reversion — the opposite of a momentum bot:

- **Entry:** price at least **80 bps below its 120-bar SMA**, Bollinger
  z-score ≤ −1.0, and RSI(14) ≤ 40. One position per symbol, **30% of
  equity**. A single **scale-in** adds 10% of equity if the dip deepens to
  100 bps below the SMA.
- **Exit in three legs** as the price reverts to its mean: sell 1/3 at
  z ≥ 0 (or +50 bps vs entry), 1/2 of the rest at z ≥ +0.25 (or +100 bps),
  the rest at z ≥ +0.5 (or +150 bps). Hard stop at −150 bps vs average
  entry, or after 240 bars held. 5-bar cooldown after a full exit.
- **Why slow:** 1-minute noise is ~5 bps while a full round trip costs
  ~35–42 bps in fees, slippage and impact, so fast mean reversion loses
  money after costs. The 120-bar (2-hour) window trades the multi-hour
  swings (NVDA moved +2.6% then −1.4%/−1.5% inside the dev window) where
  the reversion is big enough to pay for itself.
- **Why three legs:** a single slow setup is rare (~7 round trips a day),
  and the race guardrail needs ≥ 20 trades. Scaling out turns each round
  trip into up to 3 sells plus a scale-in buy, without chasing worse
  entries.

## Backtest (local harness replay of the published dev window, exact fill model)

| Window | Net PnL | Trades | Max DD | Win rate (sells) |
|---|---|---|---|---|
| Full dev (0–1440) | **+$5.32** | 28 | 0.62% | 95% (18/19) |
| W1 (0–480) | +$0.38 | 4 | 0.13% | 100% (3/3) |
| W2 (480–960) | +$5.86 | 13 | 0.17% | 100% (9/9) |
| W3 out-of-sample (960–1440) | −$2.47 | 6 | 0.54% | 75% (3/4) |

Honest notes: the dev gate (PnL > $0 on the full dev window) passes, and
the guardrail (≥ 20 trades, DD ≤ 25%) is met on the dev window. All dev
PnL came from NVDAX — QQQX/SPYX/TSLAX never dipped 80 bps below their
2-hour mean in this window. The out-of-sample stretch (a downtrend day)
loses money: this bot buys dips, and dips keep dipping when the trend
turns down; the −150 bps stop caps the damage (max DD 0.54%).

## Run

```
python3 -P -s main.py   # speaks agent-fun/bars-replay/v1 on stdin/stdout
```

## Files

- `main.py` — the bot (entrypoint)
- `LICENSE` — MIT
- `.makefun/owner.json` — claim file for wallet `adbmHyC8x5ZRYrQFBSi9uuaXpFRVs4CQQBsoEY5zGzk`
