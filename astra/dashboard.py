"""Read-only paper monitor. No imports from the execution service."""

import json
import logging
import math
import os
import time
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.request import Request, urlopen

import psycopg

from . import BTC, STEPS, VERSION, store

# Hosts allowed to serve the page; a reverse proxy forwards the public hostname.
HOSTS = tuple(h.strip() for h in os.getenv("DASHBOARD_HOSTS", "127.0.0.1,localhost").split(",") if h.strip())
PAGE = Path(__file__).with_name("dashboard.html").read_bytes()
DAY = 86400


def report(db, period, page):
    """One consistent, read-only snapshot."""
    db.read_only = True
    db.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    with db.transaction():
        row = db.execute("SELECT payload FROM samples ORDER BY ts DESC LIMIT 1").fetchone()
        error = db.execute("SELECT ts,message FROM errors ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            return {"error": error}
        state = json.loads(row[0])
        if state.get("version") != VERSION:
            return {"error": error}
        now = state["ts"]
        start = now - period * DAY if period else 0
        account = state["account"]
        if period == 1:
            points = list(db.execute(
                "SELECT ts,(payload::json->'account'->>'nav')::float8 FROM samples "
                "WHERE ts>=%s AND payload::json->>'version'=%s ORDER BY ts", (start, VERSION)))
        else:
            points = [(ts, nav) for ts, payload in db.execute(
                "SELECT ts,payload FROM closes WHERE ts>=%s ORDER BY ts", (start,))
                if (nav := json.loads(payload).get(VERSION)) is not None]
            points.append((now, account["nav"]))
        decisions = db.execute(
            "SELECT ts,payload FROM paper_events ORDER BY ts DESC LIMIT 21 OFFSET %s",
            (page * 20,)).fetchall()
        totals = db.execute("""
            SELECT sum((payload::json->>'commission')::float8),sum((payload::json->>'spread')::float8)
            FROM paper_events""").fetchone()
        return dict(ts=now, paused=state["paused"], fx=state["fx"], step=STEPS[BTC],
                    initial=account["initial"], version=VERSION,
                    error=error if error and error[0] >= now else None,
                    account=account, signals=state["signals"], points=points,
                    commission=totals[0] or 0, spread=totals[1] or 0,
                    funding=account["funding_total"], funding_since=account["funding_since"],
                    estimated=account["estimated"],
                    more=len(decisions) > 20,
                    decisions=[[ts, json.loads(value)] for ts, value in decisions[:20]])


_cache = {}
_lock = Lock()


def benchmarks():
    """Optional public EUR closes. Do not send portfolio data to the provider."""
    with _lock:
        now = time.time()
        if _cache.get("expires", 0) > now:
            return _cache["series"]
        series = {}
        for label, ticker in (("BTC", "BTC-EUR"), ("VWCE", "VWCE.DE")):
            try:
                url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=1y"
                with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=6) as response:
                    data = json.load(response)["chart"]["result"][0]
                if data["meta"]["currency"] != "EUR":
                    raise ValueError("Non-EUR benchmark")
                prices = data["indicators"]["quote"][0]["close"]
                series[label] = {datetime.fromtimestamp(ts, timezone.utc).date().isoformat(): price
                                 for ts, price in zip(data["timestamp"], prices)
                                 if price and math.isfinite(price) and price > 0 and ts // DAY < now // DAY}
            except Exception:
                logging.exception("Benchmark unavailable: %s", label)
        _cache.update(series=series, expires=now + 1800)
        return series


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            return self.reply(b"ok", "text/plain")
        if self.headers.get("Host", "").split(":")[0] not in HOSTS:
            return self.send_error(403)
        try:
            if self.path == "/":
                return self.reply(PAGE, "text/html")
            if self.path == "/benchmarks":
                return self.reply(json.dumps(benchmarks()).encode())
            parts = self.path.split("/")
            if len(parts) == 4 and parts[1] == "report":
                period, page = map(int, parts[2:])
                if period in (1, 7, 30, 365, 0) and 0 <= page <= 100000:
                    with closing(store.connect(create=False)) as db:
                        body = json.dumps(report(db, period, page)).encode()
                    return self.reply(body)
        except ValueError:
            return self.send_error(400)
        except psycopg.Error:
            logging.exception("Journal unavailable")
            return self.send_error(503)
        self.send_error(404)

    def reply(self, body, mime="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; "
                         "script-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    address = (os.getenv("DASHBOARD_BIND", "127.0.0.1"), int(os.getenv("PORT", "8787")))
    with ThreadingHTTPServer(address, Handler) as server:
        print("Astra paper dashboard:", server.server_address, flush=True)
        server.serve_forever()
