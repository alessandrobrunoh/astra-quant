import base64
import io
import json
import threading
import time
import unittest
from unittest.mock import patch

from astra import broker, live, store
from database import connect, schema


class SignalReport(unittest.TestCase):
    def test_signals_do_not_require_live_reconciliation(self):
        sample = dict(ts=100, fx=1, signals={"BTC": dict(
            target=-.1, a=0, b=0, p=0, mom=0, vol=0, boost=False)})
        with patch.object(live, "snapshot_for_review", side_effect=AssertionError), \
                patch.object(live.market, "snapshot", return_value=(
                    100, None, {"BTC": {"bid": 99, "ask": 101}}, None)), \
                patch.object(live, "verified_sample", return_value=sample), \
                patch.object(live.time, "time", return_value=100):
            self.assertIn("BTC: target -10.0%", live.report(None, {}, "/segnali"))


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
    def test_not_filled_intent_does_not_change_position_or_block_reconciliation(self):
        self.db.execute("INSERT INTO intents VALUES(%s,%s,%s,%s,%s,%s)",
                        (9, "BTC", "rejected", json.dumps(self.plan), "not_filled", "x"))
        live.reconcile(self.db, self.actual)
        self.db.execute("UPDATE intents SET status='pending' WHERE client='rejected'")
        with self.assertRaisesRegex(broker.Blocked, "Unresolved intent rejected"):
            live.reconcile(self.db, self.actual)

    def setUp(self):
        self.db = connect(self)
        self.actual = dict(sizes={"BTC": 0, "ETH": 0}, orders=0,
                           equity=live.number("5.5"), margin=live.number("5.5"), maintenance=0)
        self.sample = dict(ts=800000, paused=False, version="V10-final", fx=1,
                           account=dict(nav=500, stopped=False), signals={"BTC": {"target": -.9}})
        self.books = {s: dict(bid=p, ask=p, bidSize=1, askSize=1)
                      for s, p in (("BTC", 48000), ("ETH", 1500))}
        self.plan = live.plan("BTC", self.sample, self.actual, self.books)
        mock = patch("astra.live.broker.futures", side_effect=AssertionError("unexpected broker call"))
        self.send = mock.start()
        self.addCleanup(mock.stop)

    def test_single_current_sample_is_enough(self):
        db = self.db
        now = self.sample["ts"]
        db.execute("INSERT INTO samples VALUES(%s,%s)", (now, json.dumps(self.sample)))
        self.assertEqual(live.verified_sample(db, now), self.sample)
        with self.assertRaises(broker.Blocked):
            live.verified_sample(db, now+301)
        db.execute("INSERT INTO errors(ts,message) VALUES(%s,%s)", (now, "failed"))
        with self.assertRaisesRegex(broker.Blocked, "worker error"):
            live.verified_sample(db, now)

    def test_paper_report_uses_final_sample_without_calling_kraken(self):
        now = int(time.time())
        self.sample.update(ts=now, version="legacy")
        self.db.execute("INSERT INTO samples VALUES(%s,%s)", (now, json.dumps(self.sample)))
        with self.assertRaisesRegex(broker.Blocked, "V10-final"):
            live.verified_sample(self.db, now)
        self.sample["version"] = "V10-final"
        self.sample["account"].update(initial=500, lots=-5, dd=0, stop=54179, take=38580)
        self.db.execute("UPDATE samples SET payload=%s", (json.dumps(self.sample),))
        with patch("astra.live.time.time", return_value=now):
            text = live.report(self.db, {}, "/paper")
        self.assertIn("V10-final", text)
        self.assertIn("-0.0005 BTC", text)
        self.assertIn("54179.00", text)
        self.send.assert_not_called()

    def test_one_step_beyond_budget_is_never_opened(self):
        self.actual.update(equity=live.number(1), margin=live.number(1))
        with self.assertRaisesRegex(broker.Blocked, "step"):
            live.plan("BTC", self.sample, self.actual, self.books)

    def test_live_sizes_from_real_equity_not_paper(self):
        self.actual.update(equity=live.number("26.35"), margin=live.number("26.35"))
        order = live.plan("BTC", self.sample, self.actual, self.books)
        self.assertEqual(live.number(order["size"]), live.number(".0005"))

    def test_rounds_to_nearest_step_within_budget(self):
        self.actual.update(equity=live.number("26.35"), margin=live.number("26.35"))
        def size(asset, target):
            self.sample["signals"][asset]["target"] = target
            return live.number(live.plan(asset, self.sample, self.actual, self.books)["after"])
        with self.assertRaisesRegex(broker.Blocked, "BTC only"):
            live.plan("ETH", self.sample, self.actual, self.books)
        self.assertEqual(size("BTC", -.045), live.number("-.0001"))  # 0.25 lots: minimum one
        self.assertEqual(size("BTC", .045), live.number(".0001"))
        self.actual["sizes"]["BTC"] = live.number(".0001")
        with self.assertRaisesRegex(broker.Blocked, "step"):
            size("BTC", .045)  # already holding the minimum
        self.assertEqual(size("BTC", -.045), 0)  # a reversal still flattens first
        self.actual["sizes"]["BTC"] = live.number(0)
        with self.assertRaisesRegex(broker.Blocked, "step"):
            size("BTC", 0)
        # 5.52 lots would round to 6 and exceed equity: keep 5.
        self.actual.update(equity=live.number("26.5"), margin=live.number("26.5"))
        self.assertEqual(size("BTC", 1), live.number(".0005"))

    def test_free_margin_still_blocks_increase(self):
        self.actual.update(equity=live.number("26.35"), margin=live.number("3"))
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
        self.actual["sizes"]["BTC"] = live.number(".0001")
        with self.assertRaises(broker.Blocked):
            live.reconcile(self.db, self.actual)

    @patch("astra.live.time.time", return_value=800001)
    def test_stale_quote_sends_nothing_and_locks_nothing(self, _):
        with self.assertRaisesRegex(broker.Blocked, "stale"):
            live.submit(self.db, 799900, self.plan)
        self.send.assert_not_called()
        live.reconcile(self.db, self.actual)

    @patch("astra.live.time.time", return_value=800001)
    def test_confirmed_fill_is_not_repeatable(self, _):
        self.send.side_effect = [{"sendStatus": {"status": "executed", "order_id": "id"}}]
        self.actual["sizes"]["BTC"] = live.number("-.0001")
        with patch("astra.live.account", return_value=self.actual):
            live.submit(self.db, 800000, self.plan)
            with self.assertRaisesRegex(broker.Blocked, "Already submitted"):
                live.plan_for_day(self.db, 800001, "BTC", self.sample, self.actual, self.books)
        self.assertEqual(self.send.call_count, 1)

    @patch("astra.live.time.time", return_value=800001)
    def test_unknown_submission_blocks_retry(self, _):
        self.send.side_effect = [TimeoutError()]
        with self.assertRaises(TimeoutError):
            live.submit(self.db, 800000, self.plan)
        with self.assertRaisesRegex(broker.Blocked, "Unresolved"):
            live.reconcile(self.db, self.actual)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.send.call_args.args, ("sendorder",))
        self.assertTrue(self.send.call_args.kwargs["cliOrdId"])
        self.assertEqual(self.send.call_args.kwargs["orderType"], "fok")

    @patch("astra.live.time.time", return_value=800001)
    def test_recover_requires_fill_and_position(self, _):
        self.send.side_effect = [{"sendStatus": {"status": "placed", "order_id": "id"}}]
        with patch("astra.live.account", return_value=self.actual), self.assertRaises(broker.Blocked):
            live.submit(self.db, 800000, self.plan)
        self.send.side_effect = None
        self.send.return_value = {"fills": [dict(order_id="id", symbol="PF_XBTUSD", side="sell", size=.0001)]}
        with self.assertRaises(broker.Blocked):
            live.recover(self.db, self.actual)
        self.actual["sizes"]["BTC"] = live.number("-.0001")
        live.recover(self.db, self.actual)
        live.reconcile(self.db, self.actual)


