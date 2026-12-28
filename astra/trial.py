"""Paper-only trial: V10 exits against the V11 trailing stop, BTC only, same signal and prices.

It keeps its own journal and never touches paper.sqlite, so it cannot affect the
signals that live trading reads. Nothing here can reach an exchange account.
"""

import json
import math
import sqlite3
import time
from contextlib import closing

from . import STEPS, market
from .accounting import hourly_cost

FILE = "trial.sqlite"
ASSET = "BTC"
CAPITAL_EUR = 500
# Same exits as astra/live.py: multiples of the 20-day daily volatility.
STOP_SIGMAS, TAKE_SIGMAS = 4, 6
STOP_MIN, STOP_MAX, TAKE_MAX = .05, .12, .5
RULES = ("v10", "v11")
REASONS = {"signal": "segnale", "stop": "stop loss", "take": "take profit"}


def connect(path):
    db = sqlite3.connect(path, timeout=15)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT);
        CREATE TABLE IF NOT EXISTS closes(day INTEGER PRIMARY KEY, payload TEXT);
        CREATE TABLE IF NOT EXISTS trades(ts INTEGER, rule TEXT, reason TEXT,
            before INTEGER, after INTEGER, price REAL, equity REAL);
    """)
    return db


def change(equity, target, mid, ask, step, held):
    """Contracts to trade, sized like astra/live.py: nearest step, at least one."""
    want = equity * target / mid / step - held
    delta = int(math.copysign(math.floor(abs(want) + .5), want))
    if abs(held + delta) * step * ask > equity:
        delta = math.trunc(want)
    if target and held + delta == 0 and step * ask <= equity:
        delta = (1 if target > 0 else -1) - held
    if held * delta < 0:
        # A reversal only flattens; the other side opens on a later day.
        delta = max(-abs(held), min(abs(held), delta))
    return delta


def protect(rule, a, sigma):
    """Daily exit prices. The V11 stop follows the best price and never loosens."""
    side = 1 if a["lots"] > 0 else -1
    room = min(STOP_MAX, max(STOP_MIN, STOP_SIGMAS * sigma))
    if rule == "v10":
        a["stop"] = a["entry"] * (1 - side * room)
        a["take"] = a["entry"] * (1 + side * min(TAKE_MAX, TAKE_SIGMAS * sigma))
        return
    stop = a["best"] * (1 - side * room)
    a["stop"] = stop if a["stop"] is None else side * max(side * stop, side * a["stop"])


def advance(rule, a, book, funding_per_unit, signal, day, fee):
    """Mark one account, run its exits, then take at most one decision per UTC day."""
    a, trades, step = dict(a), [], STEPS[ASSET]
    mid = (book["ask"] + book["bid"]) / 2

    def trade(delta, reason):
        side = "ask" if delta > 0 else "bid"
        if abs(delta) * step > book[side + "Size"]:
            raise ValueError("Insufficient displayed size")
        price, before, after = book[side], a["lots"], a["lots"] + delta
        a["equity"] -= abs(delta) * step * (abs(price - mid) + price * fee)
        a["fees"] += abs(delta) * step * price * fee
        if abs(after) > abs(before):
            a["entry"] = (abs(before) * a["entry"] + abs(delta) * price) / abs(after)
        a["lots"] = after
        if not before:
            a["best"] = mid
        if not after:
            a.update(entry=0., best=0., stop=None, take=None)
        trades.append((rule, reason, before, after, price, a["equity"]))

    a["equity"] += a["lots"] * step * (mid - a["mid"] - funding_per_unit)
    a["mid"] = mid
    if a["equity"] <= 0:
        a["lots"] = 0
        a["insolvent"] = True
    if a["lots"]:
        side = 1 if a["lots"] > 0 else -1
        hit = ("stop" if a["stop"] is not None and side * mid <= side * a["stop"]
               else "take" if a["take"] is not None and side * mid >= side * a["take"] else None)
        if hit:
            trade(-a["lots"], hit)
            a["exits"] += 1
            a["decided"] = day  # like live, wait for the next UTC day
        else:
            a["best"] = side * max(side * a["best"], side * mid)
    if signal and a["decided"] != day and not a["insolvent"]:
        delta = change(a["equity"], signal["target"], mid, book["ask"], step, a["lots"])
        if delta:
            trade(delta, "signal")
        if a["lots"]:
            protect(rule, a, signal["sigma"])
        a["decided"] = day
    a["peak"] = max(a["peak"], a["equity"])
    a["worst"] = min(a["worst"], a["equity"] / a["peak"] - 1)
    return a, trades


def update(db, quote, targets, fee, paused):
    now, fx, books, rates = quote
    day, book = now // market.DAY, books[ASSET]
    row = db.execute("SELECT payload FROM state").fetchone()
    old = json.loads(row[0]) if row else None
    if old and now <= old["ts"]:
        raise ValueError("Non-increasing clock")
    if not old:
        capital = CAPITAL_EUR * fx
        old = {"ts": now, "started": now, "capital": capital, "accounts": {rule: dict(
            equity=capital, mid=(book["ask"] + book["bid"]) / 2, lots=0, entry=0., best=0., stop=None,
            take=None, decided=None, exits=0, fees=0., peak=capital, worst=0., insolvent=False)
            for rule in RULES}}
    # A missing funding hour counts as zero: it is the same for both rules.
    hours = {h: rates[ASSET].get(h, 0.) for h in range(old["ts"] // 3600 * 3600, now + 1, 3600)}
    funding = hourly_cost(hours, old["ts"], now)
    signal = targets[ASSET] if targets and not paused else None
    state, trades = {**old, "ts": now, "fx": fx, "accounts": {}}, []
    for rule in RULES:
        state["accounts"][rule], done = advance(rule, old["accounts"][rule], book, funding, signal, day, fee)
        trades += [(now, *t) for t in done]
    with db:
        if old["ts"] // market.DAY < day:
            db.execute("INSERT OR REPLACE INTO closes VALUES(?,?)", (
                old["ts"] // market.DAY, json.dumps({k: a["equity"] for k, a in old["accounts"].items()})))
        db.executemany("INSERT INTO trades VALUES(?,?,?,?,?,?,?)", trades)
        db.execute("INSERT OR REPLACE INTO state VALUES(1,?)", (json.dumps(state, allow_nan=False),))
    return state


def lines(directory, last=0):
    """Readable summary, plus the last simulated trades; empty before the first sample."""
    path = directory / FILE
    if not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT payload FROM state").fetchone()
            trades = db.execute("SELECT ts,rule,reason,before,after,price FROM trades ORDER BY rowid DESC LIMIT ?",
                                (last,)).fetchall()
    except sqlite3.Error:
        return ["Prova V11: diario non leggibile"]
    if not row:
        return []
    state = json.loads(row[0])
    days = (state["ts"] - state["started"]) / market.DAY
    out = [f"V10 / V11, solo BTC, simulazione da {state['capital']:.2f} USD, {days:.0f} giorni:"]
    for rule, a in state["accounts"].items():
        stop = f"{a['stop']:.0f}" if a["stop"] is not None else "-"
        out.append(f"{rule.upper()}: {a['equity']:.2f} USD ({a['equity'] / state['capital'] - 1:+.2%}) "
                   f"DD max {a['worst']:.2%} | {a['lots'] * STEPS[ASSET]:+.4f} BTC, stop {stop}, uscite {a['exits']}")
    if trades:
        out.append("Ultime operazioni simulate:")
    for ts, rule, reason, before, after, price in trades:
        out.append(f"{time.strftime('%d/%m %H:%M', time.gmtime(ts))} UTC {rule.upper()} {REASONS[reason]}: "
                   f"{before * STEPS[ASSET]:+.4f} → {after * STEPS[ASSET]:+.4f} BTC @ {price:.0f}")
    return out
