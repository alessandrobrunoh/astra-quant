"""Verify the frozen dataset without importing or executing code in the archive."""

import json
from zipfile import ZipFile

import numpy as np
import pandas as pd

from . import ASSETS, CAPITALS, STEPS
from .accounting import order_lots
from .strategy import signals


def seed(archive, asset):
    for prefix, count in (("early", 7), ("", 10)):
        for i in range(count):
            for row in json.loads(archive.read(f"{prefix}{asset}{i}")):
                if (row[0] < 1640995200) == bool(prefix):
                    yield row


def verify(path):
    dates = pd.date_range("2018-01-01", "2026-12-27")
    with ZipFile(path) as archive:
        history = {s: list(seed(archive, s)) for s in ASSETS}
        frames = signals(history, "2026-12-26")
        fx = pd.read_csv(archive.open("fx.zip"), compression="zip", index_col=0, parse_dates=[0])
        usd = fx.USD.sort_index().reindex(pd.date_range("2017-12-31", dates[-1]), method="ffill").values
        curves = np.zeros((len(dates), len(CAPITALS)))
        for asset, file in zip(ASSETS, ("XBT.json", "ETH.json")):
            spot = pd.DataFrame(history[asset])
            spot.index = pd.to_datetime(spot[0], unit="s")
            perp = pd.DataFrame(json.loads(archive.read(file))["candles"])
            perp.index = pd.to_datetime(perp.time, unit="ms")
            prices = perp[["open", "close"]].astype(float).reindex(dates)
            prices = prices.fillna(spot[[3, 4]].rename(columns={3: "open", 4: "close"}))
            rates = pd.DataFrame(json.loads(archive.read("fund" + asset))["rates"])
            rates.index = pd.to_datetime(rates.timestamp, utc=True).dt.tz_localize(None)
            funding = rates.fundingRate.resample("D").sum().reindex(dates, fill_value=0).values
            opens, closes = prices.open.values, prices.close.values
            step = STEPS[asset]
            for col, capital in enumerate(CAPITALS):
                nav, held = capital / 2, 0
                for i, target in enumerate(frames[asset].target):
                    delta = order_lots(nav, target, usd[i], opens[i], step, held)
                    held += delta
                    nav -= abs(delta) * step * opens[i] / usd[i] * .0005
                    nav -= held * step * funding[i] / usd[i+1]
                    curves[i, col] += nav + held * step * (closes[i] - opens[i]) / usd[i+1]
                    if i + 1 < len(dates):
                        nav += held * step * (opens[i+1] - opens[i]) / usd[i+1]
        for col, capital in enumerate(CAPITALS):
            ref = pd.read_csv(archive.open(f"curve{capital}.csv"), index_col=0, parse_dates=[0])
            if not ref.index.equals(dates):
                raise ValueError("Reference dates differ")
            error = abs(curves[:, col] - ref.Dynamic.values)
            bad = np.flatnonzero(~np.isfinite(error) | (error > .01))
            if len(bad):
                raise ValueError(f"EUR {capital}: first mismatch {dates[bad[0]]}, error {error[bad[0]]}")
            print(f"EUR {capital}: {len(dates)} closes OK, final {curves[-1,col]:.2f}, max error {error.max():.3g}")
