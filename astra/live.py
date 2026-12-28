"""Kraken Futures execution, supervised or unattended. Never imported by the paper loop."""

import logging

import argparse
from contextlib import closing
from decimal import Decimal, ROUND_HALF_UP
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import uuid

from . import ASSETS, STEPS, broker, market, notify, telegram
from .broker import Blocked

# Emergency stop resting on Kraken, as a distance from the average entry price.
STOP = Decimal("0.20")
STOP_PREFIX = "astra-stop-"
TICKS = {"BTC": Decimal("1"), "ETH": Decimal("0.1")}
QUIET = ("No executable change at the contract step", "Already submitted today", "Stopped out today")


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
    entry = {}
    stops = [o for o in orders if str(o.get("cliOrdId", "")).startswith(STOP_PREFIX)
             and o.get("reduceOnly") is True and o["symbol"] in market.SYMBOL.values()]
    seen = set()
    for pos in positions:
        asset = next((a for a in ASSETS if market.SYMBOL[a] == pos["symbol"]), None)
        if not asset or asset in seen or pos["side"] not in ("long", "short"):
            raise Blocked("Unmanaged or ambiguous position; use a dedicated account")
        seen.add(asset)
        sizes[asset] = number(pos["size"]).copy_abs() * (1 if pos["side"] == "long" else -1)
        entry[asset] = number(pos["price"])
    # "orders" counts only orders that are not our own protective stops.
    return dict(margin=number(flex["availableMargin"]), equity=number(flex["marginEquity"]),
                maintenance=number(flex["maintenanceMargin"]), orders=len(orders)-len(stops),
                sizes=sizes, entry=entry, stops=stops)


def journal(path):
    # The Telegram poller answers commands from its own thread.
    db = sqlite3.connect(path, check_same_thread=False)
    db.executescript("""CREATE TABLE IF NOT EXISTS intents(
        day INTEGER, asset TEXT, client TEXT UNIQUE, plan TEXT, status TEXT,
        exchange_id TEXT, PRIMARY KEY(day,asset));
        CREATE TABLE IF NOT EXISTS events(ts INTEGER PRIMARY KEY, kind TEXT, message TEXT);
        CREATE TABLE IF NOT EXISTS stops(
        client TEXT PRIMARY KEY, asset TEXT, side TEXT, size TEXT, price TEXT, created TEXT,
        exchange_id TEXT, status TEXT, day INTEGER, intent TEXT, filled TEXT)""")
    return db


def expected_sizes(db):
    """Last filled intent per asset, plus any stop execution that followed it."""
    sizes, last = dict.fromkeys(ASSETS, Decimal(0)), dict.fromkeys(ASSETS, "")
    for asset, client, plan in db.execute(
            "SELECT asset,client,plan FROM intents WHERE status='filled' ORDER BY day"):
        sizes[asset], last[asset] = number(json.loads(plan)["after"]), client
    for asset, intent, filled in db.execute("SELECT asset,intent,filled FROM stops WHERE status='triggered'"):
        if intent == last[asset]:
            sizes[asset] += number(filled)
    return sizes, last


def reconcile(db, actual):
    if actual["orders"]:
        raise Blocked("Open orders on account; inspect Kraken before continuing")
    row = db.execute("SELECT client FROM intents WHERE status!='filled'").fetchone()
    if row:
        raise Blocked(f"Unresolved intent {row[0]}; inspect fills, never resubmit blindly")
    if expected_sizes(db)[0] != actual["sizes"]:
        raise Blocked("Position drift versus local journal; no automatic correction")


