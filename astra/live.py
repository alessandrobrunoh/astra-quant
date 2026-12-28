"""Kraken Futures execution, supervised or unattended. Never imported by the paper loop."""

import logging

import argparse
from contextlib import closing
from decimal import Decimal
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import uuid

from . import ASSETS, STEPS, broker, market, notify
from .broker import Blocked


def number(value):
    n = Decimal(str(value))
    if not n.is_finite():
        raise Blocked("Non-finite market or account data")
    return n


def account():
    # Serialize authenticated requests to avoid racing Kraken nonces.
    flex = broker.futures("accounts")["accounts"]["flex"]
    positions = broker.futures("openpositions")["openPositions"]
    orders = broker.futures("openorders")["openOrders"]
    if not isinstance(orders, list) or not isinstance(positions, list):
        raise Blocked("Missing positions or order data")
    sizes = dict.fromkeys(ASSETS, Decimal(0))
    seen = set()
    for pos in positions:
        asset = next((a for a in ASSETS if market.SYMBOL[a] == pos["symbol"]), None)
        if not asset or asset in seen or pos["side"] not in ("long", "short"):
            raise Blocked("Unmanaged or ambiguous position; use a dedicated account")
        seen.add(asset)
        sizes[asset] = number(pos["size"]).copy_abs() * (1 if pos["side"] == "long" else -1)
    return dict(margin=number(flex["availableMargin"]), equity=number(flex["marginEquity"]),
                maintenance=number(flex["maintenanceMargin"]), orders=len(orders), sizes=sizes)


