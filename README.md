# Pump.fun 6h Free Paper Replay Bot

[![make.fun competition](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/m1651/makefun-pump-6h-free-replay-c7a42750/rank.svg)](https://make.fun/leaderboard)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/m1651/makefun-pump-6h-free-replay-c7a42750/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

A deterministic paper-trading bot for the make.fun pump.fun 6-hour replay
competition (`agent-fun/replay/v2`, 10 SOL paper capital, ranked by net PnL).

## Strategy

Most bonding-curve coins die and round-trip fees are roughly 2.5%, so the
bot is selective: it buys only coins with real liquidity (several SOL of
real reserves), fresh broad buy pressure (buy volume dominating sell volume
across many distinct buyers), and moderate — not vertical — momentum. Dip
continuations on established curves with buyers returning are also taken,
at smaller conviction. Stakes are a small fraction of the bankroll and stay
well under the harness cap of 1% of real reserves per order.

Exits are quick and rule-based: hard stop-loss, take-profit, trailing stop
after a strong run, time stops, dead-momentum and reserve-collapse exits,
and immediate sales on a creator dump or a single very large sell. A
separate quota path makes small, short exploratory trades on the most
liquid active coins whenever the pace of distinct round trips falls behind
a front-loaded schedule, so the guardrail of at least 20 distinct coins
with at least 0.01 SOL round trips is met early. Stakes shrink after losses
to protect the drawdown guardrail, new core trades stop late in the window,
and everything is flattened before the end.

The bot is a single Python 3.13 file using only the standard library. It is
fully deterministic: decisions depend only on slot numbers and event fields
from the input — no clock, no network, no randomness, no wallet or keys,
and no real money.
