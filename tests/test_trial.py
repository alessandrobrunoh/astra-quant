from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from astra import ASSETS, broker, live, service, trial

DAY = 86400


class Trial(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.db = trial.connect(self.directory / trial.FILE)
        self.addCleanup(self.db.close)

    def tick(self, ts, price, target=.5, sigma=.02, paused=False, rate=0., fee=0.):
        books = {s: dict(bid=price, ask=price, bidSize=9, askSize=9) for s in ASSETS}
        rates = {s: {h: rate for h in range(0, ts + 1, 3600)} for s in ASSETS}
        targets = {s: dict(target=target, sigma=sigma) for s in ASSETS} if target is not None else None
        return trial.update(self.db, (ts, 1., books, rates), targets, fee, paused)["accounts"]

    def reasons(self, rule):
        return [r for r, in self.db.execute("SELECT reason FROM trades WHERE rule=? ORDER BY rowid", (rule,))]

    def test_same_exits_and_sizes_as_live(self):
        self.assertEqual((trial.STOP_SIGMAS, trial.TAKE_SIGMAS, trial.STOP_MIN, trial.STOP_MAX, trial.TAKE_MAX),
                         tuple(map(float, (live.STOP_SIGMAS, live.TAKE_SIGMAS, live.STOP_MIN, live.STOP_MAX,
                                           live.TAKE_MAX))))
        n, book = live.number, dict(bid=48000, ask=48010, bidSize=9, askSize=9)
        for equity in (4, 52.7, 500):
            for target in (-1, -.6, -.045, 0, .01, .5, 1):
                for held in (-60, -3, 0, 1, 40):
                    sample = {"accounts": {"shadow": {"BTC": {"stopped": False}}}, "signals": {"BTC": {"target": target}}}
                    actual = dict(sizes={"BTC": n(held) * n(".0001"), "ETH": 0}, equity=n(equity),
                                  margin=n(10**6), maintenance=0)
                    try:
                        want = float(live.plan("BTC", sample, actual, {s: book for s in ASSETS})["after"])
                    except broker.Blocked as exc:
                        if "step" not in str(exc):
                            continue  # live gates on margin; the trial only holds affordable sizes
                        want = held * .0001
                    got = held + trial.change(equity, target, 48005, 48010, .0001, held)
                    self.assertAlmostEqual(got * .0001, want, msg=(equity, target, held))

    def test_v10_takes_profit_while_v11_trails(self):
        a = self.tick(100, 50000)
        self.assertEqual((a["v10"]["lots"], a["v11"]["lots"]), (50, 50))
        self.assertAlmostEqual(a["v10"]["take"], 56000)
        self.assertIsNone(a["v11"]["take"])
        self.assertAlmostEqual(a["v11"]["stop"], 46000)
        a = self.tick(200, 57000)
        self.assertEqual((a["v10"]["lots"], a["v11"]["lots"]), (0, 50))
        self.assertAlmostEqual(a["v11"]["stop"], 46000)  # moves once per day
        a = self.tick(DAY + 100, 57000)
        self.assertAlmostEqual(a["v11"]["stop"], 57000 * .92)
        a = self.tick(2 * DAY + 100, 56000, sigma=.03)
        self.assertAlmostEqual(a["v11"]["stop"], 57000 * .92)  # wider volatility never loosens it
        a = self.tick(2 * DAY + 200, 52000)
        self.assertEqual((a["v11"]["lots"], a["v11"]["exits"]), (0, 1))
        self.assertEqual(self.reasons("v11")[-1], "stop")

    def test_short_trails_down(self):
        self.tick(100, 50000, target=-.5)
        self.tick(200, 45000, target=-.5)
        a = self.tick(DAY + 100, 45000, target=-.5)
        self.assertAlmostEqual(a["v11"]["stop"], 45000 * 1.08)
        self.assertEqual(self.tick(DAY + 200, 48700, target=-.5)["v11"]["lots"], 0)

    def test_waits_for_next_day_after_exit_and_after_reversal(self):
        self.tick(100, 50000)
        self.assertEqual(self.tick(200, 45900)["v10"]["lots"], 0)
        self.assertEqual(self.tick(300, 45900)["v10"]["lots"], 0)
        self.assertGreater(self.tick(DAY + 1, 45900)["v10"]["lots"], 0)
        self.assertEqual(self.tick(2 * DAY + 1, 45900, target=-.5)["v10"]["lots"], 0)
        self.assertLess(self.tick(3 * DAY + 1, 45900, target=-.5)["v10"]["lots"], 0)

    def test_pause_and_missing_signal_keep_exits_running(self):
        self.tick(100, 50000)
        self.assertEqual(self.tick(DAY + 1, 50000, target=-.5, paused=True)["v11"]["lots"], 50)
        self.assertEqual(self.tick(DAY + 2, 45900, target=None)["v11"]["lots"], 0)

    def test_costs_and_journal(self):
        a = self.tick(1800, 50000, fee=.001)["v10"]
        self.assertAlmostEqual(a["equity"], 500 - 250 * .001)
        a = self.tick(3600, 50100, rate=2., fee=.001)["v10"]
        self.assertAlmostEqual(a["equity"], 499.75 + .005 * 100 - .005 * 1)
        self.tick(DAY + 1, 50100, fee=.001)
        self.assertEqual(self.db.execute("SELECT count(*) FROM closes").fetchone()[0], 1)
        with self.assertRaises(ValueError):
            self.tick(DAY + 1, 50100)
        self.assertIn("V11: ", "\n".join(trial.lines(self.directory)))
        self.assertEqual(trial.lines(self.directory / "missing"), [])

    def test_telegram_command(self):
        self.assertIn("non è ancora partita", live.report(None, self.directory / "missing", {}, "/v11"))
        self.assertIn("/v11", live.report(None, self.directory, {}, "/help"))
        self.tick(100, 50000)
        self.tick(200, 45900)
        text = live.report(None, self.directory, {}, "/v11")
        self.assertIn("V11 stop loss: +0.0050 → +0.0000 BTC @ 45900", text)
        self.assertIn("V10 segnale: +0.0000 → +0.0050 BTC @ 50000", text)

    def test_trial_failure_never_reaches_the_paper_sample(self):
        now = 5 * DAY + 100
        books = {s: dict(bid=999, ask=1001, bidSize=5, askSize=5) for s in ASSETS}
        rates = {s: {h: 0 for h in range(0, now + 1, 3600)} for s in ASSETS}
        targets = {s: dict(target=-.4, sigma=.02) for s in ASSETS}
        with closing(service.connect(self.directory / "paper.sqlite")) as db, \
                patch("astra.service.time.time", return_value=now), \
                patch("astra.service.daily", return_value=targets), \
                patch("astra.service.market.snapshot", return_value=(now, 1, books, rates)), \
                patch("astra.trial.update", side_effect=sqlite3.OperationalError("disk full")), \
                self.assertLogs(level="ERROR"):
            state = service.cycle(db, self.directory, None, .0005)
            self.assertEqual(service.latest(db), state)
            self.assertEqual(db.execute("SELECT count(*) FROM errors").fetchone()[0], 0)
