from contextlib import closing
import json
import os
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import pandas as pd

from astra import ASSETS, VERSION
from astra.accounting import hourly_cost, mark
from astra.market import validate_book
from astra.dashboard import report
from astra.replay import history, replay_bar, seed, simulate
from astra.service import daily, latest, record
from astra.strategy import band, combine, signals
from astra import store
from database import connect, schema


class Rules(unittest.TestCase):
    def test_boost(self):
        for mom, vol, expected in [(-1, .4, -.8), (-1, .3999, -.4),
                                   (1, .5, -.4), (0, .5, -.4), (-1/3, .5, -.4)]:
            self.assertEqual(combine(-.4, mom, vol), expected)

    def test_band(self):
        raw = pd.Series([.30, .33, .36, -.01, .01, 0])
        self.assertEqual(band(raw).tolist(), [.30, .30, .36, -.01, .01, 0])

    def test_lots(self):
        book = dict(bid=50000, ask=50000, askSize=1, bidSize=1)
        a = mark(500, {}, book, 0, dict(target=-.001, sigma=.02), 1, .0005)
        self.assertEqual(a["lots"], -1)
        self.assertAlmostEqual(a["stop"], 54000)
        self.assertAlmostEqual(a["take"], 44000)
        b = mark(500, a, book, 0, dict(target=.5, sigma=.02), 2, .0005)
        self.assertEqual(b["lots"], 0)  # reversal flattens first
        self.assertIsNone(b["stop"])

    def test_replay_stop_before_take(self):
        bar = next(pd.DataFrame([dict(open=50000, high=60000, low=45000, close=54000,
                                      sigma=.02, target=.5, funding=0)],
                                index=[pd.Timestamp("2026-01-01")]).itertuples())
        account, fills = replay_bar({"equity": 500}, bar, 0, 0)
        self.assertEqual(fills, 2)
        self.assertEqual(account["lots"], 0)
        self.assertAlmostEqual(account["equity"], 480)

    def test_hourly(self):
        self.assertEqual(hourly_cost({0: 2, 3600: -1}, 1800, 7200), 0)
        with self.assertRaises(ValueError):
            hourly_cost({}, 0, 1)
        with self.assertRaises(ValueError):
            validate_book(100, 101)

    def test_invalid_data_not_cached(self):
        db = connect(self)
        with patch("astra.market.candles", return_value=[[1498867200, 1, 2, 1, 1, 1]]):
            with self.assertRaises(ValueError):
                daily(db, 1798416000, None)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM candles").fetchone()[0], 0)


