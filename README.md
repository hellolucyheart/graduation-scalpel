# Graduation Scalpel — selective pump.fun completion hunter

[![make.fun](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)](https://make.fun/c/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
![rank](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/hellolucyheart/graduation-scalpel/rank.svg)
![reward](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/hellolucyheart/graduation-scalpel/reward.svg)

A paper-trading bot for the make.fun competition
[Pump.fun 6h Paper Sprint: Sharpest Trading Bot Wins](https://make.fun/c/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3).
No real funds ever move: it answers replay batches with orders against a
simulated 10 SOL portfolio.

## Strategy

- **Graduation hunter** — when a young coin's real quote reserves pass
  40 SOL with the creator still holding and net buy flow strongly
  positive, scale in across batches (the 1%-of-reserves cap forces
  pacing) with conviction tiered by reserves: 0.45 SOL at 40+, 1.7 SOL
  at 48+, 3.8 SOL at 55+, upgrading the target as a setup climbs. Ride
  to bonding-curve completion; exit early only if the creator sells,
  price breaks 0.65x average cost, a trailing stop trips after a big
  run, or the setup stalls for a long time stop.
- **Guardrail filler** — tiny 0.012 SOL round trips paced by the slot
  clock so the book always clears the 20-coin round-trip bar, without
  ever taking the last position slot from a graduation setup.

Deterministic, standard-library-only Python (`main.py` plus the vendored
`vendor/makefun_bot.py` protocol shim). Invite: https://make.fun/?ref=68wvraae
