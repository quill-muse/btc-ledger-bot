#!/usr/bin/env python3
"""btc-ledger-bot: trend-following bot for the BTC Ledger competition.

Reads 15-minute candles quoted in pBTC on stdin (one JSON object per line:
{"asset", "t", "open", "high", "low", "close", "volume"}) and writes exactly
one JSON decision per line: hold, or buy/sell a whole percent (20-100) of
total holdings.

Strategy (see STRATEGY.md): per-asset EMA trend filter (fast 12 vs slow 48
bars on log closes) plus 24-bar momentum for entries; exits on trend flip,
a volatility-scaled trailing stop, or a hard stop; a portfolio drawdown
brake blocks new entries; at most two positions at once; long only, no
averaging down, no martingale. Fully deterministic: no randomness, no
network, no file access, standard library only.

The bot tracks its own ledger in exact integers (pBTC balances, quantities
in 1e-12 units) mirroring the competition rules, so it knows its cash,
its positions, and when its pending orders fill (at the next candle's
open, one step later).
"""

import json
import math
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12
START_PBTC = 10 ** 12
FEE_NUM = 9970  # 0.3% fee: keep 9970/10000

# Strategy parameters. Chosen coarsely for robustness on the practice window:
# a slow trend filter and long momentum keep the bot out of 15-minute noise
# (which whipsawed every faster variant), wide stops let a real trend run,
# and the drawdown brake keeps it in cash when the trend is down. The exact
# values sit in the middle of a flat plateau, not at a tuned peak.
FAST_N = 48           # fast EMA length, bars (12 h)
SLOW_N = 192          # slow EMA length, bars (48 h)
MOM_N = 120           # momentum lookback, bars (30 h)
MOM_MIN = 0.010       # min 120-bar log momentum to enter (+1.0%)
BUY_PCT = 50          # percent of total holdings per entry
MAX_POSITIONS = 2     # max concurrent positions
HARD_STOP = 0.93      # exit if close falls 7% below entry close
TRAIL_MIN = 0.03      # min trailing-stop distance below peak close
TRAIL_VOL_MULT = 2.5  # trailing distance also scales with volatility
LOCK_GAIN = 0.06      # above this peak gain, trailing stop tightens
LOCK_TRAIL = 0.015    # tightened trailing distance
COOLDOWN = 0          # bars to wait after an exit before re-entering
BRAKE_DD = 0.04       # block entries while equity is >4% off its peak
BRAKE_RELEASE = 0.005  # entries resume once drawdown is back under 0.5%
LAST_ENTRY_STEP = 280  # no new entries in the final 8 steps (288 total)
WARMUP = SLOW_N       # bars before the first entry is allowed


class AssetState:
    __slots__ = ("closes", "ema_fast", "ema_slow", "qty", "pending",
                 "entry_close", "peak_close", "cooldown_until",
                 "last_mom_close")

    def __init__(self):
        self.closes = []        # log closes, newest last
        self.ema_fast = None
        self.ema_slow = None
        self.qty = 0            # quantity held, in 1e-12 units
        self.pending = None     # (side, t_decided, spend_or_qty)
        self.entry_close = 0.0  # log close at entry fill (approx: entry line)
        self.peak_close = 0.0   # highest log close since entry
        self.cooldown_until = -1
        self.last_mom_close = None


def ema_update(prev, x, n):
    alpha = 2.0 / (n + 1)
    return x if prev is None else prev + alpha * (x - prev)


def value(qty, price):
    return qty * price // PBTC


