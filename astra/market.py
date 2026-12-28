"""Public, read-only quotes. No exchange client or credentials."""

import json
import math
import time
from urllib.request import Request, urlopen

import pandas as pd

from . import BTC, STEPS

FUTURES = "https://futures.kraken.com/derivatives/api/v3/"
SYMBOL = {"BTC": "PF_XBTUSD", "ETH": "PF_ETHUSD"}
DAY = 86400


def get(url):
    request = Request(url, headers={"User-Agent": "astra-quant/1.0"})
    with urlopen(request, timeout=15) as response:
        return json.load(response)


def candles(asset, start, end):
    url = f"https://api.exchange.coinbase.com/products/{asset}-USD/candles"
    while start < end:
        stop = min(end, start + 250 * DAY)
        bounds = f"start={pd.Timestamp(start, unit='s').isoformat()}Z&end={pd.Timestamp(stop, unit='s').isoformat()}Z"
        rows = get(f"{url}?granularity=86400&{bounds}")
        yield from (row for row in rows if start <= row[0] < stop)
        start = stop


def validate_book(bid, ask):
    if not (0 < bid <= ask <= bid * 1.002 and math.isfinite(ask)):
        raise ValueError("Invalid quote or spread above 20 bps")


def snapshot(since, cached=None, assets=(BTC,)):
    instruments = {x["symbol"]: x for x in get(FUTURES + "instruments")["instruments"]}
    hour = int(time.time()) // 3600 * 3600
    rates = {}
    for asset in assets:
        symbol = SYMBOL[asset]
        spec = instruments[symbol]
        if (not spec["tradeable"] or spec["suspended"] or spec["postOnly"]
                or spec["contractSize"] != 1 or spec["type"] != "flexible_futures"
                or 10 ** -spec["contractValueTradePrecision"] != STEPS[asset]):
            raise ValueError(f"Unexpected contract: {symbol}")
        rates[asset] = {}
        if cached and cached["hour"] == hour and since is not None and since >= hour:
            rates[asset][hour] = cached[asset]
        elif since is not None:
            data = get(FUTURES + "historical-funding-rates?symbol=" + symbol)
            for row in data["rates"]:
                ts = int(pd.Timestamp(row["timestamp"]).timestamp())
                if ts >= since // 3600 * 3600:
                    rates[asset][ts] = float(row["fundingRate"])
    start = time.time()
    fx = next(iter(get("https://api.kraken.com/0/public/Ticker?pair=EURUSD")["result"].values()))
    bid, ask = float(fx["b"][0]), float(fx["a"][0])
    validate_book(bid, ask)
    tickers = get(FUTURES + "tickers")
    now = int(time.time())
    if now - start > 20 or abs(pd.Timestamp(tickers["serverTime"]).timestamp() - now) > 30:
        raise ValueError("Stale snapshot")
    books = {}
    for asset in assets:
        symbol = SYMBOL[asset]
        tick = next(x for x in tickers["tickers"] if x["symbol"] == symbol)
        validate_book(tick["bid"], tick["ask"])
        if tick["suspended"] or tick["postOnly"]:
            raise ValueError(f"Unavailable: {symbol}")
        books[asset] = {k: tick[k] for k in ("bid", "ask", "bidSize", "askSize", "lastTime")}
    return now, (ask + bid) / 2, books, rates
