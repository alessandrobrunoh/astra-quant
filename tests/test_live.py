import base64
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from astra import broker, live
from astra.service import connect


class Rest(unittest.TestCase):
    @patch("astra.broker.HTTPSConnection")
    @patch("astra.broker.credentials")
    def test_signed_form_without_cli(self, creds, connection):
        creds.return_value = dict(zip(broker.KEYS, ("fixture", base64.b64encode(bytes(32)))))
        client = connection.return_value
        reply = io.BytesIO(b'{"result":"success"}')
        reply.status = 200
        client.getresponse.return_value = reply
        with patch("astra.broker.cli", side_effect=AssertionError):
            broker.futures("sendorder", orderType="fok", reduceOnly="true", cliOrdId="a+b")
        connection.assert_called_once_with("futures.kraken.com", timeout=12)
        call = client.request.call_args
        self.assertEqual(call.args, ("POST", "/derivatives/api/v3/sendorder"))
        self.assertEqual(call.kwargs["body"], b"orderType=fok&reduceOnly=true&cliOrdId=a%2Bb")
        self.assertIn("Authent", call.kwargs["headers"])
        client.close.assert_called_once()

    @patch("astra.broker.HTTPSConnection")
    @patch("astra.broker.credentials")
    def test_no_redirect_or_retry(self, creds, connection):
        creds.return_value = dict(zip(broker.KEYS, ("fixture", base64.b64encode(bytes(32)))))
        client = connection.return_value
        client.getresponse.return_value.status = 307
        with self.assertRaises(broker.Blocked):
            broker.futures("accounts")
        client.request.assert_called_once()
        client.close.assert_called_once()


