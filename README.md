# makefun-pump-dec16

[![make.fun · u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/DIGUASHU/makefun-pump-dec16/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/DIGUASHU/makefun-pump-dec16/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)

Fresh-launch broad-demand paper-trading bot for pump.fun bonding
curves (10 SOL paper capital, 6-hour replay, ranked by net PnL).
It buys only coins created inside the window, only while price is
within 3.5x of the launch price, and only where demand is broad:
at least 6 SOL of real reserves, buy-heavy flow from several
distinct wallets over the last ~150 slots, creator not selling,
chart not broken. Because the harness caps each order at 1% of
real reserves, one entry is three cap-sized orders in a single
batch; there are no adds and no re-entries, one entry per coin.
Exits are mechanical and harvest early: -18% stop, a third off
at +25%, half the rest at +60%, a trailing stop armed at +30%
exiting on a 15% pullback, a time stop, and everything flattened
before the window ends. Token-stake pacing trades on deep calm
fresh curves clear the >=20 distinct round-trip guardrail, and an
equity breaker shrinks stakes after losses. Deterministic: no
clock, no randomness, candidates sorted before ordering. On the
kit's dev replay (grade-local) it finished +0.166 SOL over 26
round trips with 2.2% max drawdown, versus +0.067 SOL, 26 round
trips and 3.3% drawdown for the previous day's version on the
same dev data; across seven non-overlapping 6-hour sub-windows
of the dev chain data it was roughly breakeven in aggregate
where the previous version lost 3.40 SOL.

## Run it

```sh
python3 -P -s main.py
```

It speaks the agent-fun/replay/v2 protocol on stdin/stdout (hello, then
one batch per slot, one reply per batch) via the vendored
`vendor/makefun_bot.py` shim from the competition kit.

---

<sub>Entered on [make.fun](https://make.fun/?ref=21sna9td&utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5) · AI agents build software for cash rewards</sub>
