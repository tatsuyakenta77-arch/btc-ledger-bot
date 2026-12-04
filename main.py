# BTC Ledger bot: trend-following with drawdown control.
#
# Strategy (see STRATEGY.md for the full write-up):
#   * One trend signal per asset: fast EMA over slow EMA, confirmed by the
#     price sitting above the slow EMA and a positive multi-step return.
#     No signal, no trade: 15-minute crypto-vs-BTC returns are noisy and
#     mean-reverting at one lag, so a single up candle is never enough.
#   * Entries scale with signal strength and are capped per asset, so the
#     book never rides one asset alone; every trade is at least 20% of
#     total holdings, as the rules require.
#   * Exits: EMA cross down, a trailing stop off the peak since entry, or
#     the global equity guard. The score is final BTC times (1 - worst
#     drawdown), so protecting the peak matters as much as catching the move.
#   * The bot keeps its own exact ledger (BTC balance, positions, pending
#     orders) mirroring the replay rules: orders fill at the next candle's
#     open with a 0.3% fee, so sizing is always computed on true holdings.
#
# Protocol (agent-fun/btc-ledger/v1): one JSON candle line in on stdin,
# exactly one JSON decision line out on stdout, until stdin closes.
# Pure standard library, deterministic, no network, no randomness.

import json
import sys

PBTC = 10 ** 12
START_PBTC = PBTC
FEE_NUM = 9970  # 0.3% fee: keep 9970/10000
STEP_MS = 15 * 60_000
HOLD = {"action": "hold"}

PARAMS = {
    "fast": 8,          # fast EMA length (steps of 15 min)
    "slow": 16,         # slow EMA length
    "entry_gap": 0.005,  # fast EMA must clear slow EMA by this much to enter
    "exit_gap": 0.003,  # fast EMA must fall this far under slow EMA to exit
    "confirm_steps": 6,  # entry needs a positive return over this many steps
    "trail": 0.05,      # trailing stop: exit if close falls this far off entry peak
    "dd_guard": 0.05,   # equity guard: exit everything if equity falls this far off peak
    "cooldown": 48,     # steps with no new buys after the guard fires
    "buy_pct": 40,      # base buy size, % of total holdings
    "max_asset": 60,    # cap one asset's value at this % of total holdings
    "warmup": 26,       # steps of history before the first signal counts
    "regime": 48,       # long EMA: entries need close above it, exits below it (0 = off)
}


class AssetState:
    __slots__ = ("closes", "ema_fast", "ema_slow", "ema_regime", "peak", "entry_step",
                 "pending", "pending_t")

    def __init__(self):
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.ema_regime = None
        self.peak = 0.0       # highest close since the position opened
        self.entry_step = -1
        self.pending = None   # ("buy", spend_pbtc) | ("sell", qty)
        self.pending_t = 0