class Journal(unittest.TestCase):
    def setUp(self):
        self.dsn = schema(self)
        self.db = store.connect(self.dsn)
        self.books = {s: dict(bid=999, ask=1001, bidSize=5, askSize=5) for s in ASSETS}
        self.targets = {"BTC": {"target": -.4, "sigma": .02}}

    def tearDown(self):
        self.db.close()

    def report(self, *args):
        with closing(store.connect(self.dsn, create=False)) as db:
            return report(db, *args)

    def tick(self, ts, paused=False):
        rates = {s: {k: 1 for k in range(0, ts+1, 3600)} for s in ASSETS}
        quote = (ts, 1, self.books, rates)
        return record(self.db, latest(self.db), quote, self.targets, .0005, paused)

    def test_restart_pause_and_recovery(self):
        first = self.tick(1800)["account"]
        self.assertAlmostEqual(first["nav"], 500 - .2 - .2 * 999 * .0005)
        self.db.close()
        self.db = store.connect(self.dsn)
        second = self.tick(3600)["account"]
        self.assertEqual(second["delta"], 0)
        self.assertAlmostEqual(second["nav"], first["nav"] + .1)
        self.tick(86400, paused=True)
        self.assertEqual(self.db.execute("SELECT count(*) FROM paper_events").fetchone()[0], 1)
        self.tick(3 * 86400)
        self.assertEqual(self.db.execute("SELECT count(*) FROM paper_events").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM closes").fetchone()[0], 2)

    def test_single_writer(self):
        other = store.connect(self.dsn)
        self.assertTrue(store.lock(self.db, self.dsn))
        self.assertFalse(store.lock(other, self.dsn))
        self.db.close()
        self.assertTrue(store.lock(other, self.dsn))
        other.close()

    def test_historical_gap_is_flagged(self):
        self.tick(100)
        rates = {s: {3600: 1, 7200: 1} for s in ASSETS}
        with self.assertLogs(level="WARNING"):
            result = record(self.db, latest(self.db), (7300, 1, self.books, rates),
                            self.targets, .0005, False)
        self.assertEqual(result["estimated_zero_hours"], [0])

    def test_atomic_failure(self):
        self.books["BTC"]["bidSize"] = 0
        with self.assertRaises(ValueError):
            self.tick(3600)
        self.assertFalse(latest(self.db))
        self.assertEqual(self.db.execute("SELECT count(*) FROM paper_events").fetchone()[0], 0)

    def test_dashboard(self):
        self.assertEqual(self.report(1, 0), {"error": None})
        first = self.tick(1800)
        second = self.tick(3600)
        view = self.report(1, 0)
        self.assertEqual(view["points"], [(s["ts"], s["account"]["nav"]) for s in (first, second)])
        self.assertEqual(len(view["decisions"]), 1)
        self.assertAlmostEqual(view["funding"], -.1)  # -0.2 BTC for half an hour
        self.assertEqual(latest(self.db), second)
        self.tick(86400)
        self.assertEqual([t for t, _ in self.report(7, 0)["points"]], [3600, 86400])

    def test_upgrade_keeps_old_samples_out_of_new_curve(self):
        self.db.execute("INSERT INTO samples VALUES(1,%s)", (json.dumps({"version": "legacy"}),))
        self.assertFalse(latest(self.db))
        self.assertFalse(self.report(1, 0).get("account"))
        first = self.tick(100)
        self.assertEqual(first["version"], VERSION)
        self.assertEqual(first["account"]["initial"], 500)
        self.assertEqual(len(self.report(1, 0)["points"]), 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM samples").fetchone()[0], 2)

    def test_take_during_pause_blocks_reentry_until_tomorrow(self):
        self.tick(100)
        self.books["BTC"].update(bid=850, ask=851)
        self.assertEqual(self.tick(200, paused=True)["account"]["reason"], "take")
        self.assertEqual(self.tick(300)["account"]["lots"], 0)
        self.assertEqual(len(self.report(1, 0)["decisions"]), 2)
        self.assertLess(self.tick(86400)["account"]["lots"], 0)


@unittest.skipUnless(os.getenv("V10_ARCHIVE"), "set V10_ARCHIVE for historical verification")
class Reference(unittest.TestCase):
    def test_reference(self):
        frame = history(os.environ["V10_ARCHIVE"])
        self.assertEqual(len(frame), 1741)
        self.assertAlmostEqual(simulate(frame)[0], 974.22, delta=.01)
        self.assertAlmostEqual(simulate(frame.loc["2026":])[0], 712.95, delta=.01)

    def test_targets_and_forming_candle(self):
        with ZipFile(os.environ["V10_ARCHIVE"]) as source:
            history = {s: list(seed(source, s)) for s in ASSETS}
        frames = signals(history, "2026-12-26")
        for date, asset, target in [
            ("2026-10-09", "BTC", .75), ("2026-12-03", "BTC", -.878012013),
            ("2026-12-04", "BTC", -.165270088), ("2026-12-03", "ETH", -.305916982),
            ("2026-12-27", "BTC", -.045532168), ("2026-12-27", "ETH", -.042902421),
        ]:
            self.assertAlmostEqual(frames[asset].loc[date, "target"], target, delta=1e-8)
        max(history["BTC"])[4] = 0
        altered = signals(history, "2026-12-26")
        for asset in ASSETS:
            pd.testing.assert_frame_equal(frames[asset], altered[asset])


class DashboardHosts(unittest.TestCase):
    def test_only_configured_hosts_are_served(self):
        import threading
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer

        from astra import dashboard

        with patch.object(dashboard, "HOSTS", ("bot.example",)):
            server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_address[1]}/"
                with self.assertRaises(urllib.error.HTTPError) as denied:
                    urllib.request.urlopen(urllib.request.Request(url, headers={"Host": "localhost"}))
                self.assertEqual(denied.exception.code, 403)
                page = urllib.request.urlopen(urllib.request.Request(url, headers={"Host": "bot.example"}))
                self.assertEqual(page.status, 200)
                self.assertIn("frame-ancestors 'none'", page.headers["Content-Security-Policy"])
            finally:
                server.shutdown()
                server.server_close()
