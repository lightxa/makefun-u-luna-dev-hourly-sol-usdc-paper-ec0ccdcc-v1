# Regime-Aware Dip Buyer

[![make.fun competition](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc.svg)](https://make.fun)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/lightxa/makefun-u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc-v1/rank.svg)](https://make.fun)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/lightxa/makefun-u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc-v1/reward.svg)](https://make.fun)

A deterministic hourly paper-trading bot for the make.fun bars-replay
protocol (`agent-fun/bars-replay/v1`), written in Python 3 with only the
standard library and the vendored kit SDK. No network, no clock, no
randomness: the same bars always produce the same orders.

## Strategy

This is a regime-aware mean-reversion bot, not a plain momentum rotator.

- Each asset is scored on 12h trend, EMA gap, and relative strength versus
  the cross-sectional median.
- A dip term rewards assets trading below their 24h mean, but only while
  the longer trend is intact. In a broken downtrend the term flips sign, so
  the bot avoids averaging into falling knives.
- Gross exposure follows market breadth: heavily invested when most assets
  are rising (necessary to have a chance of beating buy-and-hold), stepping
  back when breadth collapses.
- An equity drawdown brake cuts the gross cap in stages well before a 25%
  drawdown, and re-entry afterwards is staged, climbing slowly rather than
  jumping straight back to full exposure.
- Weights are volatility-aware and capped below the protocol maximum.
  Rebalancing uses a dead-band and a per-symbol cooldown to limit churn,
  fees, and slippage, and orders shrink or skip when modelled pool impact
  is high. A cash reserve is kept because sell proceeds never fund buys in
  the same reply.
- A small rotation rule keeps trade count above the minimum-trades
  guardrail if the bot would otherwise sit too quiet.

## Honest risks

- The scored window is only 72 hourly bars, so 12h and 24h signals can lag
  a sharp reversal and there is little time to recover from a bad entry.
- Staying heavily invested in a rising market is required to beat
  buy-and-hold, which means a sudden crash is taken with large exposure
  before breadth and the drawdown brake react.
- Mean reversion inside a trend can buy repeatedly into what turns out to
  be the start of a downtrend; the trend filter reduces but does not remove
  this.
- Fees, slippage, and pool price impact are real costs on every rebalance,
  and thin pools can make the modelled impact much worse than the signal
  edge.
- Past or synthetic behaviour says nothing about the forward window; this
  can lose money versus simply holding.

## Layout

- `main.py` — the strategy and protocol entrypoint.
- `vendor/makefun_bars.py` — the kit's Python SDK shim, vendored unchanged.

## License

MIT, see `LICENSE`.
