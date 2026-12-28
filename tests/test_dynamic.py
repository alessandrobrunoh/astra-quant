from contextlib import closing
import os
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import pandas as pd

from astra import ASSETS
from astra.accounting import hourly_cost, mark, order_lots
from astra.market import validate_book
from astra.dashboard import report
from astra.replay import seed, verify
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
        self.assertEqual(order_lots(50, -.45, 1.1, 50000, .0001, 0), -4)
        leg = mark(100, "BTC", {"lots": -4}, dict(bid=49999, ask=50001), 1.1, 0, -.45, .0005)
        self.assertEqual((leg["lots"], leg["commission"], leg["spread"]), (-4, 0, 0))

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
        self.targets = {s: {"target": -.4} for s in ASSETS}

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
        first = self.tick(1800)["accounts"]["100"]["BTC"]
        self.assertAlmostEqual(first["nav"], 50 - .02 - .02 * 999 * .0005)
        self.db.close()
        self.db = store.connect(self.dsn)
        second = self.tick(3600)["accounts"]["100"]["BTC"]
        self.assertEqual(second["delta"], 0)
        self.assertAlmostEqual(second["nav"], first["nav"] + .01)
        self.tick(86400, paused=True)
        self.assertEqual(self.db.execute("SELECT count(*) FROM decisions").fetchone()[0], 8)
        self.tick(3 * 86400)
        self.assertEqual(self.db.execute("SELECT count(*) FROM decisions").fetchone()[0], 16)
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
        self.assertEqual(result["estimated_zero_hours"]["BTC"], [0])

    def test_atomic_failure(self):
        self.books["ETH"]["bidSize"] = 0
        with self.assertRaises(ValueError):
            self.tick(3600)
        self.assertFalse(latest(self.db))
        self.assertEqual(self.db.execute("SELECT count(*) FROM decisions").fetchone()[0], 0)

    def test_dashboard(self):
        self.assertEqual(self.report( 100, 1, 0), {"error": None})
        first = self.tick(1800)
        second = self.tick(3600)
        view = self.report( 100, 1, 0)
        self.assertEqual(view["points"], [(s["ts"], s["accounts"]["100"]["nav"]) for s in (first, second)])
        self.assertEqual(len(view["decisions"]), 2)
        self.assertAlmostEqual(view["funding"], -.02)
        self.assertEqual(latest(self.db), second)
        self.tick(86400)
        self.assertEqual([t for t, _ in self.report( 500, 7, 0)["points"]], [3600, 86400])

    def test_shadow_converts_once_and_skips_small_orders(self):
        books = {s: dict(bid=p, ask=p, bidSize=1, askSize=1)
                 for s, p in (("BTC", 48000), ("ETH", 1500))}
        targets = {s: {"target": -.045} for s in ASSETS}
        rates = {s: {0: 0} for s in ASSETS}
        for ts, fx in [(100, 1.1), (200, 1.2)]:
            record(self.db, latest(self.db), (ts, fx, books, rates), targets, .0005, False)
        view = self.report( "shadow", 1, 0)
        self.assertEqual(view["initial"], 10)
        self.assertEqual(view["points"], [(100, 10), (200, 10)])
        self.assertEqual([leg["reason"] for _, _, leg in view["decisions"]], ["below_step"] * 2)


@unittest.skipUnless(os.getenv("V10_ARCHIVE"), "set V10_ARCHIVE for historical verification")
class Reference(unittest.TestCase):
    def test_reference(self):
        verify(os.environ["V10_ARCHIVE"])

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