class Unattended(unittest.TestCase):
    def setUp(self):
        self.db = connect(self)
        self.actual = dict(sizes={"BTC": live.number(0), "ETH": live.number(0)}, orders=0,
                           equity=live.number("52.7"), margin=live.number("52.7"), maintenance=live.number(0))
        self.sample = dict(ts=800000, paused=False, version="V10-final", fx=1,
                           account=dict(nav=500, stopped=False), signals={"BTC": {"target": -.9}})
        self.books = {s: dict(bid=p, ask=p, bidSize=1, askSize=1)
                      for s, p in (("BTC", 48000), ("ETH", 1500))}

    @patch("astra.live.time.sleep", return_value=None)
    @patch("astra.live.time.time", return_value=800001)
    def test_orders_once_per_day_and_never_twice(self, _, __):
        sent = []
        def broker_call(endpoint, **fields):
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
            live.tick(self.db)
            live.tick(self.db)
        self.assertEqual([s["symbol"] for s in sent], ["PF_XBTUSD"])
        self.assertEqual(sent[0]["size"], "0.0010")  # 90% of the whole equity, not half
        self.assertEqual(self.send_count(), 1)
        self.assertEqual(notified.call_count, 1)

    def send_count(self):
        return self.db.execute("SELECT count(*) FROM intents WHERE status='filled'").fetchone()[0]


