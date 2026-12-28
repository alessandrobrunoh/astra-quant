import base64
import io
import json
from pathlib import Path
import tempfile
import threading
import time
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

    def test_single_current_sample_is_enough(self):
        path = self.directory / "paper.sqlite"
        db = connect(path)
        self.addCleanup(db.close)
        now = self.sample["ts"]
        with db:
            db.execute("INSERT INTO samples VALUES(?,?)", (now, json.dumps(self.sample)))
        self.assertEqual(live.verified_sample(path, now), self.sample)
        with self.assertRaises(broker.Blocked):
            live.verified_sample(path, now+301)
        with db:
            db.execute("INSERT INTO errors VALUES(?,?)", (now, "failed"))
        with self.assertRaisesRegex(broker.Blocked, "worker error"):
            live.verified_sample(path, now)

    def test_below_step(self):
        with self.assertRaisesRegex(broker.Blocked, "step"):
            live.plan("ETH", self.sample, self.actual, self.books)

    def test_live_sizes_from_real_equity_not_shadow(self):
        self.actual.update(equity=live.number("52.6997"), margin=live.number("52.6997"))
        order = live.plan("BTC", self.sample, self.actual, self.books)
        self.assertEqual(live.number(order["size"]), live.number(".0005"))

    def test_rounds_to_nearest_step_within_budget(self):
        self.actual.update(equity=live.number("52.7"), margin=live.number("52.7"))
        def size(asset, target):
            self.sample["signals"][asset]["target"] = target
            return live.number(live.plan(asset, self.sample, self.actual, self.books)["after"])
        self.assertEqual(size("ETH", -.045), live.number("-.001"))  # 0.79 lots
        self.assertEqual(size("ETH", .045), live.number(".001"))
        with self.assertRaisesRegex(broker.Blocked, "step"):
            size("BTC", -.045)  # 0.25 lots
        # 17.57 lots would round to 18 and exceed half the equity: keep 17.
        self.assertEqual(size("ETH", 1), live.number(".017"))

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
                live.plan_for_day(self.db, 800001, "BTC", self.sample, self.actual, self.books)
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


class Unattended(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.db = live.journal(self.directory / "live.sqlite")
        self.addCleanup(self.db.close)
        self.actual = dict(sizes={"BTC": live.number(0), "ETH": live.number(0)}, orders=0,
                           equity=live.number("52.7"), margin=live.number("52.7"), maintenance=live.number(0))
        self.sample = dict(ts=800000, paused=False, version="dynamic-1", fx=1,
                           accounts={"shadow": dict(nav=10.3, BTC=dict(nav=5, stopped=False),
                                                    ETH=dict(nav=5, stopped=False))},
                           signals={"BTC": {"target": -.9}, "ETH": {"target": -.045}})
        self.books = {s: dict(bid=p, ask=p, bidSize=1, askSize=1)
                      for s, p in (("BTC", 48000), ("ETH", 1500))}

    @patch("astra.live.time.sleep", return_value=None)
    @patch("astra.live.time.time", return_value=800001)
    def test_orders_once_per_day_and_never_twice(self, _, __):
        sent = []
        def broker_call(endpoint, **fields):
            if endpoint == "cancelallordersafter":
                return {"status": {"triggerTime": "armed"}}
            sent.append(fields)
            asset = {"PF_XBTUSD": "BTC", "PF_ETHUSD": "ETH"}[fields["symbol"]]
            self.actual["sizes"][asset] = -live.number(fields["size"])
            # Shape of a real filled FOK reply.
            return {"sendStatus": {"status": "placed", "order_id": "id" + asset, "orderEvents": [
                {"type": "EXECUTION", "amount": float(fields["size"])}]}}
        with patch("astra.live.snapshot_for_review", return_value=(800000, self.sample, self.actual, self.books)), \
             patch("astra.live.account", return_value=self.actual), \
             patch("astra.live.notify.send") as notified, \
             patch("astra.live.broker.futures", side_effect=broker_call):
            live.tick(self.db, self.directory)
            live.tick(self.db, self.directory)
        self.assertEqual([s["symbol"] for s in sent], ["PF_XBTUSD", "PF_ETHUSD"])
        self.assertEqual(self.send_count(), 2)
        self.assertEqual(notified.call_count, 2)

    def send_count(self):
        return self.db.execute("SELECT count(*) FROM intents WHERE status='filled'").fetchone()[0]


class Telegram(unittest.TestCase):
    def test_sends_only_when_configured(self):
        from astra import notify
        with patch.dict(notify.os.environ, {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}), \
             patch("astra.notify.Path.exists", return_value=False):
            self.assertFalse(notify.send("x"))
        reply = io.BytesIO(b"{}")
        reply.status = 200
        with patch.dict(notify.os.environ, {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c"}), \
             patch("astra.notify.Path.exists", return_value=False), \
             patch("astra.notify.urlopen", return_value=reply) as net:
            self.assertTrue(notify.send("x"))
            self.assertIn("/bott/sendMessage", net.call_args.args[0].full_url)


class Commands(unittest.TestCase):
    def test_report_and_pause(self):
        from astra import telegram
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        db = live.journal(directory / "live.sqlite")
        self.addCleanup(db.close)
        actual = dict(sizes={"BTC": live.number(".0001"), "ETH": live.number(0)}, orders=0,
                      equity=live.number("52.7"), margin=live.number("51.7"), maintenance=live.number(".24"))
        with patch("astra.live.paused", return_value=False):
            self.assertIn("Margine libero: 51.70", live.report(db, directory, actual, "/status"))
            self.assertIn("BTC +0.0001", live.report(db, directory, actual, "/status"))
            self.assertIn("/segnali", live.report(db, directory, actual, "/help"))
            self.assertIn("Nessun ordine", live.report(db, directory, actual, "/ordini"))
        self.assertIsNone(live.report(db, directory, actual, "/ignota"))
        sent = []
        inbox = [{"update_id": 1, "message": {"chat": {"id": 5}, "text": "/help"}}]
        def fake_api(token, method, **payload):
            if method == "getUpdates":
                if not inbox:
                    raise KeyboardInterrupt
                return {"ok": True, "result": [inbox.pop()]}
            sent.append((method, payload))
            return {"ok": True}
        with patch("astra.telegram.api", side_effect=fake_api), patch.object(threading, "Thread") as thread:
            telegram.poll("tok", lambda c: "answer")
            with self.assertRaises(KeyboardInterrupt):
                thread.call_args.kwargs["target"]()
        self.assertEqual(sent, [("sendMessage", {"chat_id": 5, "text": "answer"})])


class ThreadedJournal(unittest.TestCase):
    def test_commands_run_from_another_thread(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = live.journal(Path(tmp.name) / "live.sqlite")
        self.addCleanup(db.close)
        result = []
        thread = threading.Thread(target=lambda: result.append(live.report(db, Path(tmp.name), {}, "/ordini")))
        thread.start()
        thread.join()
        self.assertIn("Nessun ordine", result[0])
