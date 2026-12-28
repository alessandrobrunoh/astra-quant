import json
import logging
import time
from datetime import datetime, timezone
from zipfile import ZipFile

from . import ASSETS, BTC, PAPER_EUR, STEPS, VERSION, market, store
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
    state = json.loads(row[0]) if row else {}
    # Do not splice a previous multi-asset portfolio into the BTC-only curve.
    return state if state.get("version") == VERSION else {}


def record(db, previous, quote, targets, fee, paused):
    now, fx, books, rates = quote
    day = now // market.DAY * market.DAY
    since = previous.get("ts", now)
    if previous and now <= since:
        raise ValueError("Non-increasing clock")
    state = dict(ts=now, fx=fx, fee=fee, paused=paused, version=VERSION,
                 signals={BTC: targets[BTC]} if targets else None)
    hour = now // 3600 * 3600
    # Retry late publications without permanently blocking on small historical holes.
    funding = dict(rates[BTC])
    missing = [h for h in range(since // 3600 * 3600, hour - 3600, 3600) if h not in funding]
    if len(missing) > 4:
        raise ValueError("BTC: excessive funding gap, manual review required")
    if missing:
        logging.warning("BTC: estimating missing funding at zero for %s", missing)
        funding.update(dict.fromkeys(missing, 0.))
    state["estimated_zero_hours"] = missing
    if hour in funding:
        state["rates"] = {"hour": hour, BTC: funding[hour]}
    old = previous.get("account", {})
    signal = targets[BTC] if targets and not paused else None
    account = mark(PAPER_EUR * fx, old, books[BTC], hourly_cost(funding, since, now), signal, day, fee)
    nav = account["equity"] / fx
    peak = max(old.get("peak", PAPER_EUR), nav)
    account.update(initial=PAPER_EUR, nav=nav, peak=peak, dd=nav / peak - 1,
                   worst=min(old.get("worst", 0), nav / peak - 1),
                   funding_total=old.get("funding_total", 0) + account["funding"] / fx,
                   funding_since=old.get("funding_since", since),
                   estimated=old.get("estimated", False) or bool(missing))
    state["account"] = account
    with db.transaction():
        if since < day:
            db.execute("INSERT INTO closes VALUES(%s,%s,%s)",
                       (since // market.DAY * market.DAY, since, encode({VERSION: old["nav"]})))
        if account["reason"] not in ("monitor", "insolvent"):
            # A stop or take may follow the daily rebalance on the same UTC day.
            event = {k: account[k] for k in ("before", "lots", "fill", "reason")}
            event.update(commission=account["commission"] / fx, spread=account["spread"] / fx)
            db.execute("INSERT INTO paper_events VALUES(%s,%s)", (now, encode(event)))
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
    print(f"PAPER | {VERSION} |", utc(ts), "PAUSED" if state["paused"] else "MONITORING")
    print("Next UTC boundary:", utc((ts // market.DAY + 1) * market.DAY))
    closes = [json.loads(row[0]) for row in db.execute("SELECT payload FROM closes ORDER BY day")]
    a = state["account"]
    points = [a["initial"]] + [c[VERSION] for c in closes if VERSION in c]
    peak, worst = points[0], 0.
    for value in points:
        peak = max(peak, value)
        worst = min(worst, value / peak - 1)
    recent = points[-59:] + [a["nav"]]
    low, high = min(recent), max(recent)
    graph = "".join("▁▂▃▄▅▆▇█"[round(7 * (v-low) / (high-low or 1))] for v in recent)
    exposure = a["lots"] * STEPS[BTC] * a["mid"] / state["fx"]
    print(f"EUR {a['nav']:.2f} ({a['nav']/a['initial']-1:+.2%}) peak {a['peak']:.2f} "
          f"DD {a['dd']:.2%} worst {a['worst']:.2%} gross {abs(exposure):.2f} net {exposure:+.2f}")
    print(f"  Daily worst DD {worst:.2%} | closes + current {graph}")
    weight = exposure / a["nav"] if a["nav"] > 0 else float("nan")
    target = state["signals"][BTC]["target"] if state["signals"] else float("nan")
    print(f"  BTC: {a['lots']} lots | target {target:+.2%} actual {weight:+.2%} | {a['reason']}")
    return (0 <= time.time() - ts < 420 and state["signals"] is not None
            and not (error and error[0] >= ts)
            and not a["stopped"])
