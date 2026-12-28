"""Index indicators by close date, targets by execution date (UTC)."""

from decimal import Decimal, ROUND_HALF_UP

import numpy as np
import pandas as pd

from . import ASSETS, BTC, STEPS

DAY = pd.Timedelta(days=1)
STEP = Decimal(str(STEPS[BTC]))


def btc_change(equity, target, mid, ask, held):
    """Signed BTC change for paper and production, expressed in BTC, not lots."""
    lots = (equity * target / mid - held) / STEP
    delta = lots.quantize(Decimal(1), ROUND_HALF_UP) * STEP
    if abs(held + delta) * ask > equity:
        delta = int(lots) * STEP
    if target and held + delta == 0 and STEP * ask <= equity:
        delta = STEP.copy_sign(target) - held
    if held * delta < 0:
        # A reversal must flatten first, never cross through zero.
        delta = max(-abs(held), min(abs(held), delta))
    return delta


def exit_distances(sigma):
    """Fractional stop and take distances before exchange-specific margin limits."""
    return min(Decimal(".12"), max(Decimal(".05"), 4 * sigma)), min(Decimal(".5"), 6 * sigma)


def band(raw):
    values = raw.to_numpy(copy=True)
    for i in range(1, len(values)):
        prev, new = values[i-1], values[i]
        if prev * new > 0 and abs(prev - new) < .05:
            values[i] = prev
    return pd.Series(values, index=raw.index)


def combine(original, momentum, vol):
    boost = (original * momentum > 0) & (abs(momentum) == 1) & (vol >= .4)
    return original * (1 + boost * 1)


def indicators(rows, yesterday):
    frame = pd.DataFrame(rows, columns=["time", "low", "high", "open", "close", "volume"])
    frame.index = pd.to_datetime(frame.time, unit="s")
    frame = frame.sort_index().loc[:yesterday].astype(float)
    if not frame.index.equals(pd.date_range("2017-07-01", yesterday)):
        raise ValueError("Missing or duplicate Coinbase day")
    c, low, high = frame.close, frame.low, frame.high
    if not (np.isfinite(frame.values).all() and (low > 0).all()
            and c.between(low, high).all() and frame.open.between(low, high).all()):
        raise ValueError("Invalid Coinbase OHLC")
    trend = np.sign(c.rolling(10).mean() - c.rolling(40).mean())
    direction = np.sign(c - c.rolling(100).mean())
    breakout = pd.Series(np.select(
        [c > high.rolling(20).max().shift(), c < low.rolling(20).min().shift()],
        [1., -1.], default=np.nan), index=c.index).ffill().fillna(0)
    efficiency = c.diff(20).abs() / c.diff().abs().rolling(20).sum()
    z = (c - c.rolling(20).mean()) / c.rolling(20).std()
    returns = c.pct_change()
    sigma = returns.rolling(20).std()
    shock = returns.abs().rolling(3).max() >= .06
    vol = .5 * (1 - .5 * shock) * (.02 / sigma).clip(upper=1)
    mom = sum(np.sign(c.diff(n)) for n in (20, 60, 120)) / 3
    result = pd.DataFrame(dict(trend=trend, direction=direction, breakout=breakout,
                               efficiency=efficiency, z=z, sigma=sigma, vol=vol,
                               mom=mom, change=c.diff(20))).loc["2017-12-31":]
    if not np.isfinite(result.values).all() or (result.sigma <= 0).any():
        raise ValueError("Undefined indicator")
    result.index += DAY
    return result


def signals(history, yesterday):
    frames = {s: indicators(history[s], yesterday) for s in ASSETS}
    both_down = (frames["BTC"].direction < 0) & (frames["ETH"].direction < 0)
    for x in frames.values():
        w = ((x.efficiency - .2) / .2).clip(0, 1)
        mean = -np.sign(x.z).where(x.z.abs() >= 1.5, 0)
        a = x.vol * (w * (x.trend + x.breakout) / 2 + (1 - w) * mean)
        x["a_raw"] = a.where(a * x.direction > 0, 0)
        long = (x.direction > 0) & (x.efficiency > .2) & (x.change > 0)
        short = (both_down & (x.efficiency >= .4) & (x.change < 0)
                 & (x.trend == -1) & (x.breakout == -1))
        confirmations = (x.trend == 1).astype(int) + (x.breakout == 1).astype(int)
        x["b_raw"] = (x.vol * confirmations / 2).where(long, 0).where(~short, -x.vol)
        x["p_raw"] = x.vol * x.mom
        for key in "abp":
            x[key] = band(x[key + "_raw"])
        x["original"] = (x.a + x.b) / 4 + x.p / 2
        x["target"] = combine(x.original, x.mom, x.vol)
        x["boost"] = x.target != x.original
    return frames