def settle_stops(db, actual):
    """Journal our stops that left the book: executed, or simply gone."""
    resting = {o["cliOrdId"] for o in actual["stops"]}
    with db:
        # The book can lag: a stop seen again is still ours to track.
        db.executemany("UPDATE stops SET status='open' WHERE client=? AND status='gone'",
                       [(client,) for client in resting])
    missing = [r for r in db.execute(
        "SELECT client,asset,side,size,price,created,exchange_id FROM stops WHERE status='open'").fetchall()
        if r[0] not in resting]
    if not missing:
        return
    fills = broker.futures("fills")["fills"]
    for client, asset, side, size, price, created, exchange_id in missing:
        expected, last = expected_sizes(db)
        level, sign = number(price), 1 if side == "buy" else -1
        # Kraken does not document whether a triggered stop keeps its IDs, so also
        # accept later fills on the same side at the stop price or beyond.
        mine = [f for f in fills if f["symbol"] == market.SYMBOL[asset] and f["side"] == side
                and (f.get("cliOrdId") == client or (exchange_id and f["order_id"] == exchange_id)
                     or (f["fillTime"] >= created
                         and (number(f["price"]) - level) * sign >= -level * Decimal(".01")))]
        filled = sum((number(f["size"]) for f in mine), Decimal(0)) * sign
        if filled and expected[asset] + filled == actual["sizes"][asset]:
            with db:
                db.execute("UPDATE stops SET status='triggered',day=?,intent=?,filled=? WHERE client=?",
                           (int(time.time()) // market.DAY, last[asset], str(filled), client))
            event(db, "stop", f"{asset} stop eseguito: {side} {abs(filled)} @ {mine[0]['price']}")
            notify.send(f"STOP LOSS ESEGUITO {asset}\n{side} {abs(filled)} @ {mine[0]['price']}\n"
                        "Nessun nuovo ordine su questo asset fino a domani (UTC).")
        elif expected[asset] == actual["sizes"][asset]:
            with db:
                db.execute("UPDATE stops SET status='gone' WHERE client=?", (client,))


def wanted_stop(asset, held, entry):
    """Closing side, full size and trigger price for the current position."""
    price = entry * (1 - STOP if held > 0 else 1 + STOP)
    price = (price / TICKS[asset]).quantize(Decimal(1), ROUND_HALF_UP) * TICKS[asset]
    return "sell" if held > 0 else "buy", abs(held), price


def protects(order, asset, side, size, price):
    # Kraken's average entry can move slightly: only replace a stop that is 1% off.
    return (order["symbol"] == market.SYMBOL[asset] and order["side"] == side
            and order["orderType"] in ("stop", "stp") and number(order["unfilledSize"]) == size
            and abs(number(order["stopPrice"]) - price) <= price * Decimal(".01"))


def protect(db):
    """Keep exactly one reduce-only stop on Kraken per open position.

    Independent of signals, pauses and journal drift. The replacement is placed
    before the old stop is cancelled; reduce-only makes the overlap harmless.
    """
    actual = account()
    settle_stops(db, actual)
    for asset in ASSETS:
        held = actual["sizes"][asset]
        stops = [o for o in actual["stops"] if o["symbol"] == market.SYMBOL[asset]]
        keep = None
        if held:
            want = wanted_stop(asset, held, actual["entry"][asset])
            keep = next((o["cliOrdId"] for o in stops if protects(o, asset, *want)), None)
            if not keep:
                keep = place_stop(db, asset, *want)
        for order in stops:
            if order["cliOrdId"] != keep:
                status = broker.futures("cancelorder", order_id=order["order_id"])["cancelStatus"]["status"]
                if status == "cancelled":
                    with db:
                        db.execute("UPDATE stops SET status='cancelled' WHERE client=?", (order["cliOrdId"],))


def place_stop(db, asset, side, size, price):
    client = f"{STOP_PREFIX}{asset}-{time.time_ns()}"
    # An ambiguous reply is safe: the next cycle finds the stop on the book or adds one.
    with db:
        db.execute("INSERT INTO stops VALUES(?,?,?,?,?,?,NULL,'open',NULL,NULL,NULL)",
                   (client, asset, side, str(size), str(price),
                    time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())))
    # No limitPrice: market on trigger, so a gap cannot leave the stop unfilled.
    reply = broker.futures("sendorder", orderType="stp", symbol=market.SYMBOL[asset], side=side,
                           size=str(size), stopPrice=str(price), triggerSignal="mark",
                           reduceOnly="true", cliOrdId=client)["sendStatus"]
    with db:
        db.execute("UPDATE stops SET exchange_id=? WHERE client=?", (reply.get("order_id"), client))
    if reply.get("status") != "placed" or not any(o["cliOrdId"] == client for o in account()["stops"]):
        raise Blocked(f"{asset} stop not confirmed ({reply.get('status')}); position may be unprotected")
    logging.warning("%s: STOP %s %s @ %s", asset, side, size, price)
    event(db, "stop", f"{asset} stop attivo: {side} {size} @ {price}")
    notify.send(f"STOP LOSS ATTIVO su Kraken\n{asset} {side} {size} @ {price}")
    return client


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
    lots = (budget * target / mid - held) / step
    # Nearest contract step; round toward zero if that would breach the asset budget.
    delta = int(lots.quantize(Decimal(1), ROUND_HALF_UP)) * step
    if abs(held + delta) * number(book["ask"]) > budget:
        delta = int(lots) * step
    # Operator's choice: always hold at least one step in the signal's direction,
    # even when Dynamic asks for less than half of one.
    if target and held + delta == 0 and step * number(book["ask"]) <= budget:
        delta = step.copy_sign(target) - held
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
    if paused(directory):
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
    if db.execute("SELECT 1 FROM stops WHERE status='triggered' AND day=? AND asset=?",
                  (ts // market.DAY, asset)).fetchone():
        raise Blocked("Stopped out today")
    return plan(asset, sample, actual, books)


def paused(directory):
    return (directory / "PAUSE").exists() or (Path("live-state") / "PAUSE").exists()


def report(db, directory, actual, command):
    """Answer a Telegram command with a plain-language snapshot."""
    def log(kind, n=10):
        return "\n".join(f"{time.strftime('%d/%m %H:%M', time.gmtime(ts))} UTC {m}"
                         for ts, k, m in db.execute(
            "SELECT ts,kind,message FROM events WHERE kind=? ORDER BY ts DESC LIMIT ?", (kind, n)))
    if command in ("/start", "/help", "/aiuto"):
        return ("/status  conto e posizioni reali\n/segnali  cosa dice Dynamic ora\n"
                "/ordini  ultimi ordini reali\n/errori  ultimi errori e salti\n"
                "/paper  andamento simulato\n/pausa  blocca nuovi ordini\n/riprendi  sblocca\n"
                "/help  questo elenco")
    if command == "/status":
        p = ", ".join(f"{s} {a:+}" for s, a in actual["sizes"].items())
        stops = ", ".join(f"{o['symbol']} {o['side']} {o['unfilledSize']} @ {o['stopPrice']}"
                          for o in actual.get("stops", [])) or "nessuno"
        return (f"*Conto Kraken Futures*\nMargine libero: {actual['margin']:.2f} USD\n"
                f"Patrimonio: {actual['equity']:.2f} USD\nManutenzione: {actual['maintenance']:.2f} USD\n"
                f"Ordini aperti: {actual['orders']}\nPosizioni: {p}\nStop loss: {stops}\n"
                f"Stato: {'IN PAUSA' if paused(directory) else 'ATTIVO'}")
    if command == "/segnali":
        ts, sample, _, books = snapshot_for_review(db, directory)
        age = int(time.time()) - sample["ts"]
        lines = [f"Segnali di oggi (aggiornati {age}s fa, cambio {sample['fx']:.4f}):"]
        for s in ASSETS:
            t = sample["signals"][s]
            mid = (books[s]["bid"] + books[s]["ask"]) / 2
            lines.append(f"{s}: target {t['target']:+.1%} | A {t['a']:+.2f} B {t['b']:+.2f} P {t['p']:+.2f} "
                         f"| mom {t['mom']:+.2f} vol {t['vol']:.2f} | boost {'sì' if t['boost'] else 'no'} "
                         f"| prezzo {mid:.1f}")
        return "\n".join(lines)
    if command == "/ordini":
        rows = db.execute("SELECT day,asset,plan,status,client FROM intents ORDER BY day DESC,asset LIMIT 10").fetchall()
        if not rows:
            return "Nessun ordine reale inviato da Astra finora."
        return "\n".join(f"{time.strftime('%d/%m/%Y', time.gmtime(day * market.DAY))} UTC {a} {json.loads(pl)['side']} "
                         f"{json.loads(pl)['size']} @ {json.loads(pl)['limit']} → pos {json.loads(pl)['after']} [{st}]"
                         for day, a, pl, st, _ in rows)
    if command == "/errori":
        return log("error", 15) or "Nessun errore registrato."
    if command == "/paper":
        ts, sample, _, _ = snapshot_for_review(db, directory)
        out = [f"Simulazione (ultimo campione {int(time.time())-sample['ts']}s fa):"]
        for name, a in sample["accounts"].items():
            out.append(f"{name}: {a['nav']:.2f} EUR ({a['nav']/a.get('initial', 100 if name != 'shadow' else 10.3)-1:+.2%}) "
                       f"DD {a['dd']:.2%} | " + ", ".join(f"{s} {a[s]['lots']}" for s in ASSETS))
        return "\n".join(out)
    if command == "/pausa":
        Path("live-state/PAUSE").touch()
        return "Pausa attiva dal prossimo ciclo. Le posizioni restano aperte."
    if command == "/riprendi":
        Path("live-state/PAUSE").unlink(missing_ok=True)
        return "Ripreso. Nuovi ordini possibili dal prossimo ciclo."
    return None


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
    now = int(time.time())
    if paused(directory) or not 0 <= now-ts <= 10 or now // market.DAY != day:
        raise Blocked("Paused or stale before submission; no order sent")
    # Commit before the exchange mutation. Any ambiguous outcome locks further activity.
    # No cancel-after timer: a FOK never rests, and the timer would cancel our stops.
    with db:
        db.execute("INSERT INTO intents VALUES(?,?,?,?,?,NULL)",
                   (day, asset, client, json.dumps(order), "pending"))
    response = broker.futures("sendorder", **fields)["sendStatus"]
    with db:
        db.execute("UPDATE intents SET exchange_id=? WHERE client=?", (response.get("order_id"), client))
    actual = account()
    # Kraken reports a filled FOK as "placed" with EXECUTION events covering its size.
    filled = sum(number(e["amount"]) for e in response.get("orderEvents") or [] if e.get("type") == "EXECUTION")
    if ((response.get("status") != "executed"
         and not (response.get("status") == "placed" and filled == number(order["size"])))
            or not response.get("order_id")
            or actual["orders"] or actual["sizes"][asset] != number(order["after"])):
        raise Blocked("Execution not confirmed; inspect pending journal and Kraken fills")
    with db:
        db.execute("UPDATE intents SET status='filled' WHERE client=?", (client,))
    reconcile(db, actual)
    print("Confirmed", client, "available margin USD", actual["margin"])


def event(db, kind, message):
    with db:
        # ts is the primary key: nudge events that share a second.
        db.execute("INSERT INTO events SELECT max(?, coalesce(max(ts)+1, 0)),?,? FROM events",
                   (int(time.time()), kind, str(message)[:500]))


def tick(db, directory):
    """One unattended pass: at most one order per UTC day and asset."""
    ts, sample, actual, books = snapshot_for_review(db, directory)
    for asset in ASSETS:
        ts, sample, actual, books = snapshot_for_review(db, directory)
        try:
            order = plan_for_day(db, ts, asset, sample, actual, books)
        except Blocked as exc:
            logging.info("%s: no order (%s)", asset, exc)
            if str(exc) not in QUIET:
                event(db, "skip", f"{asset}: {exc}")
                notify.send(f"_{asset} saltato_\n{exc}")
            continue
        submit(db, directory, ts, order)
        logging.warning("%s: EXECUTED %s", asset, json.dumps(order))
        event(db, "order", f"{asset} {order['side']} {order['size']} @ {order['limit']} -> {order['after']}")
        notify.send(f"_ORDINE ESEGUITO_ {asset}\n{order['side']} {order['size']} @ {order['limit']} "
                    f"({order['reduce_only'] and 'riduzione' or 'apertura'})\n"
                    f"Posizione: {order['before']} → {order['after']}\n"
                    f"Margine libero: {account()['margin']:.2f} USD")


def cycle(db, directory):
    # Stops run first and last, even when signals are stale, trading is paused or an order fails.
    for step in (lambda: protect(db), lambda: tick(db, directory), lambda: protect(db)):
        try:
            step()
        except (Blocked, OSError, sqlite3.Error, KeyError, TypeError,
                ArithmeticError, ValueError) as exc:
            reason = exc if isinstance(exc, Blocked) else type(exc).__name__
            logging.exception("Live step failed: %s", exc)
            event(db, "error", reason)
            notify.send(f"_ATTENZIONE_ ciclo live con errori\n{reason}")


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
        # The daemon reconciles inside each cycle, after journaling stops hit while it was down.
        if args.command != "run":
            reconcile(db, actual)
        if args.command == "status":
            return
        if args.command == "run":
            logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
            notify.send(f"{notify.NAME} avviato in _LIVE_ automatico\nMargine: {actual['margin']:.2f} USD\nScrivi /help per i comandi.")
            telegram.start(lambda c: report(db, directory, account(), c))
            while True:
                cycle(db, directory)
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
        print(f"A reduce-only stop {STOP:.0%} from entry follows. It does not guarantee the exit price.")
        prompt = f"CONFIRM {order['side']} {order['size']} {order['symbol']} {order['limit']}"
        if input(f"Type {prompt} to approve both actions: ") != prompt:
            raise Blocked("Not confirmed")
        fresh, updated = prepare(db, directory, args.asset)
        if updated != order or not 0 <= fresh-ts <= 60 or fresh // market.DAY != ts // market.DAY:
            raise Blocked("Changed or expired proposal; review again")
        try:
            submit(db, directory, fresh, updated)
        finally:
            protect(db)


if __name__ == "__main__":
    try:
        main()
    except (Blocked, OSError, sqlite3.Error, KeyError, TypeError, ArithmeticError, ValueError) as exc:
        sys.exit(f"STOP: {exc if isinstance(exc, Blocked) else type(exc).__name__}. Check journal before retrying.")
