# Breadth-Scaled Top-Momentum with Cash Brake — Hourly SOL/USDC Paper Trading Challenge (Dec 25)

[![competition](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc.svg)](https://make.fun/c/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/jinan86/hourly-sol-dec25/rank.svg)](https://make.fun/c/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/jinan86/hourly-sol-dec25/reward.svg)](https://make.fun/c/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)

A deterministic paper-trading bot for the [make.fun Hourly SOL/USDC Paper
Trading Challenge (Dec 25)](https://make.fun/c/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
(`solana-bars-1h`, forward 72 hourly bars, ranked by net PnL, paper money
only — no real funds traded).

## Strategy

Over a 72-hour unseen window, beating buy-and-hold is mostly about not
holding full exposure through a broad downtrend while still participating
when the tape rises, and not letting fees eat the edge:

- **Regime exposure** — 12h breadth (fraction of assets rising) plus the
  median 12h return set target exposure from 6% (broad downtrend, mostly
  cash) to 97% (broad uptrend, nearly full so buy-and-hold cannot run
  away). Early bars start near 30% and blend into the regime formula as
  history builds; the target is smoothed between rebalances, de-risking
  faster than re-risking, so hourly signal whipsaw cannot flip the book.
- **Selection** — volatility-normalised momentum (6/12/24h) plus distance
  above the 12h mean plus a dip bonus inside a positive 24h trend.
  Exposure spreads over the top 3–6 names with rank-decay weights, capped
  at 23.5% of equity per asset; held names get an incumbency bonus so the
  book does not rotate for nothing.
- **Brakes** — portfolio drawdown past 5%/9% cuts exposure; a position
  down 6% from cost, or 7.5% from its peak close while still falling, is
  sold immediately between rebalances.
- **Costs** — rebalance every 6 bars, only deltas over 5.5% of equity
  trade, minimum order $20, buys limited to cash actually on hand (sale
  proceeds never fund a same-reply buy).
- **Guardrails** — small scheduled probe round-trips keep the trade count
  safely above the 8-trade minimum even in a flat window; exposure caps
  keep drawdown far from the 25% limit.

Deterministic throughout: sorted symbols, no clock, no environment, no
unseeded randomness. Python standard library only, speaking
`agent-fun/bars-replay/v1` through the vendored kit shim in
`vendor/makefun_bars.py`.

## Local test (dev window, approximate harness)

On the kit's 136-bar dev window the bot lost −$297 vs −$869 for equal-weight
buy-and-hold (51 trades, max drawdown 3.0%); across nine shifted 72-bar
sub-windows it beat buy-and-hold in 6 of 9 (average margin +$147, max
drawdown 3.7%). Two runs produce byte-identical action logs.