class Exchange:
    """Just enough of Kraken's private API to exercise resting exits."""

    def __init__(self):
        self.position, self.entry, self.leverage = 0, 48510, None
        self.orders, self.fills, self.calls, self.extra = [], [], [], []

    def __call__(self, endpoint, **f):
        self.calls.append(endpoint)
        if endpoint == "accounts":
            return {"accounts": {"flex": dict(availableMargin=52.5, marginEquity=52.7, maintenanceMargin=.1)}}
        if endpoint == "openpositions":
            own = dict(symbol="PF_XBTUSD", side="long" if self.position > 0 else "short",
                       size=abs(self.position), price=self.entry)
            if self.leverage:
                own["maxFixedLeverage"] = self.leverage
            return {"openPositions": ([own] if self.position else []) + self.extra}
        if endpoint == "openorders":
            return {"openOrders": list(self.orders)}
        if endpoint == "fills":
            return {"fills": self.fills}
        if endpoint == "cancelorder":
            self.orders = [o for o in self.orders if o["order_id"] != f["order_id"]]
            return {"cancelStatus": {"status": "cancelled"}}
        assert (f["reduceOnly"], f["triggerSignal"]) == ("true", "mark")
        self.orders.append(dict(order_id="id-" + f["cliOrdId"], cliOrdId=f["cliOrdId"], symbol=f["symbol"],
                                side=f["side"], orderType={"stp": "stop"}.get(f["orderType"], f["orderType"]),
                                unfilledSize=float(f["size"]), stopPrice=float(f["stopPrice"]), reduceOnly=True))
        return {"sendStatus": {"status": "placed", "order_id": self.orders[-1]["order_id"]}}

    def trigger(self, kind="stop", **ids):
        order = next(o for o in self.orders if o["orderType"] == kind)
        self.orders.remove(order)
        self.position = 0
        self.fills = [dict(symbol=order["symbol"], side=order["side"], size=order["unfilledSize"],
                           price=order["stopPrice"], fillTime="2999-01-01T00:00:00.000Z",
                           order_id=ids.get("order_id", order["order_id"]))]


