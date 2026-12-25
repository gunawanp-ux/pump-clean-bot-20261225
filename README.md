# Clean Pump Bot — Survival First

[![make.fun](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)

![rank](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/gunawanp-ux/pump-clean-bot-20261225/rank.svg)
![reward](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/gunawanp-ux/pump-clean-bot-20261225/reward.svg)

Deterministic paper-trading bot for the make.fun `pumpfun-replay/v2`
harness (6-hour Pump.fun bonding-curve replay, 10 SOL paper capital).
No real funds, no network, no randomness.

## Strategy

A conservative counterpart to momentum chasing: only buy coins that
have already proven themselves, in small size, and bank profits early.

Entry requires all of:

- 6–60 SOL of real reserve (liquid, not near graduation),
- at least 20 trades from at least 10 distinct buyers,
- at least 62% of total volume and 66% of decayed recent flow
  (half-life ~900 slots) on the buy side, with at least 0.7 SOL of
  recent buy flow,
- price up 20%–220% from first sight but not vertical
  (within 25% of its fast EMA, within 15% of its peak),
- fast EMA clearly above slow EMA, creator has never sold, and no
  whale sell (>10% of real reserve) in the last 900 slots.

Size is roughly 0.13–0.24 SOL, capped at 0.6% of the coin's real
reserve (harness cap: 1%), at most 4 open positions. If account
equity falls below 8.5 SOL, size halves automatically.

Exits are deliberately early: sell half at +60% net of estimated
fees, everything at +150%, a trailing stop after +30% that gives back
at most a quarter of peak value, a hard stop at −18%, immediate exit
on creator sell or curve completion, stale/time stops, and an
end-of-window flatten. A mint is never bought twice.

The 20-coin round-trip guardrail is tracked against elapsed window
time; if the pace falls behind, filters relax in two steps while
position size shrinks, so breadth is achieved without large bets.

## Run

Newline-delimited JSON on stdin/stdout: the harness sends `hello`
then `batch` messages; the bot replies once per batch echoing `seq`,
with buy orders in `quote_lamports` and sell orders in `token_amount`.

```sh
python3 main.py < batches.ndjson
```
