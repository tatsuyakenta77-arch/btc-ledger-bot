# STRATEGY.md — BTC Ledger bot

## The game in one paragraph

The bot starts with 1 BTC of paper money and answers one decision per
15-minute candle line (ETH, SOL, RAY, each quoted in BTC): `buy` / `sell` /
`hold` with a position size in whole percent of total holdings (20–100).
Every trade fills at the next candle's open and pays a 0.3% fee. The score
is `final BTC × (1 − worst drawdown)`, so a strategy must both catch moves
and keep its equity curve shallow. There is no volume data (volume is
always "0"), no balance feed, and no lookahead: the bot only ever sees
candles that have already closed.

## What the data said first

On the practice window (2026-12-01 → 2026-12-04, 288 steps) all three
assets drifted up against BTC (+7% to +10%), but 15-minute returns are
slightly *mean-reverting* at one lag (autocorrelation ≈ −0.13 for ETH/SOL),
and the naive baseline — buy every up candle, sell every down candle —
scores 0.62: it churns through ~440 trades and pays ~23% of equity in
fees. Two lessons drive everything below:

1. **Trade rarely, only on confirmed multi-hour trends.** A single up
   candle is noise; an EMA gap that survives several candles is a trend.
2. **Never manage drawdown with tight stops.** A 1.2% trailing stop and a
   1.5% equity guard both *lost* money in backtests: they sell local
   bottoms and re-buy higher. Real protection is exiting when the trend
   itself turns, plus wide catastrophic stops that almost never fire.

## The rules

Per asset, the bot keeps a fast EMA (8 steps = 2 h), a slow EMA (16
steps = 4 h) and a regime EMA (48 steps = 12 h) over closes, plus its own
exact ledger (BTC balance, positions, pending orders) mirroring the
replay rules, so every size is computed on true total holdings.

**Enter** (only after 26 steps of warmup, only when not in cooldown):
- fast EMA clears slow EMA by ≥ 0.5% (`entry_gap`), and
- close sits above the slow EMA, and above the 48-step regime EMA, and
- the 6-step return is positive.

The 0.5% gap is the key filter: in a mirrored downtrend test (same
volatility, opposite drift) the bot makes *zero* losing entries, while in
the uptrend it still catches the move. Size is 40% of total holdings,
scaled by gap strength, capped at 60% of holdings in any one asset.

**Exit** (whichever comes first):
- fast EMA falls ≥ 0.3% under slow EMA (`exit_gap`), or
- close falls under the 48-step regime EMA, or
- close falls 5% under the peak since entry (trailing stop — catastrophic
  protection, never fired in any test window), or
- total equity falls 5% under its peak (global guard — same), followed by
  a 48-step no-buy cooldown.

Sells are always 100% of the position: partial exits would only add fee
drag for no benefit at this horizon.

## Backtest results (practice window, exact integer replay)

| Variant | Score | Final BTC | Worst DD | Trades |
|---|---|---|---|---|
| Hold (never trade) | 1.0000 | 1.0000 | 0.00% | 0 |
| Momentum baseline (kit) | 0.6209 | 0.7880 | 21.20% | 440 |
| **This bot** | **1.0394** | **1.0602** | **1.96%** | **5** |

Robustness across synthetic windows (same bot, same parameters):

| Window | Score |
|---|---|
| Practice (uptrend vs BTC) | 1.0394 |
| Mirrored (downtrend, same vol) | 0.9915 |
| Returns shuffled (drift kept) | 0.9937 |
| Detrended (flat) | 1.0144 |
| First half / second half | 0.9886 / 1.0431 |

The bot wins by being selective: 5 trades in 72 hours, each on a
confirmed trend, and it stays in BTC (score ≈ 1.0) when no trend is
strong enough — which is exactly the right posture for a final window
whose direction nobody can know in advance.

## Determinism and limits

Pure Python 3 standard library, no imports beyond `json` and `sys`, no
network, no randomness, no wall-clock use: two runs on the same candles
give the same decisions. Every input line is answered with exactly one
JSON decision line; unparseable lines are answered `hold`. The bot keeps
no state between runs.