class Exits(unittest.TestCase):
    def setUp(self):
        self.db = connect(self)
        self.kraken = Exchange()
        for target, new in (("broker.futures", self.kraken), ("notify.send", None)):
            mock = patch("astra.live." + target, **({"side_effect": new} if new else {}))
            mock.start()
            self.addCleanup(mock.stop)
        self.volatility(.02)

    def volatility(self, sigma):
        with self.db.transaction():
            self.db.execute("DELETE FROM samples")
            self.db.execute("INSERT INTO samples VALUES(1,%s)",
                               (json.dumps({"signals": {"BTC": {"sigma": sigma}}}),))

    def hold(self, size, day=1, asset="BTC"):
        if asset == "BTC":
            self.kraken.position = size
        with self.db.transaction():
            self.db.execute("INSERT INTO intents VALUES(%s,%s,%s,%s,'filled','x')",
                            (day, asset, f"{asset}{day}", json.dumps({"after": str(size)})))

    def protect(self):
        live.protect(self.db)

    def resting(self):
        return {o["orderType"]: (o["side"], o["unfilledSize"], o["stopPrice"]) for o in self.kraken.orders}

    def test_one_stop_and_one_take_profit(self):
        self.hold(-.0001)
        self.protect()
        self.protect()
        self.assertEqual(len(self.kraken.orders), 2)
        self.assertEqual(self.resting(), {"stop": ("buy", .0001, 52391), "take_profit": ("buy", .0001, 42689)})
        live.reconcile(self.db, live.account())  # our exits are not foreign orders
        n = live.number
        self.assertEqual(live.wanted_exits("BTC", n(".0002"), n(50000), n(".02")),
                         ("sell", n(".0002"), {"stop": n(46000), "take": n(56000)}))

    def test_prices_follow_volatility(self):
        self.hold(-.0001)
        self.protect()
        self.volatility(.0201)  # tiny change: leave the orders alone
        self.kraken.calls.clear()
        self.protect()
        self.assertNotIn("sendorder", self.kraken.calls)
        self.volatility(.028)
        self.protect()
        self.assertEqual(len(self.kraken.orders), 2)
        self.assertEqual((self.resting()["stop"][2], self.resting()["take_profit"][2]), (53943, 40360))
        self.volatility(None)  # unreadable: keep what is resting
        self.kraken.calls.clear()
        self.protect()
        self.assertNotIn("sendorder", self.kraken.calls)

    def test_stop_stays_inside_isolated_liquidation(self):
        n = live.number
        price = live.wanted_exits("BTC", n("-.0001"), n(48510), n(".0341"), n("5.1"))[2]["stop"]
        self.assertEqual(price, 54179)
        self.assertLess(price, 55596)  # Kraken's own liquidation price for this position
        self.assertEqual(live.wanted_exits("BTC", n("-.0001"), n(48510), n(".0341"))[2]["stop"], 54331)
        with self.assertRaisesRegex(broker.Blocked, "leverage"):
            live.wanted_exits("BTC", n("-.0001"), n(48510), n(".0341"), n(25))
        self.hold(-.0001)
        self.kraken.leverage = 5.1
        self.volatility(.0341)
        self.protect()
        self.assertEqual(self.resting()["stop"][2], 54179)

    def test_replaced_before_cancel_and_removed_when_flat(self):
        self.hold(-.0001)
        self.protect()
        self.hold(-.0002, day=2)
        self.kraken.calls.clear()
        self.protect()
        self.assertLess(self.kraken.calls.index("sendorder"), self.kraken.calls.index("cancelorder"))
        self.assertEqual([o["unfilledSize"] for o in self.kraken.orders], [.0002, .0002])
        self.hold(0, day=3)
        self.protect()
        self.assertEqual(self.kraken.orders, [])

    def test_trigger_while_offline_is_journaled_and_blocks_reentry_today(self):
        for kind in ("stop", "take_profit"):
            for ids in ({}, {"order_id": "new-id"}):  # same or new exchange ID
                with self.subTest(kind=kind, ids=ids):
                    self.db.execute("DELETE FROM intents; DELETE FROM stops")
                    self.hold(-.0001)
                    self.protect()
                    self.kraken.trigger(kind, **ids)
                    with self.assertRaisesRegex(broker.Blocked, "drift"):
                        live.reconcile(self.db, live.account())
                    self.protect()
                    self.assertEqual(self.kraken.orders, [])  # the other exit is removed
                    live.reconcile(self.db, live.account())
                    label = {"stop": "STOP LOSS", "take_profit": "TAKE PROFIT"}[kind]
                    self.assertIn(label + " eseguito", self.db.execute(
                        "SELECT message FROM events ORDER BY ts DESC LIMIT 1").fetchone()[0])
                    with self.assertRaisesRegex(broker.Blocked, "Exit executed"):
                        live.plan_for_day(self.db, int(time.time()), "BTC", None, None, None)
                    self.hold(-.0002, day=2)  # a later entry starts from its own size
                    live.reconcile(self.db, live.account())
                    self.kraken.position, self.kraken.orders, self.kraken.fills = 0, [], []

    def test_manual_close_is_not_mistaken_for_an_exit(self):
        self.hold(-.0001)
        self.protect()
        self.kraken.trigger(order_id="manual")
        self.kraken.fills[0]["price"] = 48600
        self.protect()
        with self.assertRaisesRegex(broker.Blocked, "drift"):
            live.reconcile(self.db, live.account())

    def test_retired_asset_is_ignored(self):
        self.hold(-.0001)
        self.hold(-.001, asset="ETH")  # journaled earlier, since closed by hand
        with self.db.transaction():
            self.db.execute("INSERT INTO stops VALUES('astra-stop-ETH-1','ETH','buy','0.001','1840.3',"
                            "'2026','id','open',NULL,NULL,NULL)")
        self.protect()
        live.reconcile(self.db, live.account())
        self.assertEqual(self.db.execute("SELECT status FROM stops WHERE asset='ETH'").fetchone()[0], "gone")
        self.kraken.extra = [dict(symbol="PF_ETHUSD", side="long", size=.001, price=1500)]
        self.protect()
        self.assertEqual({o["symbol"] for o in self.kraken.orders}, {"PF_XBTUSD"})

    def test_externally_cancelled_exits_are_restored(self):
        self.hold(-.0001)
        self.protect()
        self.kraken.orders.clear()
        self.protect()
        self.assertEqual(len(self.kraken.orders), 2)

    def test_exits_run_while_paused_or_failing(self):
        self.hold(-.0001)
        store.pause(self.db, "live", True)
        live.cycle(self.db)
        self.assertEqual(len(self.kraken.orders), 2)

    def fresh_journal(self):
        self.db.execute("DELETE FROM intents; DELETE FROM stops")
        live.adopt(self.db, live.account())

    def fill(self, client, at="2026-12-28T15:01:32.894Z", side="sell"):
        return dict(symbol="PF_XBTUSD", side=side, size=.0001, price=48510, fillTime=at,
                    order_id="id", cliOrdId=client)

    def test_empty_journal_adopts_our_own_position(self):
        self.hold(-.0001)
        self.protect()
        for order in self.kraken.orders:
            order["receivedTime"] = "2026-12-28T15:14:13.638599541Z"
        day = 20815
        self.kraken.fills = [self.fill(live.client_id(day, "BTC"))]
        # The ID Kraken holds for the first real order.
        self.assertEqual(live.client_id(day, "BTC"), "c4b1dcdc-5a51-5d27-8b0f-05792cca2e2f")
        self.fresh_journal()
        live.reconcile(self.db, live.account())
        with self.assertRaisesRegex(broker.Blocked, "Already submitted"):
            live.plan_for_day(self.db, day * 86400, "BTC", None, None, None)
        self.assertIn("48510", live.report(self.db, {}, "/ordini"))
        self.kraken.calls.clear()
        live.adopt(self.db, live.account())  # never touches an existing journal
        self.assertNotIn("fills", self.kraken.calls)
        self.protect()
        self.assertNotIn("sendorder", self.kraken.calls)  # exits recognised, not duplicated
        self.kraken.trigger()
        self.protect()
        live.reconcile(self.db, live.account())  # adopted exits settle like native ones

    def test_adoption_refuses_positions_changed_by_hand(self):
        self.kraken.position = -.0001
        ours = self.fill(live.client_id(20815, "BTC"))
        manual = self.fill(None, "2026-12-28T16:00:00.000Z")
        for fills in ([], [manual], [manual, ours]):
            with self.subTest(fills=len(fills)):
                self.kraken.fills = fills
                self.fresh_journal()
                with self.assertRaisesRegex(broker.Blocked, "drift"):
                    live.reconcile(self.db, live.account())
        self.kraken.position = 0  # closed since: only the day stays spent
        self.fresh_journal()
        live.reconcile(self.db, live.account())
        with self.assertRaisesRegex(broker.Blocked, "Already submitted"):
            live.plan_for_day(self.db, 20815 * 86400, "BTC", None, None, None)

    def test_foreign_orders_still_block(self):
        self.kraken.orders = [dict(order_id="x", symbol="PF_XBTUSD", reduceOnly=True)]
        with self.assertRaisesRegex(broker.Blocked, "Open orders"):
            live.reconcile(self.db, live.account())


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
        db = connect(self)
        actual = dict(sizes={"BTC": live.number(".0001"), "ETH": live.number(0)}, orders=0,
                      equity=live.number("52.7"), margin=live.number("51.7"), maintenance=live.number(".24"))
        with patch("astra.live.paused", return_value=False):
            self.assertIn("Margine libero: 51.70", live.report(db, actual, "/status"))
            self.assertIn("BTC +0.0001", live.report(db, actual, "/status"))
            self.assertIn("/segnali", live.report(db, actual, "/help"))
            self.assertIn("Nessun ordine", live.report(db, actual, "/ordini"))
        self.assertIsNone(live.report(db, actual, "/ignota"))
        sent = []
        inbox = [{"update_id": i, "message": {"chat": {"id": chat, "type": kind},
                                              "from": {"id": sender}, "text": cmd}}
                 for i, (chat, sender, kind, cmd) in enumerate([
                     (8, 8, "private", "/status"), (5, 8, "private", "/riprendi"),
                     (5, 5, "group", "/pausa"), (5, 5, "private", "/help")], 1)]
        commands = []
        def fake_api(token, method, **payload):
            if method == "getUpdates":
                if not inbox:
                    raise KeyboardInterrupt
                return {"ok": True, "result": [inbox.pop(0)]}
            sent.append((method, payload))
            return {"ok": True}
        with patch("astra.telegram.api", side_effect=fake_api), patch.object(threading, "Thread") as thread:
            telegram.poll("tok", "5", lambda c: commands.append(c) or "answer")
            with self.assertRaises(KeyboardInterrupt):
                thread.call_args.kwargs["target"]()
        self.assertEqual(commands, ["/help"])
        self.assertEqual(sent, [("sendMessage", {"chat_id": 5, "text": "answer"})])


class Answers(unittest.TestCase):
    def test_pause_commands_reach_the_trading_loop(self):
        dsn = schema(self)
        db = store.connect(dsn)
        self.addCleanup(db.close)
        real = store.connect
        with patch("astra.live.store.connect", side_effect=lambda **kw: real(dsn, **kw)), \
             patch("astra.live.account", return_value={}):
            live.answer("/pausa")
            with self.assertRaisesRegex(broker.Blocked, "Paused"):
                live.snapshot_for_review(db)
            live.answer("/riprendi")
            self.assertFalse(live.paused(db))
            self.assertIn("Nessun ordine", live.answer("/ordini"))
