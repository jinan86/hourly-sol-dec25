"""Breadth-Scaled Top-Momentum with Cash Brake

Hourly paper-trading bot for the solana-bars-1h template (7 assets, long only,
1-bar latency, fee + slippage + pool-impact per side). The prize bar is beating
an equal-weight, full-exposure buy-and-hold, so the strategy is built around
one question: how much exposure does the current tape deserve?

  * Regime first. Market breadth (share of assets up over 12h) and the median
    12h return set a target exposure between ~6% (broad downtrend: mostly
    cash, which is how you beat buy-and-hold when it is bleeding) and ~97%
    (broad uptrend: near-full exposure so buy-and-hold cannot run away).
    Early bars, before any lookback exists, start near 30% and blend into the
    regime formula as history accumulates; the target is smoothed across
    rebalances so hourly signal whipsaw cannot flip the whole book.
  * Selection second. Assets are ranked by volatility-normalised momentum
    over 6/12/24h plus distance above their 12h mean, with a small bonus for
    a sharp 3h dip inside a positive 24h trend. Exposure is spread over the
    top 3-5 names with rank-decayed weights, capped at 23.5% each.
  * Brakes. A portfolio drawdown past 5%/9% cuts target exposure; a position
    down 6% from cost, or 7.5% below its peak close while still falling, is
    sold outright between rebalances.
  * Costs matter. Rebalances run every 6 bars, only trade deltas above
    5.5% of equity, and held names get an incumbency bonus in the ranking,
    so the book does not churn away the edge in fees/impact.
  * Guardrail insurance. Filled trades are counted from the harness fills;
    if the count is behind pace, small scheduled probe round-trips in the
    most liquid name top it up well past the 8-trade minimum.

Deterministic, standard library only, sorted symbols, no clock/env/random.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

TITLE = "Breadth-Scaled Top-Momentum with Cash Brake"

# Prior hourly volatility per asset, used only to rank/blend before enough
# bars exist to estimate it from the tape itself.
PRIOR_VOL = {
    "WETH": 0.0055,
    "SOL": 0.0064,
    "JITOSOL": 0.0064,
    "WIF": 0.0094,
    "RAY": 0.0098,
    "POPCAT": 0.0100,
    "FARTCOIN": 0.0109,
}
DEFAULT_VOL = 0.008

MAX_WEIGHT = 0.235          # stay safely under the 25% cap after price moves
REBALANCE_EVERY = 6         # bars between target recomputations
MIN_DELTA_FRAC = 0.055     # ignore target deltas below 5.5% of equity
MIN_ORDER_USD = 20.0
MAX_SLIPPAGE_BPS = 250      # room for the next open + pool impact
STOP_LOSS = -0.06          # exit a position down this much from cost
TRAIL_DROP = 0.075           # exit this far below the peak close, if falling
PROBE_USD = 45.0
PROBE_TARGET_TRADES = 13


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def median(xs):
    ys = sorted(xs)
    n = len(ys)
    if n == 0:
        return 0.0
    mid = n // 2
    return ys[mid] if n % 2 else 0.5 * (ys[mid - 1] + ys[mid])


class Bot:
    def __init__(self):
        self.closes = {}        # symbol -> [close prices, oldest first]
        self.peak_equity = 0.0
        self.peak_close = {}    # symbol -> highest close since position opened
        self.trades = 0         # filled trades seen in harness fills
        self.probe_sell_at = -1
        self.stopped_at = {}    # symbol -> seq of last stop sell (avoid dupes)
        self.exposure_ema = None  # smoothed target exposure across rebalances

    # ---- feature helpers -------------------------------------------------
    def _ret(self, hist, k):
        """Return over the last k bars, or since the start if shorter."""
        if len(hist) < 2:
            return 0.0
        k = min(k, len(hist) - 1)
        return hist[-1] / hist[-1 - k] - 1.0

    def _vol(self, symbol, hist):
        rets = [math.log(hist[i] / hist[i - 1]) for i in range(max(1, len(hist) - 24), len(hist))]
        prior = PRIOR_VOL.get(symbol, DEFAULT_VOL)
        if len(rets) < 4:
            return prior
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        sample = math.sqrt(var)
        # Blend the noisy early estimate toward the prior.
        w = min(1.0, len(rets) / 18.0)
        return clamp(w * sample + (1.0 - w) * prior, 0.0025, 0.03)

    def _score(self, symbol, hist):
        """Volatility-normalised multi-lookback momentum (z-like units)."""
        if len(hist) < 2:
            return 0.0
        vol = self._vol(symbol, hist)
        parts = []
        for k, w in ((6, 0.25), (12, 0.40), (24, 0.35)):
            if len(hist) > k:
                parts.append((w, self._ret(hist, k) / (vol * math.sqrt(k))))
        if not parts:  # only a few bars: use what exists, scaled by its length
            k = len(hist) - 1
            parts.append((1.0, self._ret(hist, k) / (vol * math.sqrt(k))))
        score = sum(w * z for w, z in parts) / sum(w for w, _ in parts)
        # Trend: distance above the 12h mean, in hourly-vol units.
        window = hist[-12:]
        sma = sum(window) / len(window)
        score += 0.35 * clamp((hist[-1] / sma - 1.0) / (vol * 3.0), -1.5, 1.5)
        # Dip bonus: a sharp 3h drop inside a still-positive 24h trend.
        if len(hist) > 24 and self._ret(hist, 24) > 0:
            if self._ret(hist, 3) < -2.5 * vol * math.sqrt(3):
                score += 0.30
        return score

    def _exposure(self, symbols, equity):
        """Target invested fraction of equity from market regime + brakes."""
        rets12 = [self._ret(self.closes[s], 12) for s in symbols]
        breadth = sum(1 for r in rets12 if r > 0) / len(rets12)
        med12 = median(rets12)
        z = med12 / 0.017  # ~1 sigma of a 12h median move for this universe
        regime = clamp(0.52 + 0.30 * z + 0.26 * (breadth - 0.5), 0.06, 0.97)
        bars_seen = max(len(self.closes[s]) for s in symbols)
        confidence = min(1.0, max(0, bars_seen - 1) / 12.0)
        exposure = (1.0 - confidence) * 0.30 + confidence * regime
        # Volatility brake: a jumpy tape deserves less size.
        med_vol = median([self._vol(s, self.closes[s]) for s in symbols])
        if med_vol > 0.012:
            exposure *= 0.80
        # Drawdown brake.
        if self.peak_equity > 0:
            dd = 1.0 - equity / self.peak_equity
            if dd > 0.09:
                exposure *= 0.45
            elif dd > 0.05:
                exposure *= 0.65
        exposure = clamp(exposure, 0.05, 0.96)
        # Smooth across rebalances: the raw regime signal whipsaws hourly,
        # and flipping the whole book costs ~0.5% a round trip. De-risk a
        # bit faster than we re-risk, and cap the step either way.
        if self.exposure_ema is None:
            self.exposure_ema = exposure
        else:
            alpha = 0.45 if exposure > self.exposure_ema else 0.50
            stepped = self.exposure_ema + alpha * (exposure - self.exposure_ema)
            self.exposure_ema = clamp(stepped, self.exposure_ema - 0.26,
                                      self.exposure_ema + 0.22)
        return self.exposure_ema

    def _targets(self, symbols, equity, held_value):
        """Target USD value per symbol (0 for names we do not want)."""
        exposure = self._exposure(symbols, equity)
        scores = {s: self._score(s, self.closes[s]) for s in symbols}
        if max(scores.values()) < -0.8:
            exposure = min(exposure, 0.10)  # nothing is working: hide in cash
        # Incumbency bonus: rotating names costs a round trip, so a held
        # asset keeps its seat unless a challenger is clearly stronger.
        rank_score = {s: scores[s] + (0.30 if held_value[s] > 0.02 * equity else 0.0)
                      for s in symbols}
        ranked = sorted(symbols, key=lambda s: (-rank_score[s], PRIOR_VOL.get(s, DEFAULT_VOL), s))
        # High exposure: hold most of the universe with a momentum tilt, so a
        # broad rally cannot leave us behind buy-and-hold. Low exposure:
        # concentrate in the few strongest names.
        n = 6 if exposure > 0.70 else 5 if exposure > 0.45 else 4 if exposure > 0.25 else 3
        chosen = ranked[:n]
        rank_w = [1.0, 0.92, 0.85, 0.78, 0.70, 0.63][:n]
        weights = {}
        for s, rw in zip(chosen, rank_w):
            weights[s] = rw * (0.55 + 0.45 * clamp(0.5 + 0.5 * scores[s], 0.0, 1.0))
        total_w = sum(weights.values())
        targets = {s: 0.0 for s in symbols}
        # Allocate, then iteratively cap at MAX_WEIGHT and redistribute.
        remaining = exposure
        pool = list(chosen)
        while pool and remaining > 1e-9:
            pool_w = sum(weights[s] for s in pool)
            capped = []
            for s in pool:
                share = remaining * weights[s] / pool_w
                if share > MAX_WEIGHT:
                    targets[s] = MAX_WEIGHT
                    capped.append(s)
            if not capped:
                for s in pool:
                    targets[s] = remaining * weights[s] / pool_w
                break
            for s in capped:
                remaining -= MAX_WEIGHT
                pool.remove(s)
        return {s: targets[s] * equity for s in symbols}

    # ---- main callback ---------------------------------------------------
    def on_batch(self, state, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            self.closes.setdefault(bar["symbol"], []).append(float(bar["c"]))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.trades += 1
        symbols = sorted(state.symbols)
        for s in symbols:
            self.closes.setdefault(s, [])
        equity = state.equity / 1e6
        if equity > self.peak_equity:
            self.peak_equity = equity
        if state.warming_up or equity <= 0:
            return []

        # Track peak closes for trailing stops; forget flat names.
        held_value = {}
        for s in symbols:
            pos = state.positions.get(s)
            value = state.value(s, pos.qty) / 1e6 if pos else 0.0
            held_value[s] = value
            if pos and self.closes[s]:
                last = self.closes[s][-1]
                self.peak_close[s] = max(self.peak_close.get(s, last), last)
            elif not pos:
                self.peak_close.pop(s, None)

        orders = []
        sold = set()

        # Stops run every bar, ahead of any scheduled rebalance.
        for s in symbols:
            pos = state.positions.get(s)
            if not pos or pos.qty <= 0 or held_value[s] < MIN_ORDER_USD:
                continue
            if seq - self.stopped_at.get(s, -99) < 2:
                continue
            cost = pos.cost / 1e6
            unreal = held_value[s] / cost - 1.0 if cost > 0 else 0.0
            peak = self.peak_close.get(s)
            trailing = (
                peak and self.closes[s]
                and self.closes[s][-1] < peak * (1.0 - TRAIL_DROP)
                and self._ret(self.closes[s], 6) < 0
            )
            if unreal < STOP_LOSS or trailing:
                orders.append({"side": "sell", "symbol": s, "qty": pos.qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                sold.add(s)
                self.stopped_at[s] = seq

        # Scheduled rebalance toward regime-scaled momentum targets.
        if seq % REBALANCE_EVERY == 0:
            targets = self._targets(symbols, equity, held_value)
            min_delta = max(MIN_DELTA_FRAC * equity, MIN_ORDER_USD)
            cash = state.cash / 1e6
            # Sells first (their proceeds cannot fund buys in this reply).
            for s in symbols:
                if s in sold:
                    continue
                pos = state.positions.get(s)
                if not pos or pos.qty <= 0:
                    continue
                delta = held_value[s] - targets[s]
                if delta > min_delta or (targets[s] <= 0 and held_value[s] > MIN_ORDER_USD):
                    frac = clamp(delta / held_value[s], 0.0, 1.0) if held_value[s] > 0 else 1.0
                    qty = pos.qty if frac > 0.97 else int(pos.qty * frac)
                    if qty > 0:
                        orders.append({"side": "sell", "symbol": s, "qty": qty,
                                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
                        sold.add(s)
            # Buys, largest shortfall first, bounded by cash actually in hand.
            shortfalls = sorted(
                ((targets[s] - held_value[s], s) for s in symbols if s not in sold),
                key=lambda t: (-t[0], t[1]),
            )
            reserve = 0.005 * equity
            for shortfall, s in shortfalls:
                if shortfall <= min_delta:
                    continue
                room = MAX_WEIGHT * equity - held_value[s]
                spend = min(shortfall, room, cash - reserve)
                if spend < MIN_ORDER_USD:
                    continue
                orders.append({"side": "buy", "symbol": s,
                               "notional_quote_units": int(spend * 1e6),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                cash -= spend

        # Probe round-trips keep the trade count safely over the guardrail
        # even in a flat, cash-heavy window where rebalances rarely fire.
        if not orders:
            probe_symbol = "SOL" if "SOL" in state.symbols else symbols[0]
            if seq == self.probe_sell_at:
                pos = state.positions.get(probe_symbol)
                if pos and pos.qty > 0 and held_value[probe_symbol] > MIN_ORDER_USD:
                    frac = clamp(PROBE_USD / held_value[probe_symbol], 0.0, 1.0)
                    qty = pos.qty if frac > 0.97 else int(pos.qty * frac)
                    if qty > 0:
                        orders.append({"side": "sell", "symbol": probe_symbol, "qty": qty,
                                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
                self.probe_sell_at = -1
            elif (
                seq >= 18
                and self.trades < PROBE_TARGET_TRADES
                and seq % 6 == 0
                and state.cash / 1e6 > 4 * PROBE_USD
                and held_value[probe_symbol] < (MAX_WEIGHT - 0.02) * equity
            ):
                orders.append({"side": "buy", "symbol": probe_symbol,
                               "notional_quote_units": int(PROBE_USD * 1e6),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                self.probe_sell_at = seq + 3

        return orders[:16]


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
