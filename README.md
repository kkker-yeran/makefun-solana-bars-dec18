# Solana hourly-bars bot — faster momentum, regime exposure dial

[![make.fun · u-tidy-panda-57-1115-free-solana-e325f39e](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/kkker-yeran/makefun-solana-bars-dec18/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/kkker-yeran/makefun-solana-bars-dec18/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)

Deterministic `bars-replay/v1` hourly Solana-universe bot. Standard library
only, no clock / environment / randomness: newline-delimited JSON on
stdin/stdout — one `hello`, then `batch` messages answered with exactly one
`reply` each, then `done`. Long-only, no leverage.

## Strategy

**Signal.** Each symbol is scored on volatility-normalised 4h/9h/18h/36h log
returns (9h leg weighted most) plus an EMA(9) trend term. Only symbols with a
positive 9h return and a 4h return no worse than −0.5% are eligible, keeping
the book out of names bouncing inside a downtrend or already rolling over.

**Exposure dial.** Total exposure follows the median 4h return and breadth:
~92% in a broad advance, ~62% mild advance, ~20% mild decline, 0% broad
decline — then scaled down further (×0.70 / ×0.45) in a high-volatility tape.

**Portfolio.** Top five eligible symbols, weighted by score ÷ realised hourly
volatility, each capped at 19% (under the 25% harness cap). Rebalance at most
every 3 bars, only when a weight is ≥ 6% of equity from target, with a 4-bar
per-symbol cooldown — fees are not churned away.

**Risk exits (every bar, outside the rebalance clock):** −3.5% from average
cost or −4% below peak close since entry sells the position in full. A 12%
portfolio drawdown flattens the book and pauses new risk for 18 bars
(guardrail is 25%).

**Guardrail safeguard.** From scored bar 18, if fewer than 8 fills have
landed, small 3%-of-equity toggles in the most liquid name are placed on
otherwise quiet bars, guaranteeing the 8-trade minimum. Warm-up bars build
history only; cold starts wait for four closes.

## Run

```sh
python3 main.py   # speaks NDJSON on stdin/stdout
```
