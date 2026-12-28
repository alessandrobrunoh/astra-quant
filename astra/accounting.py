"""V10-final BTC paper accounting. Keep USD equity and report its EUR value."""

import math
from decimal import Decimal

from . import BTC, STEPS
from .strategy import STEP, btc_change, exit_distances


def hourly_cost(rates, start, end):
    """Approximate continuous funding using each hour's absolute USD rate."""
    total = 0.
    while start < end:
        hour = start // 3600 * 3600
        stop = min(end, hour + 3600)
        if hour not in rates or not math.isfinite(rates[hour]):
            raise ValueError(f"Funding unavailable at {hour}")
        total += rates[hour] * (stop - start) / 3600
        start = stop
    return total


def mark(capital_usd, previous, book, funding_per_unit, signal, day, fee):
    """Run existing exits first, including during pauses. No same-day reentry."""
    step = STEPS[BTC]
    mid = (book["ask"] + book["bid"]) / 2
    held = previous.get("lots", 0)
    funding = held * step * funding_per_unit
    equity = previous.get("equity", capital_usd) + held * step * (mid - previous.get("mid", mid)) - funding
    decided = previous.get("decided")
    entry = previous.get("entry", 0.)
    stop, take = previous.get("stop"), previous.get("take")
    delta, fill, reason = 0, None, "monitor"
    if previous.get("stopped") or equity <= 0:
        return dict(previous, equity=equity, mid=mid, lots=0, stop=None, take=None, fill=None,
                    funding=funding, reason="insolvent", stopped=True)
    if held and held * (mid - stop) <= 0:
        delta, reason = -held, "stop"
    elif held and held * (mid - take) >= 0:
        delta, reason = -held, "take"
    elif signal and decided != day:
        change = btc_change(Decimal(str(equity)), Decimal(str(signal["target"])),
                            Decimal(str(mid)), Decimal(str(book["ask"])), held * STEP)
        delta = int(change / STEP)
        reason = "buy" if delta > 0 else "sell" if delta < 0 else "unchanged"
    after = held + delta
    if delta:
        side = "ask" if delta > 0 else "bid"
        if not abs(delta) * step <= book[side + "Size"]:
            raise ValueError("Insufficient displayed BTC size")
        fill = book[side]
        if abs(after) > abs(held):
            entry = (abs(held) * entry + abs(delta) * fill) / abs(after)
    if reason != "monitor":
        decided = day
        if after:
            loss, profit = map(float, exit_distances(Decimal(str(signal["sigma"]))))
            sign = 1 if after > 0 else -1
            stop, take = entry * (1 - sign * loss), entry * (1 + sign * profit)
        else:
            entry, stop, take = 0., None, None
    spread = delta * step * ((fill or mid) - mid)
    commission = abs(delta) * step * (fill or mid) * fee
    equity -= spread + commission
    return dict(equity=equity, mid=mid, lots=after, before=held, delta=delta, decided=decided,
                funding=funding, spread=spread, commission=commission, fill=fill, entry=entry,
                reason=reason, stopped=equity <= 0, stop=stop, take=take)