class Bot:
    def __init__(self):
        self.assets = {}
        self.balance = START_PBTC
        self.latest_close = {}   # asset -> close price (int pBTC)
        self.step = -1           # index of current step (distinct t)
        self.last_t = None
        self.equity_peak = START_PBTC
        self.brake_on = False

    def state(self, asset):
        return self.assets.setdefault(asset, AssetState())

    def total_holdings(self):
        total = self.balance
        for a, st in self.assets.items():
            if st.qty and a in self.latest_close:
                total += value(st.qty, self.latest_close[a])
        return total

    def reserved_buys(self):
        return sum(p[2] for st in self.assets.values()
                   if st.pending is not None and st.pending[0] == "buy"
                   for p in [st.pending])

    def settle_pending(self, asset, t, open_price):
        """Apply the fill of the order decided on this asset's previous line,
        if this line is exactly one step later (otherwise it was rejected)."""
        st = self.state(asset)
        p = st.pending
        st.pending = None
        if p is None:
            return
        side, t_decided, amount = p
        if t != t_decided + STEP_MS:
            return  # rejected: no candle at the next step
        if side == "buy":
            qty = (amount * FEE_NUM // 10000) * PBTC // open_price
            if qty == 0:
                return
            self.balance -= amount
            st.qty += qty
            st.entry_close = math.log(open_price)
            st.peak_close = st.entry_close
        else:
            qty = min(amount, st.qty)
            if qty == 0:
                return
            self.balance += value(qty, open_price) * FEE_NUM // 10000
            st.qty -= qty

    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return {"action": "hold"}
        if not isinstance(c, dict):
            return {"action": "hold"}
        asset = c.get("asset")
        t = c.get("t")
        open_s, close_s = c.get("open"), c.get("close")
        if not isinstance(asset, str) or type(t) is not int:
            return {"action": "hold"}
        if not (isinstance(open_s, str) and open_s.isascii() and open_s.isdigit()
                and isinstance(close_s, str) and close_s.isascii()
                and close_s.isdigit()):
            return {"action": "hold"}
        if len(open_s) > 20 or len(close_s) > 20:
            return {"action": "hold"}
        open_p, close_p = int(open_s), int(close_s)
        if open_p <= 0 or close_p <= 0:
            return {"action": "hold"}

        if t != self.last_t:
            self.step += 1
            self.last_t = t
        self.latest_close[asset] = close_p
        st = self.state(asset)
        self.settle_pending(asset, t, open_p)

        log_close = math.log(close_p)
        st.closes.append(log_close)
        if len(st.closes) > 200:
            del st.closes[0]
        st.ema_fast = ema_update(st.ema_fast, log_close, FAST_N)
        st.ema_slow = ema_update(st.ema_slow, log_close, SLOW_N)

        # Equity / drawdown brake (uses latest closes, pending buys still cash).
        equity = self.total_holdings()
        if equity > self.equity_peak:
            self.equity_peak = equity
        dd = (self.equity_peak - equity) / self.equity_peak
        if dd > BRAKE_DD:
            self.brake_on = True
        elif dd < BRAKE_RELEASE:
            self.brake_on = False

        # --- exit logic for a held position ---
        if st.qty > 0 and st.pending is None:
            if log_close > st.peak_close:
                st.peak_close = log_close
            trail = TRAIL_MIN
            if st.peak_close - st.entry_close > LOCK_GAIN:
                trail = LOCK_TRAIL
            # volatility-scaled trailing distance
            if len(st.closes) > MOM_N:
                vols = [abs(st.closes[i] - st.closes[i - 1])
                        for i in range(len(st.closes) - MOM_N, len(st.closes))]
                trail = max(trail, TRAIL_VOL_MULT * (sum(vols) / len(vols)))
            trend_down = (st.ema_fast is not None and st.ema_slow is not None
                          and (log_close < st.ema_slow or st.ema_fast < st.ema_slow))
            stop_hit = log_close < st.peak_close - trail
            hard_hit = log_close < st.entry_close + math.log(HARD_STOP)
            if trend_down or stop_hit or hard_hit:
                st.cooldown_until = self.step + COOLDOWN
                st.pending = ("sell", t, st.qty)
                return {"action": "sell", "pct": 100}
            return {"action": "hold"}

        # --- entry logic ---
        if st.qty > 0 or st.pending is not None:
            return {"action": "hold"}
        if self.step < WARMUP or self.step >= LAST_ENTRY_STEP:
            return {"action": "hold"}
        if self.step <= st.cooldown_until:
            return {"action": "hold"}
        if self.brake_on:
            return {"action": "hold"}
        n_open = sum(1 for s in self.assets.values() if s.qty > 0 or s.pending is not None)
        if n_open >= MAX_POSITIONS:
            return {"action": "hold"}
        if len(st.closes) <= MOM_N:
            return {"action": "hold"}
        momentum = log_close - st.closes[-1 - MOM_N]
        trend_up = (st.ema_fast is not None and st.ema_slow is not None
                    and st.ema_fast > st.ema_slow and log_close > st.ema_slow)
        if not trend_up or momentum < MOM_MIN:
            return {"action": "hold"}
        equity = self.total_holdings()
        spend = equity * BUY_PCT // 100
        avail = self.balance - self.reserved_buys()
        if spend > avail:
            pct = avail * 100 // equity if equity else 0
            if pct < 20:
                return {"action": "hold"}
            spend = equity * pct // 100
        else:
            pct = BUY_PCT
        st.pending = ("buy", t, spend)
        return {"action": "buy", "pct": pct}


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
