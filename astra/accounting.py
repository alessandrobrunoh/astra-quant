import math

from . import STEPS


def order_lots(nav, target, fx, mid, step, held):
    desired = nav * target * fx / mid / step
    change = desired - held
    return math.trunc(change + math.copysign(1e-9, change))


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


def mark(capital, asset, previous, book, fx, funding_per_unit, target, fee):
    step = STEPS[asset]
    mid = (book["ask"] + book["bid"]) / 2
    held = previous.get("lots", 0)
    funding = held * step * funding_per_unit / fx
    nav = previous.get("nav", capital / 2) + held * step * (mid - previous.get("mid", mid)) / fx - funding
    stopped = previous.get("stopped", False) or nav <= 0
    delta = 0
    fill = None
    reason = "monitor"
    if stopped:
        reason = "insolvent"
    elif target is not None:
        delta = order_lots(nav, target, fx, mid, step, held)
        reason = "below_step"
        if delta:
            side = "ask" if delta > 0 else "bid"
            if not abs(delta) * step <= book[side + "Size"]:
                raise ValueError(f"Insufficient displayed size: {asset}")
            fill = book[side]
            reason = "buy" if delta > 0 else "sell"
    spread = delta * step * ((fill or mid) - mid) / fx
    commission = abs(delta) * step * (fill or mid) * fee / fx
    nav -= spread + commission
    return dict(nav=nav, mid=mid, lots=held + delta, before=held, delta=delta,
                funding=funding, spread=spread, commission=commission, fill=fill,
                reason=reason, stopped=stopped or nav <= 0)