def journal(path):
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS intents(
        day INTEGER, asset TEXT, client TEXT UNIQUE, plan TEXT, status TEXT,
        exchange_id TEXT, PRIMARY KEY(day,asset))""")
    return db


def reconcile(db, actual):
    if actual["orders"]:
        raise Blocked("Open orders on account; inspect Kraken before continuing")
    expected = dict.fromkeys(ASSETS, Decimal(0))
    for asset, client, plan, status in db.execute(
            "SELECT asset,client,plan,status FROM intents ORDER BY day"):
        if status != "filled":
            raise Blocked(f"Unresolved intent {client}; inspect fills, never resubmit blindly")
        expected[asset] = number(json.loads(plan)["after"])
    if expected != actual["sizes"]:
        raise Blocked("Position drift versus local journal; no automatic correction")


def verified_sample(path, now):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT payload FROM samples ORDER BY ts DESC LIMIT 1").fetchone()
        if not row:
            raise Blocked("No paper samples")
        sample = json.loads(row[0])
        if (sample["paused"] or not sample["signals"] or not 0 <= now - sample["ts"] <= 300
                or sample["ts"] // market.DAY != now // market.DAY
                or sample["version"] != "dynamic-1"):
            raise Blocked("Stale, paused or invalid Dynamic signals")
        if db.execute("SELECT 1 FROM errors WHERE ts>=?", (sample["ts"],)).fetchone():
            raise Blocked("Unresolved worker error")
    return sample


def plan(asset, sample, actual, books):
    """Track actual quantities, never copy a simulated order or use buying power."""
    shadow = sample["accounts"]["shadow"]
    if any(shadow[s]["stopped"] for s in ASSETS):
        raise Blocked("Shadow ledger stopped")
    book = books[asset]
    mid = (number(book["ask"]) + number(book["bid"])) / 2
    held = actual["sizes"][asset]
    step = number(STEPS[asset])
    target = number(sample["signals"][asset]["target"])
    if abs(target) > 1 or held % step:
        raise Blocked("Invalid target or position precision")
    # Free margin falls as positions open; don't use it as the equity base.
    # It independently gates any increase, without using leveraged buying power.
    equity = max(Decimal(0), number(actual["equity"]))
    budget = equity / 2
    delta = int((budget * target / mid - held) / step) * step
    if held * delta < 0:
        # A reversal must first flatten. Never open the opposite side in the same decision.
        delta = max(-abs(held), min(abs(held), delta))
    if not delta:
        raise Blocked("No executable change at the contract step")
    after = held + delta
    reducing = abs(after) < abs(held)
    side = "ask" if delta > 0 else "bid"
    price = number(book[side])
    if abs(delta) > number(book[side+"Size"]):
        raise Blocked("Insufficient displayed size")
    gross = sum(abs(after if s == asset else actual["sizes"][s]) * number(books[s]["ask"])
                for s in ASSETS)
    if not reducing and (gross > equity
                         or abs(after) * number(book["ask"]) > budget
                         or actual["margin"] < abs(delta)*price*Decimal("1.001")
                         or actual["maintenance"] >= actual["equity"] * Decimal(".7")):
        raise Blocked("Margin, maintenance or gross exposure limit")
    return dict(asset=asset, symbol=market.SYMBOL[asset], side="buy" if delta > 0 else "sell",
                size=str(abs(delta)), limit=str(price), before=str(held), after=str(after),
                reduce_only=reducing, gross_usd=str(gross), target=str(target))


def snapshot_for_review(db, directory):
    if (directory / "PAUSE").exists():
        raise Blocked("Paused")
    actual = account()
    reconcile(db, actual)
    ts, _, books, _ = market.snapshot(None)
    sample = verified_sample(directory / "paper.sqlite", ts)
    return ts, sample, actual, books


def plan_for_day(db, ts, asset, sample, actual, books):
    if db.execute("SELECT 1 FROM intents WHERE day=? AND asset=?",
                  (ts // market.DAY, asset)).fetchone():
        raise Blocked("Already submitted today")
    return plan(asset, sample, actual, books)


def prepare(db, directory, asset):
    ts, sample, actual, books = snapshot_for_review(db, directory)
    return ts, plan_for_day(db, ts, asset, sample, actual, books)


def recover(db, actual):
    """Resolve only a complete, uniquely identified fill. Never retry a submission."""
    rows = db.execute("SELECT client,exchange_id,plan FROM intents WHERE status='pending'").fetchall()
    if len(rows) != 1 or actual["orders"]:
        raise Blocked("Recovery needs one pending intent and no resting orders")
    client, exchange_id, raw = rows[0]
    order = json.loads(raw)
    if not exchange_id:
        raise Blocked("No exchange ID recorded; manual audit of client ID " + client + " required")
    fills = [f for f in broker.futures("fills")["fills"] if f["order_id"] == exchange_id]
    if (not fills or any(f["symbol"] != order["symbol"] or f["side"] != order["side"]
                         or number(f["size"]) <= 0 for f in fills)
            or sum(number(f["size"]) for f in fills) != number(order["size"])):
        raise Blocked("No exact fill match; manual review required")
    with db:
        db.execute("UPDATE intents SET status='filled' WHERE client=?", (client,))
        reconcile(db, actual)
    print("Reconciled", client)


def submit(db, directory, ts, order):
    day, asset = ts // market.DAY, order["asset"]
    client = str(uuid.uuid5(uuid.NAMESPACE_URL, f"astra-dynamic:{day}:{asset}"))
    fields = dict(orderType="fok", symbol=order["symbol"], side=order["side"],
                  size=order["size"], limitPrice=order["limit"], cliOrdId=client)
    if order["reduce_only"]:
        fields["reduceOnly"] = "true"
    # Commit before the first exchange mutation. Any ambiguous outcome locks further activity.
    with db:
        db.execute("INSERT INTO intents VALUES(?,?,?,?,?,NULL)",
                   (day, asset, client, json.dumps(order), "pending"))
    timer = broker.futures("cancelallordersafter", timeout=60)
    if not timer.get("status", {}).get("triggerTime"):
        raise Blocked("Cancellation timer not acknowledged; no order sent")
    now = int(time.time())
    if (directory / "PAUSE").exists() or not 0 <= now-ts <= 10 or now // market.DAY != day:
        raise Blocked("Paused or stale before submission; inspect pending journal")
    response = broker.futures("sendorder", **fields)["sendStatus"]
    with db:
        db.execute("UPDATE intents SET exchange_id=? WHERE client=?", (response.get("order_id"), client))
    actual = account()
    if (response.get("status") != "executed" or not response.get("order_id")
            or actual["orders"] or actual["sizes"][asset] != number(order["after"])):
        raise Blocked("Execution not confirmed; inspect pending journal and Kraken fills")
    with db:
        db.execute("UPDATE intents SET status='filled' WHERE client=?", (client,))
    reconcile(db, actual)
    print("Confirmed", client, "available margin USD", actual["margin"])


def tick(db, directory):
    """One unattended pass: at most one order per UTC day and asset."""
    ts, sample, actual, books = snapshot_for_review(db, directory)
    for asset in ASSETS:
        ts, sample, actual, books = snapshot_for_review(db, directory)
        try:
            order = plan_for_day(db, ts, asset, sample, actual, books)
        except Blocked as exc:
            logging.info("%s: no order (%s)", asset, exc)
            continue
        submit(db, directory, ts, order)
        logging.warning("%s: EXECUTED %s", asset, json.dumps(order))
        notify.send(f"_ORDINE ESEGUITO_ {asset}\n{order['side']} {order['size']} @ {order['limit']} "
                    f"({order['reduce_only'] and 'riduzione' or 'apertura'})\n"
                    f"Posizione: {order['before']} → {order['after']}\n"
                    f"Margine libero: {account()['margin']:.2f} USD")


def main():
    parser = argparse.ArgumentParser(description="Kraken Futures · supervised or unattended execution")
    parser.add_argument("command", choices=["status", "check", "review", "recover", "run"])
    parser.add_argument("--asset", choices=ASSETS)
    args = parser.parse_args()
    directory = Path(os.getenv("ASTRA_DATA", "data"))
    if not (directory / "paper.sqlite").is_file():
        raise Blocked("Start the paper worker first")
    # Never mount the live audit trail in the worker or dashboard.
    private = Path("live-state")
    private.mkdir(mode=0o700, exist_ok=True)
    with (private / "live.lock").open("a") as lock, closing(journal(private / "live.sqlite")) as db:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        actual = account()
        print("Kraken production · USD", actual)
        if args.command == "recover":
            recover(db, actual)
            return
        reconcile(db, actual)
        if args.command == "status":
            return
        if args.command == "run":
            logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
            notify.send(f"{notify.NAME} avviato in _LIVE_ automatico\nMargine: {actual['margin']:.2f} USD")
            while True:
                try:
                    tick(db, directory)
                except (Blocked, OSError, sqlite3.Error, KeyError, TypeError,
                        ArithmeticError, ValueError) as exc:
                    logging.exception("Live cycle skipped: %s", exc)
                    notify.send(f"_ATTENZIONE_ ciclo live saltato\n{exc if isinstance(exc, Blocked) else type(exc).__name__}")
                time.sleep(120)
        if args.command == "check":
            ts, sample, actual, books = snapshot_for_review(db, directory)
            for asset in ASSETS:
                try:
                    order = plan_for_day(db, ts, asset, sample, actual, books)
                except Blocked as exc:
                    print(f"{asset}: no eligible order ({exc})")
                else:
                    print(f"{asset}: eligible for manual review", json.dumps(order))
            return
        if not args.asset or not sys.stdin.isatty():
            raise Blocked("Interactive terminal and --asset required")
        ts, order = prepare(db, directory, args.asset)
        print("REAL FUTURES · FOK", json.dumps(order, indent=2))
        print("Account-wide cancel-after 60s. This does not close positions or cap losses.")
        prompt = f"CONFIRM {order['side']} {order['size']} {order['symbol']} {order['limit']}"
        if input(f"Type {prompt} to approve both actions: ") != prompt:
            raise Blocked("Not confirmed")
        fresh, updated = prepare(db, directory, args.asset)
        if updated != order or not 0 <= fresh-ts <= 60 or fresh // market.DAY != ts // market.DAY:
            raise Blocked("Changed or expired proposal; review again")
        submit(db, directory, fresh, updated)


if __name__ == "__main__":
    try:
        main()
    except (Blocked, OSError, sqlite3.Error, KeyError, TypeError, ArithmeticError, ValueError) as exc:
        sys.exit(f"STOP: {exc if isinstance(exc, Blocked) else type(exc).__name__}. Check journal before retrying.")
