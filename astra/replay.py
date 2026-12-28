"""V10-final BTC replay. Reads data, never archived code."""

import json
import math
from zipfile import ZipFile

import pandas as pd

from . import ASSETS, BTC, PAPER_EUR, VERSION, market
from .accounting import mark
from .strategy import DAY, signals


def seed(archive, asset):
    for prefix, count in (("early", 7), ("", 10)):
        for i in range(count):
            for row in json.loads(archive.read(f"{prefix}{asset}{i}")):
                if (row[0] < 1640995200) == bool(prefix):
                    yield row


def history(path):
    with ZipFile(path) as archive:
        rows = {asset: list(seed(archive, asset)) for asset in ASSETS}
        btc = signals(rows, "2026-12-26")["BTC"]
        candles = pd.DataFrame(json.loads(archive.read("XBT.json"))["candles"])
        candles.index = pd.to_datetime(candles.time, unit="ms")
        rates = pd.DataFrame(json.loads(archive.read("fundBTC"))["rates"])
        rates.index = pd.to_datetime(rates.timestamp, utc=True).dt.tz_localize(None)
        fx = pd.read_csv(archive.open("fx.zip"), compression="zip", index_col=0, parse_dates=[0])

    # First full Kraken day through last closed reference day. No synthetic perpetual bars.
    dates = pd.date_range("2022-03-23", "2026-12-27")
    frame = candles[["open", "high", "low", "close"]].astype(float).reindex(dates)
    if not (frame.low.gt(0) & frame.open.between(frame.low, frame.high)
            & frame.close.between(frame.low, frame.high)).all():
        raise ValueError("Invalid or missing Kraken candle")
    frame["target"] = btc.target
    frame["sigma"] = btc.sigma
    frame["funding"] = rates.fundingRate.resample("D").sum().reindex(dates, fill_value=0)
    frame["hours"] = rates.fundingRate.resample("D").count().reindex(dates, fill_value=0)
    usd = fx.USD.sort_index()
    frame["fx"] = usd.reindex(dates, method="ffill")
    frame["prior_fx"] = usd.reindex(dates - DAY, method="ffill").values
    if not all(math.isfinite(x) for x in frame.values.flat):
        raise ValueError("Non-finite replay input")
    return frame


def hourly_history(days):
    """Split the archived days into public Kraken hours, keeping daily decisions."""
    start = int(days.index[0].timestamp())
    end = int((days.index[-1] + DAY).timestamp())
    candles = []
    for since in range(start, end, 2000 * 3600):
        until = min(end, since + 2000 * 3600)
        url = (f"https://futures.kraken.com/api/charts/v1/trade/{market.SYMBOL['BTC']}/1h"
               f"?from={since}&to={until}")
        candles.extend(row for row in market.get(url)["candles"] if since <= row["time"]/1000 < until)
    prices = pd.DataFrame(candles)
    prices.index = pd.to_datetime(prices.time, unit="ms")
    prices = prices.sort_index()[["open", "high", "low", "close"]].astype(float)
    if not prices.index.equals(pd.date_range(days.index[0], days.index[-1] + DAY, freq="h", inclusive="left")):
        raise ValueError("Missing or duplicate Kraken hour")
    if not (prices.low.gt(0) & prices.high.lt(math.inf) & prices.open.between(prices.low, prices.high)
            & prices.close.between(prices.low, prices.high)).all():
        raise ValueError("Invalid Kraken hour")
    return prices.join(days[["target", "sigma", "prior_fx", "fx"]], on=prices.index.normalize()).join(
        days.funding, how="left").fillna({"funding": 0.})


def replay_bar(account, bar, fee, slip):
    """Use only the previous day's signal; ambiguous bars hit stop first."""
    fills = 0
    day = int(bar.Index.normalize().timestamp())

    def observe(price, signal=None, funding=0.):
        nonlocal account, fills
        book = dict(bid=price * (1-slip), ask=price * (1+slip),
                    bidSize=math.inf, askSize=math.inf)
        account = mark(account["equity"], account, book, funding, signal, day, fee)
        fills += account.get("fill") is not None

    observe(bar.open, {"target": bar.target, "sigma": bar.sigma})
    if account["lots"]:
        # Charge a full day's funding on the post-open position.
        observe(bar.open, funding=bar.funding)
    if account["lots"]:
        long = account["lots"] > 0
        adverse, favourable = (bar.low, bar.high) if long else (bar.high, bar.low)
        stop, take = account["stop"], account["take"]
        stopped = adverse <= stop if long else adverse >= stop
        if stopped:
            observe(stop)
        elif take is not None and (favourable >= take if long else favourable <= take):
            observe(take)
    observe(bar.close)
    return account, fills


def simulate(frame, fee=.0005, slip=.0005):
    start = PAPER_EUR
    account = {"equity": start * frame.prior_fx.iloc[0]}
    peak, worst, fills = start, 0., 0
    for bar in frame.itertuples():
        account, count = replay_bar(account, bar, fee, slip)
        fills += count
        eur = account["equity"] / bar.fx
        peak = max(peak, eur)
        worst = min(worst, eur / peak - 1)
    return eur, worst, fills


def replay(path, hourly=False):
    all_days = history(path)
    print(f"{VERSION} {BTC} | fresh EUR {PAPER_EUR} | final EUR, return, bar-close DD, simulated fills")
    windows = (("2022-03-23", "2026-12-27"), ("2022-03-23", "2024-12-31"),
               ("2025-01-01", "2026-12-27"), ("2025-01-01", "2025-12-31"),
               ("2026-01-01", "2026-12-27"))
    for start, end in windows[-1:] if hourly else windows:
        frame = all_days.loc[start:end]
        print(f"{start} to {end} | funding: {frame.hours.sum()} / {24*len(frame)} hours")
        if hourly:
            frame = hourly_history(frame)
            print(f"{len(frame)} hourly bars, daily signals")
        for cost in (.0005, .001):
            eur, dd, fills = simulate(frame, fee=cost, slip=cost)
            print(f"{cost*1e4:.0f}bp fee + same slip: "
                  f"{eur:7.2f} {eur/PAPER_EUR-1:+.2%} {dd:.2%} {fills}")
