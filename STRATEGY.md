# Strategy

`main.py` is a slow trend-following bot for the BTC Ledger competition. It
trades ETH, SOL and RAY against BTC on 15-minute candles, starting from
1 BTC of paper money, long only, at most two positions at once.

## How it decides

Each asset is tracked independently on its log closes (prices are pBTC per
whole unit):

- **Trend filter.** A fast EMA (48 bars = 12 h) must be above a slow EMA
  (192 bars = 48 h), and the latest close must be above the slow EMA.
  The 15-minute noise in this market (about 0.3–0.5% per bar) is an order
  of magnitude larger than the drift, so anything faster than this
  whipsaws: every fast variant tested on the practice window lost money
  to fees and false signals.
- **Momentum entry.** The 120-bar (30 h) log momentum must exceed +1.0%.
  An entry buys 50% of total holdings.
- **Warmup.** No entry before bar 192. The slow EMA needs the window's
  history before its signal means anything, and mid-window entries on
  the practice tape consistently lost money.
- **No entries in the final 8 steps** (the window is 288 steps): an order
  decided on the last step never fills, and a one-bar ride cannot pay
  its 0.6% round-trip fee.

## How it exits

A position is sold in full (100%) when any of these fires:

- **Trend flip** — the close falls below the slow EMA, or the fast EMA
  crosses below the slow EMA.
- **Trailing stop** — the close falls more than 3% below the highest
  close since entry (scaled up with recent volatility, 2.5x the mean
  absolute 15-minute move). Once the position's peak gain exceeds 6%,
  the trail tightens to 1.5% to lock in the profit.
- **Hard stop** — the close falls 7% below the entry close.

## Risk controls

- **Drawdown brake.** The bot tracks its own equity (BTC balance plus
  positions at latest closes). While equity sits more than 4% below its
  peak, no new entries are allowed; entries resume once the drawdown is
  back under 0.5%.
- **Position sizing.** 50% of total holdings per entry, at most two
  positions, so a single asset can never take the whole book. The bot
  tracks its own cash, pending orders and quantities in exact integers
  (pBTC), so it never issues a buy its balance cannot cover.
- **No averaging down, no martingale.** A losing position is never added
  to; size never grows after a loss.
- **Falling markets.** In a downtrend the trend filter simply never
  fires, so the bot stays in cash and keeps its 1 BTC. Verified on a
  time-reversed copy of the practice window: score exactly 1.000 BTC,
  zero trades.

## Determinism

No randomness, no network, no file access, standard library only. The
bot reads only stdin and writes exactly one JSON decision per input
line. Two runs on the same candles produce byte-identical decisions.