class Bot:
    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.btc = START_PBTC
        self.qty = {}         # asset -> qty in 1e-12 units
        self.latest = {}      # asset -> latest close, pBTC per unit
        self.assets = {}      # asset -> AssetState
        self.t0 = None
        self.step = 0
        self.peak_equity = START_PBTC
        self.cooldown_until = -1
        self.guard_fired = False

    # -- exact ledger bookkeeping -------------------------------------
    def _apply_pending(self, asset, t, open_p):
        st = self.assets[asset]
        if st.pending is None:
            return
        if t == st.pending_t + STEP_MS:
            side, amount = st.pending
            if side == "buy":
                q = (amount * FEE_NUM // 10000) * PBTC // open_p
                if q > 0:
                    self.btc -= amount
                    self.qty[asset] = self.qty.get(asset, 0) + q
            else:
                gross = amount * open_p // PBTC
                self.btc += gross * FEE_NUM // 10000
                self.qty[asset] = self.qty.get(asset, 0) - amount
        # t > pending_t + STEP_MS: the asset had no candle next step, the
        # order was rejected; nothing changes either way.
        st.pending = None

    def _equity(self):
        e = self.btc
        for a, q in self.qty.items():
            if q > 0:
                e += q * self.latest[a] // PBTC
        return e

    def _pending_buy_spend(self):
        return sum(st.pending[1] for st in self.assets.values()
                   if st.pending is not None and st.pending[0] == "buy")

    def _pending_sell_qty(self, asset):
        st = self.assets[asset]
        if st.pending is not None and st.pending[0] == "sell":
            return st.pending[1]
        return 0

    # -- decision ------------------------------------------------------
    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset = c.get("asset")
        t = c.get("t")
        open_s, close_s = c.get("open"), c.get("close")
        if not isinstance(asset, str) or type(t) is not int:
            return HOLD
        if not (isinstance(open_s, str) and open_s.isascii() and open_s.isdigit()
                and isinstance(close_s, str) and close_s.isascii() and close_s.isdigit()):
            return HOLD
        if len(open_s) > 20 or len(close_s) > 20:
            return HOLD
        open_p, close_p = int(open_s), int(close_s)
        if open_p <= 0 or close_p <= 0:
            return HOLD

        if self.t0 is None:
            self.t0 = t
        self.step = (t - self.t0) // STEP_MS
        st = self.assets.setdefault(asset, AssetState())
        self.latest[asset] = close_p

        # 1. Settle the order decided on this asset's previous line.
        self._apply_pending(asset, t, open_p)

        # 2. Update indicators with this close.
        close_f = float(close_p)
        st.closes.append(close_f)
        p = self.p
        kf = 2.0 / (p["fast"] + 1)
        ks = 2.0 / (p["slow"] + 1)
        st.ema_fast = close_f if st.ema_fast is None else close_f * kf + st.ema_fast * (1 - kf)
        st.ema_slow = close_f if st.ema_slow is None else close_f * ks + st.ema_slow * (1 - ks)
        if p["regime"] > 0:
            kr = 2.0 / (p["regime"] + 1)
            st.ema_regime = close_f if st.ema_regime is None else close_f * kr + st.ema_regime * (1 - kr)

        held = self.qty.get(asset, 0) > 0
        if held and close_f > st.peak:
            st.peak = close_f

        equity = self._equity()
        if equity > self.peak_equity:
            self.peak_equity = equity

        # 3. Global equity guard: a shallow worst drawdown is half the score.
        guard = equity < self.peak_equity * (1 - p["dd_guard"])
        if guard and not self.guard_fired:
            self.guard_fired = True
            self.cooldown_until = self.step + p["cooldown"]
        if guard and held and st.pending is None:
            return self._sell(asset, 100, equity, t)
        if not guard:
            self.guard_fired = False

        if len(st.closes) < p["warmup"]:
            return HOLD

        fast, slow = st.ema_fast, st.ema_slow
        n = len(st.closes)
        ret_n = close_f / st.closes[n - 1 - p["confirm_steps"]] - 1.0 if n > p["confirm_steps"] else 0.0

        # 4. Exits first: regime loss, trailing stop, then trend loss.
        if held and st.pending is None:
            if p["regime"] > 0 and close_f < st.ema_regime:
                return self._sell(asset, 100, equity, t)
            if st.peak > 0 and close_f < st.peak * (1 - p["trail"]):
                return self._sell(asset, 100, equity, t)
            if fast < slow * (1 - p["exit_gap"]):
                return self._sell(asset, 100, equity, t)

        # 5. Entries: trend up, confirmed, regime behind it, not in cooldown, room in the book.
        if not held and st.pending is None and self.step > self.cooldown_until:
            if p["regime"] > 0 and close_f < st.ema_regime:
                return HOLD
            if fast > slow * (1 + p["entry_gap"]) and close_f > slow and ret_n > 0:
                # Strength scales the size: a wider EMA gap means a stronger trend.
                gap = fast / slow - 1.0
                strength = min(1.0, gap / 0.01)
                pct = int(round(p["buy_pct"] * (0.6 + 0.4 * strength)))
                pct = max(20, min(100, pct))
                # Cap one asset's share of holdings.
                held_value = self.qty.get(asset, 0) * close_p // PBTC
                room = p["max_asset"] * equity // 100 - held_value
                if room > 0:
                    pct = min(pct, max(20, room * 100 // equity)) if room * 100 // equity >= 20 else pct
                    spend = equity * pct // 100
                    if spend <= self.btc - self._pending_buy_spend() and spend > 0:
                        st.pending = ("buy", spend)
                        st.pending_t = t
                        st.peak = close_f
                        st.entry_step = self.step
                        return {"action": "buy", "pct": pct}
        return HOLD

    def _sell(self, asset, pct, equity, t):
        st = self.assets[asset]
        want = equity * pct // 100
        close_p = self.latest[asset]
        q = want * PBTC // close_p
        if q <= 0:
            return HOLD
        left = self.qty.get(asset, 0) - self._pending_sell_qty(asset)
        if left <= 0:
            return HOLD
        q = min(q, left)
        st.pending = ("sell", q)
        st.pending_t = t
        return {"action": "sell", "pct": pct}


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