class Supervised(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.db = live.journal(self.directory / "live.sqlite")
        self.addCleanup(self.db.close)
        self.actual = dict(sizes={"BTC": 0, "ETH": 0}, orders=0, equity=11, margin=11, maintenance=0)
        self.sample = dict(ts=800000, paused=False, version="dynamic-1", fx=1,
                           accounts={"shadow": dict(nav=11, BTC=dict(nav=5.5, stopped=False),
                                                    ETH=dict(nav=5.5, stopped=False))},
                           signals={"BTC": {"target": -.9}, "ETH": {"target": -.045}})
        self.books = {s: dict(bid=p, ask=p, bidSize=1, askSize=1)
                      for s, p in (("BTC", 48000), ("ETH", 1500))}
        self.plan = live.plan("BTC", self.sample, self.actual, self.books)
        mock = patch("astra.live.broker.futures", side_effect=AssertionError("unexpected broker call"))
        self.send = mock.start()
        self.addCleanup(mock.stop)

    def test_shadow_week(self):
        path = self.directory / "paper.sqlite"
        db = connect(path)
        self.addCleanup(db.close)
        now = self.sample["ts"]
        with db:
            db.execute("INSERT INTO samples VALUES(?,?)", (now, json.dumps(self.sample)))
        with self.assertRaises(broker.Blocked):
            live.verified_sample(path, now)
        with db:
            db.executemany("INSERT INTO samples VALUES(?,?)", [
                (ts, json.dumps(self.sample)) for ts in range(now-7*86400, now, 300)])
        with self.assertRaisesRegex(broker.Blocked, "positive"):
            live.verified_sample(path, now)
        self.sample["accounts"]["shadow"]["nav"] = 11.1
        with db:
            db.execute("UPDATE samples SET payload=? WHERE ts=?", (json.dumps(self.sample), now))
        self.assertEqual(live.verified_sample(path, now), self.sample)
        with self.assertRaises(broker.Blocked):
            live.verified_sample(path, now+301)

    def test_two_replays_do_not_promote(self):
        sessions = [{"session": s, "verdict": {"pass": True},
                     "source": {"kind": "replay", "symbols": ["PF_XBTUSD", "PF_ETHUSD"]}}
                    for s in ("a", "b")]
        responses = [{"workspaces": [{"name": broker.WORKSPACE, "mode": "live"}]}, {},
                     dict(frozen="test", experiment=broker.WORKSPACE, sessions=sessions, pass_count=2)]
        with patch("astra.broker.cli", side_effect=responses), self.assertRaises(broker.Blocked):
            broker.evidence()
        sessions[1]["source"] = {"kind": "live", "symbols": ["BTC/USD", "ETH/USD"]}
        with patch("astra.broker.cli", side_effect=responses), self.assertRaises(broker.Blocked):
            broker.evidence()

    def test_below_step(self):
        with self.assertRaisesRegex(broker.Blocked, "step"):
            live.plan("ETH", self.sample, self.actual, self.books)

    def test_live_sizes_from_real_equity_not_shadow(self):
        self.actual.update(equity=live.number("52.6997"), margin=live.number("52.6997"))
        order = live.plan("BTC", self.sample, self.actual, self.books)
        self.assertEqual(live.number(order["size"]), live.number(".0004"))

    def test_free_margin_still_blocks_increase(self):
        self.actual.update(equity=live.number("52.6997"), margin=live.number("3"))
        with self.assertRaisesRegex(broker.Blocked, "Margin"):
            live.plan("BTC", self.sample, self.actual, self.books)

    def test_reversal_only_flattens(self):
        self.actual["sizes"]["BTC"] = live.number(".0001")
        order = live.plan("BTC", self.sample, self.actual, self.books)
        self.assertTrue(order["reduce_only"])
        self.assertEqual(live.number(order["after"]), 0)

    def test_cap_and_foreign_positions(self):
        self.actual["sizes"]["ETH"] = live.number(".005")
        with self.assertRaises(broker.Blocked):
            live.plan("BTC", self.sample, self.actual, self.books)
        with self.assertRaises(broker.Blocked):
            live.reconcile(self.db, self.actual)

    @patch("astra.live.time.time", return_value=800001)
    def test_no_order_without_timer(self, _):
        self.send.side_effect = [{}]
        with self.assertRaisesRegex(broker.Blocked, "timer"):
            live.submit(self.db, self.directory, 800000, self.plan)
        self.send.assert_called_once_with("cancelallordersafter", timeout=60)

    @patch("astra.live.time.time", return_value=800001)
    def test_confirmed_fill_is_not_repeatable(self, _):
        self.send.side_effect = [{"status": {"triggerTime": "armed"}}, {"sendStatus": {"status": "executed", "order_id": "id"}}]
        self.actual["sizes"]["BTC"] = live.number("-.0001")
        with patch("astra.live.account", return_value=self.actual):
            live.submit(self.db, self.directory, 800000, self.plan)
            with self.assertRaisesRegex(broker.Blocked, "Already submitted"):
                live.prepare(self.db, self.directory, "BTC")
        self.assertEqual(self.send.call_count, 2)

    @patch("astra.live.time.time", return_value=800001)
    def test_unknown_submission_blocks_retry(self, _):
        self.send.side_effect = [{"status": {"triggerTime": "armed"}}, TimeoutError()]
        with self.assertRaises(TimeoutError):
            live.submit(self.db, self.directory, 800000, self.plan)
        with self.assertRaisesRegex(broker.Blocked, "Unresolved"):
            live.reconcile(self.db, self.actual)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.send.call_args_list[0].args[0], "cancelallordersafter")
        self.assertEqual(self.send.call_args.args, ("sendorder",))
        self.assertTrue(self.send.call_args.kwargs["cliOrdId"])
        self.assertEqual(self.send.call_args.kwargs["orderType"], "fok")

    @patch("astra.live.time.time", return_value=800001)
    def test_recover_requires_fill_and_position(self, _):
        self.send.side_effect = [{"status": {"triggerTime": "armed"}}, {"sendStatus": {"status": "placed", "order_id": "id"}}]
        with patch("astra.live.account", return_value=self.actual), self.assertRaises(broker.Blocked):
            live.submit(self.db, self.directory, 800000, self.plan)
        self.send.side_effect = None
        self.send.return_value = {"fills": [dict(order_id="id", symbol="PF_XBTUSD", side="sell", size=.0001)]}
        with self.assertRaises(broker.Blocked):
            live.recover(self.db, self.actual)
        self.actual["sizes"]["BTC"] = live.number("-.0001")
        live.recover(self.db, self.actual)
        live.reconcile(self.db, self.actual)
