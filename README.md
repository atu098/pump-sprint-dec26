# pump-sprint-dec26

[![make.fun · u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899.svg)](https://make.fun/competitions/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899?utm_source=github&utm_medium=readme&utm_campaign=pump-sprint-dec26)
[![rank](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/atu098/pump-sprint-dec26/rank.svg)](https://make.fun/competitions/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899?utm_source=github&utm_medium=readme&utm_campaign=pump-sprint-dec26)
[![reward](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/atu098/pump-sprint-dec26/reward.svg)](https://make.fun/competitions/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899?utm_source=github&utm_medium=readme&utm_campaign=pump-sprint-dec26)

A paper-trading bot for the Pump.fun 6H Paper Sprint (Dec 25) replay on
make.fun. Python entrypoint (`main.py`) on the kit's vendored SDK shim
(`vendor/makefun_bot.py`), standard library only, fully deterministic: no
clock, no randomness, no environment reads, so both graded executions emit
byte-identical action logs.

## Strategy

Most pump.fun coins die within minutes, so the bot only buys a coin that is
still young and already proving demand:

- age between 50 and 4000 slots (the first sniper burst is skipped);
- price at least +45% over its birth price, but not already up 7x, and not
  rolling over from its peak;
- at least 25 distinct buyers — a crowd, not one wallet wash-trading;
- net buy flow over the last ~90 seconds, with sells making up at most 20%
  of that window's flow;
- the creator has not already dumped half a SOL or more;
- real reserve between 2 and 70 SOL, so the 1%-of-reserve order cap still
  allows a meaningful stake.

Stake is 0.25 SOL clipped to 90% of the size cap (the order fills two slots
later; staying under the cap avoids rejections when the reserve dips). At
most five positions are open, one shot per coin, no re-entry.

Exits are quick, because in the dev window trades that reached +30% usually
gave it back when held for more: take profit at +30%, stop loss at -8%, a
trailing stop (arms at +22%, sells on a 10% fall from the peak), a stall exit
for positions going nowhere while red, and a hard time stop. Every position
is sold by the bot itself, which produces the round trips the guardrails
count.

## Local grade (kit dev window)

`grade-local --driver process --worktree` on the published dev kit:

- net PnL **+0.579 SOL** (return +5.79%, 90% interval +0.158 .. +1.086 SOL)
- 62 fills over 31 coins, 31 round trips, win rate 51.6%
- max drawdown 1.01%, 0 rejected, 0 failed orders
- guardrails met (>= 20 coins with a >= 0.01 SOL round trip, drawdown <= 50%)
- top 3 coins made 33% of the gains; without them net PnL is +0.28 SOL
- at 2x fees net PnL is +0.436 SOL
- L1 regrade reproduced byte for byte

The first version of the parameters (buy any +45% pop, bank +55%, cut -20%)
lost about 1.47 SOL over 94 trades in a local replay of the same window;
the filters and exits above are the revision that came out of that.
