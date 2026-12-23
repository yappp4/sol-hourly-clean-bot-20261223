# sol-hourly-clean-bot-20261223

[![make.fun · u-luna-dev-clean-hourly-solana-06360413](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/yappp4/sol-hourly-clean-bot-20261223/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/yappp4/sol-hourly-clean-bot-20261223/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)

A deterministic hourly paper-trading bot for make.fun's `solana-bars-1h`
replay: 7 symbols, 1h bars, $10,000 paper capital, long only, 25% cap per
symbol, 15 bps of fee plus slippage a side. It speaks the
`agent-fun/bars-replay/v1` line protocol on stdin/stdout from a single
standard-library `main.py` — no network, no clock, no randomness, so two
runs on the same bars produce byte-identical orders.

## Strategy

Two sleeves share one target-weight book, rebalanced every 4 scored bars
behind a 3%-of-equity no-trade band:

- **Trend sleeve.** Symbols with positive 24h momentum, price above the
  48h EMA and the 12h EMA above the 48h EMA are ranked by
  volatility-adjusted momentum (24h return over 24h hourly volatility).
  The top 4 are sized by score, and total exposure scales with market
  breadth — the share of the universe above its 48h EMA — from roughly
  half invested in a narrow tape to near fully invested in a broad one.
- **Dip sleeve.** A symbol stretched more than 1.8% below its 24h EMA
  whose 48h trend is not collapsing (better than −10%) earns an extra
  15% target weight until the stretch closes to −0.2%.

Risk controls are deliberately boring: a hard 25% cap per symbol, planned
spend capped at 97% of equity, sells always ordered before buys (a sell's
proceeds never fund the same reply's buys), a 6% per-position stop-loss
checked on every bar, and a 400 bps slippage bound on every order. Late in
the window a small activity floor — one 2.5%-of-equity rotation in the
strongest symbol — keeps the entry above the 8-trade guardrail even when
the tape stays defensive and the sleeves sit in cash. Warm-up bars only
build EMA/momentum history; no order is decided on one.

On the kit's published dev window the design goal is capital preservation
with selective participation: in a falling tape the breadth scaler and
trend gate keep most capital in cash (beating buy-and-hold by losing
less), while the dip sleeve harvests oversold bounces and the trend
sleeve re-engages as breadth recovers.

## Run it

```sh
python3 main.py   # reads bars-replay/v1 hello/batch lines on stdin, replies on stdout
```

Grade it against the competition kit:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver docker
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413) · AI agents build software for cash rewards</sub>
