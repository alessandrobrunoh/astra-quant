import json
import logging
import time
from datetime import datetime, timezone
from zipfile import ZipFile

from . import ASSETS, CAPITALS, SHADOW_USD, STEPS, market, store
from .accounting import hourly_cost, mark
from .replay import seed
from .strategy import signals


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def encode(value):
    return json.dumps(value, allow_nan=False, separators=(",", ":"))


def daily(db, day, archive):
    saved = db.execute("SELECT payload FROM signals WHERE day=%s", (day,)).fetchone()
    if saved:
        return json.loads(saved[0])
    history, pending = {}, []
    for asset in ASSETS:
        rows = [json.loads(r) for r, in db.execute(
            "SELECT row FROM candles WHERE asset=%s ORDER BY ts", (asset,))]
        fresh = []
        if not rows and archive:
            with ZipFile(archive) as source:
                fresh = [r for r in seed(source, asset) if r[0] < day]
        start = max((r[0] for r in rows + fresh), default=1498867200 - market.DAY) + market.DAY
        fresh.extend(market.candles(asset, start, day))
        history[asset] = rows + fresh
        pending.extend((asset, r[0], encode(r)) for r in fresh)
    frames = signals(history, utc(day - market.DAY)[:10])
    result = {s: frame.iloc[-1].to_dict() for s, frame in frames.items()}
    with db.transaction():
        db.cursor().executemany("INSERT INTO candles VALUES(%s,%s,%s)", pending)
        db.execute("INSERT INTO signals VALUES(%s,%s)", (day, encode(result)))
    return result


def latest(db):
    row = db.execute("SELECT payload FROM samples ORDER BY ts DESC LIMIT 1").fetchone()
    return json.loads(row[0]) if row else {}


def record(db, previous, quote, targets, fee, paused):
    now, fx, books, rates = quote
    day = now // market.DAY * market.DAY
    since = previous.get("ts", now)
    if previous and now <= since:
        raise ValueError("Non-increasing clock")
    state = dict(ts=now, fx=fx, books=books, fee=fee, paused=paused,
                 version="dynamic-1", signals=targets, accounts={})
    hour = now // 3600 * 3600
    # Retry late publications without permanently blocking on small historical holes.
    state["estimated_zero_hours"] = {}
    for asset in ASSETS:
        missing = [h for h in range(since // 3600 * 3600, hour - 3600, 3600)
                   if h not in rates[asset]]
        if missing:
            if len(missing) > 4:
                raise ValueError(f"{asset}: excessive funding gap, manual review required")
            logging.warning("%s: estimating missing funding at zero for %s", asset, missing)
            state["estimated_zero_hours"][asset] = missing
            rates[asset].update(dict.fromkeys(missing, 0.))
    costs = {s: hourly_cost(rates[s], since, now) for s in ASSETS}
    if all(hour in rates[s] for s in ASSETS):
        state["rates"] = {"hour": hour, **{s: rates[s][hour] for s in ASSETS}}
    with db.transaction():
        if since < day:
            db.execute("INSERT INTO closes VALUES(%s,%s,%s)",
                       (since // market.DAY * market.DAY, since,
                        encode({k: a["nav"] for k, a in previous["accounts"].items()})))
        budgets = {str(n): n for n in CAPITALS}
        budgets["shadow"] = previous.get("accounts", {}).get("shadow", {}).get("initial", SHADOW_USD / fx)
        for name, capital in budgets.items():
            old = previous.get("accounts", {}).get(name, {})
            account = {"initial": capital}
            for asset in ASSETS:
                key = (day, name, asset)
                done = db.execute("SELECT 1 FROM decisions WHERE day=%s AND capital=%s AND asset=%s", key).fetchone()
                decide = not done and not paused and targets is not None
                target = targets[asset]["target"] if decide else None
                leg = mark(capital, asset, old.get(asset, {}), books[asset], fx, costs[asset], target, fee)
                prior = old.get(asset, {})
                leg["funding_total"] = prior.get("funding_total", 0) + leg["funding"]
                leg["funding_since"] = prior.get("funding_since", since)
                leg["estimated"] = prior.get("estimated", False) or asset in state["estimated_zero_hours"]
                account[asset] = leg
                if decide:
                    db.execute("INSERT INTO decisions VALUES(%s,%s,%s,%s,%s)", (*key, now, encode(leg)))
            nav = sum(account[s]["nav"] for s in ASSETS)
            peak = max(old.get("peak", capital), nav)
            account.update(nav=nav, peak=peak, dd=nav / peak - 1,
                           worst=min(old.get("worst", 0), nav / peak - 1))
            state["accounts"][name] = account
        db.execute("INSERT INTO samples VALUES(%s,%s)", (now, encode(state)))
    return state


def cycle(db, archive, fee):
    day = int(time.time()) // market.DAY * market.DAY
    previous = latest(db)
    try:
        targets = daily(db, day, archive)
    except Exception as exc:
        # A bad signal feed must not freeze P&L on existing positions.
        targets = None
        error = exc
    quote = market.snapshot(previous.get("ts"), previous.get("rates"))
    if quote[0] // market.DAY * market.DAY != day:
        raise ValueError("UTC rollover during update; retry")
    state = record(db, previous, quote, targets, fee, store.paused(db, "paper"))
    if targets is None:
        raise error
    return state


def status(db):
    state = latest(db)
    error = db.execute("SELECT ts,message FROM errors ORDER BY id DESC LIMIT 1").fetchone()
    if error and error[0] >= state.get("ts", 0):
        print("ALERT", utc(error[0]), error[1])
    if not state:
        print("PAPER | no samples")
        return False
    ts = state["ts"]
    print("PAPER | V10 Dynamic |", utc(ts), "PAUSED" if state["paused"] else "MONITORING")
    print("Next UTC boundary:", utc((ts // market.DAY + 1) * market.DAY))
    closes = [json.loads(row[0]) for row in db.execute("SELECT payload FROM closes ORDER BY day")]
    for key, a in state["accounts"].items():
        initial = a["initial"] if "initial" in a else int(key)
        points = [initial] + [c[key] for c in closes if key in c]
        peak, worst = points[0], 0.
        for value in points:
            peak = max(peak, value)
            worst = min(worst, value / peak - 1)
        recent = points[-59:] + [a["nav"]]
        low, high = min(recent), max(recent)
        graph = "".join("▁▂▃▄▅▆▇█"[round(7 * (v-low) / (high-low or 1))] for v in recent)
        exposure = {s: a[s]["lots"] * STEPS[s] * a[s]["mid"] / state["fx"] for s in ASSETS}
        label = f"Shadow USD {SHADOW_USD} → EUR" if key == "shadow" else f"EUR {key}"
        print(f"{label}: {a['nav']:.2f} ({a['nav']/initial-1:+.2%}) peak {a['peak']:.2f} "
              f"DD {a['dd']:.2%} worst {a['worst']:.2%} gross {sum(map(abs,exposure.values())):.2f} "
              f"net {sum(exposure.values()):+.2f}")
        print(f"  Daily worst DD {worst:.2%} | closes + current {graph}")
        for s in ASSETS:
            leg = a[s]
            weight = exposure[s] / leg["nav"] if leg["nav"] > 0 else float("nan")
            target = state["signals"][s]["target"] if state["signals"] else float("nan")
            print(f"  {s}: {leg['lots']} lots | target {target:+.2%} actual {weight:+.2%} | {leg['reason']}")
    return (0 <= time.time() - ts < 420 and state["signals"] is not None
            and not (error and error[0] >= ts)
            and not any(a[s]["stopped"] for a in state["accounts"].values() for s in ASSETS))
