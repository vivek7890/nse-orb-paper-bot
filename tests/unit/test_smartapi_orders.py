"""SmartAPI order adapter: wire format, outcome classification, order book, positions."""

import io
import json
import time
import unittest
import urllib.error
from decimal import Decimal as D
from unittest import mock

from trading_bot.brokers.interfaces import BrokerEnvironment, SubmissionOutcome
from trading_bot.brokers.smartapi import client as client_mod
from trading_bot.brokers.smartapi.client import SmartApiCredentials, SmartApiError
from trading_bot.brokers.smartapi.instruments import ResolvedInstrument
from trading_bot.brokers.smartapi.orders import AngelOneAdapter, SmartApiTradingClient, parse_order_report
from trading_bot.config.settings import AppSettings
from trading_bot.domain import ManualClock, OrderType, ProductType, Side, SignalIntent
from trading_bot.domain.errors import LiveTradingDisabledError
from trading_bot.domain.order import OrderStatus
from trading_bot.execution.kill_switch import InMemoryKillSwitch
from trading_bot.execution.service import ExecutionService
from trading_bot.orders.manager import OrderManager
from trading_bot.positions.tracker import PositionTracker
from trading_bot.risk.engine import RiskEngine
from trading_bot.strategies.orb import OpeningRangeBreakout

from .helpers import NOW, RELIANCE, TCS, entry_request, session

CREDS = SmartApiCredentials("key123", "A123", "1234", "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ")
RESOLVED = [ResolvedInstrument(RELIANCE, "2885"), ResolvedInstrument(TCS, "11536")]


class _Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _env(status, data=None, message="", code=""):
    return _Resp(json.dumps({"status": status, "message": message, "errorcode": code, "data": data}).encode())


def _ok(data):
    return _env(True, data, "SUCCESS")


def stop_request(trigger="1002"):
    import dataclasses

    return dataclasses.replace(entry_request(), order_type=OrderType.STOP_MARKET, trigger_price=D(trigger))


def login():
    return _ok({"jwtToken": "J1", "refreshToken": "R", "feedToken": "F1"})


class _Wire(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.replies = []

        def fake_urlopen(req, timeout, context):
            body = json.loads(req.data) if req.data else None
            self.calls.append((req.get_method(), req.full_url, dict(req.header_items()), body))
            r = self.replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r

        p = mock.patch.object(client_mod.urllib.request, "urlopen", fake_urlopen)
        p.start()
        self.addCleanup(p.stop)
        self.client = SmartApiTradingClient(CREDS, min_relogin_interval=0)
        self.broker = AngelOneAdapter(self.client, RESOLVED)


class SessionTests(_Wire):
    def test_login_sends_client_code_pin_and_totp(self):
        self.replies = [login()]
        with mock.patch.object(client_mod, "totp", return_value="654321") as gen:
            self.broker.login()
        gen.assert_called_once_with(CREDS.totp_secret)
        method, url, headers, body = self.calls[0]
        self.assertTrue(url.endswith("/rest/auth/angelbroking/user/v1/loginByPassword"))
        self.assertEqual(body, {"clientcode": "A123", "password": "1234", "totp": "654321"})
        self.assertNotIn("Authorization", headers)
        self.assertEqual(headers["X-privatekey"], "key123")
        self.assertTrue(self.broker.is_logged_in)

    def test_real_totp_is_six_digits_for_now(self):
        self.replies = [login()]
        self.broker.login()
        code = self.calls[0][3]["totp"]
        self.assertRegex(code, r"^\d{6}$")
        now = time.time()  # either side of a 30 s boundary
        self.assertIn(code, {client_mod.totp(CREDS.totp_secret, at=t) for t in (now - 30, now)})

    def test_invalid_totp_raises_and_stays_logged_out(self):
        self.replies = [_env(False, None, "Invalid totp", "AB1050")]
        with self.assertRaises(SmartApiError) as cm:
            self.broker.login()
        self.assertEqual(cm.exception.code, "AB1050")
        self.assertFalse(self.broker.is_logged_in)

    def test_context_manager_logs_in_and_out(self):
        self.replies = [login(), _ok([]), _ok(None)]
        with self.broker as b:
            self.assertEqual(b.list_order_reports(), [])
        self.assertFalse(self.broker.is_logged_in)
        self.assertTrue(self.calls[-1][1].endswith("/rest/secure/angelbroking/user/v1/logout"))
        self.assertEqual(len(self.calls), 3)  # login, order book, logout

    def test_order_lifecycle_place_status_cancel(self):
        row = {"orderid": "B9", "status": "open", "filledshares": "0", "ordertag": "ORD-000002"}
        self.replies = [login(), _ok({"orderid": "B9"}), _ok([row]), _ok({"orderid": "B9"}),
                        _ok([{**row, "status": "cancelled"}])]
        self.broker.login()
        self.assertEqual(self.broker.place_order("ORD-000002", entry_request()).broker_order_id, "B9")
        self.assertIs(self.broker.get_order_status("B9").status, OrderStatus.ACKNOWLEDGED)
        self.assertIs(self.broker.cancel_order("ORD-000002", "B9").outcome, SubmissionOutcome.ACCEPTED)
        self.assertIs(self.broker.get_order_status("B9").status, OrderStatus.CANCELLED)

    def test_book_names_and_health(self):
        self.assertEqual(AngelOneAdapter.order_book, AngelOneAdapter.list_order_reports)
        self.assertEqual(AngelOneAdapter.position_book, AngelOneAdapter.get_positions)
        self.assertEqual(self.broker.name, "angel_one")
        self.assertFalse(self.broker.health_check())  # not logged in: no request made
        self.assertEqual(self.calls, [])
        self.replies = [login(), _ok(None), _env(False, None, "Something went wrong", "AB1004")]
        self.broker.login()
        self.assertTrue(self.broker.health_check())
        self.assertFalse(self.broker.health_check())

    def test_public_ip_from_env(self):
        env = {"ANGEL_API_KEY": "key123", "ANGEL_CLIENT_CODE": "A123", "ANGEL_PIN": "1234",
               "ANGEL_TOTP_SECRET": CREDS.totp_secret, "ANGEL_PUBLIC_IP": "203.0.113.7"}
        b = AngelOneAdapter.from_env(env, RESOLVED)
        self.replies = [login()]
        b.login()
        self.assertEqual(self.calls[0][2]["X-clientpublicip"], "203.0.113.7")
        with self.assertRaises(SmartApiError):
            AngelOneAdapter.from_env({**env, "ANGEL_PUBLIC_IP": "my-box"}, RESOLVED)

    def test_from_env(self):
        with self.assertRaises(SmartApiError):
            AngelOneAdapter.from_env({}, RESOLVED)
        env = {"ANGEL_API_KEY": "key123", "ANGEL_CLIENT_CODE": "A123", "ANGEL_PIN": "1234",
               "ANGEL_TOTP_SECRET": CREDS.totp_secret}
        b = AngelOneAdapter.from_env(env, RESOLVED)
        self.assertFalse(b.is_logged_in)  # does not log in by itself
        for secret in ("key123", "1234", CREDS.totp_secret):
            self.assertNotIn(secret, repr(b))


class PlaceOrderTests(_Wire):
    def test_market_buy_wire_format(self):
        self.replies = [login(), _ok({"script": "RELIANCE-EQ", "orderid": "201020000000080", "uniqueorderid": "u1"})]
        r = self.broker.submit_order("ORD-000001", entry_request(quantity=7))
        self.assertIs(r.outcome, SubmissionOutcome.ACCEPTED)
        self.assertEqual(r.broker_order_id, "201020000000080")
        method, url, headers, body = self.calls[1]
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/rest/secure/angelbroking/order/v1/placeOrder"))
        self.assertEqual(headers["Authorization"], "Bearer J1")
        self.assertEqual(body, {
            "variety": "NORMAL", "tradingsymbol": "RELIANCE-EQ", "symboltoken": "2885", "transactiontype": "BUY",
            "exchange": "NSE", "ordertype": "MARKET", "producttype": "INTRADAY", "duration": "DAY", "price": "0",
            "triggerprice": "0", "squareoff": "0", "stoploss": "0", "quantity": "7", "ordertag": "ORD-000001",
        })

    def test_limit_and_stop_mapping(self):
        b = self.broker
        lim = b.order_body("ORD-1", entry_request(order_type=OrderType.LIMIT, limit="1001.5"))
        self.assertEqual((lim["variety"], lim["ordertype"], lim["price"]), ("NORMAL", "LIMIT", "1001.5"))
        stp = b.order_body("ORD-2", stop_request())
        self.assertEqual((stp["variety"], stp["ordertype"], stp["triggerprice"]), ("STOPLOSS", "STOPLOSS_MARKET", "1002"))

    def test_session_expiry_is_rejected_not_retried(self):
        expired = _env(False, None, "Invalid Token", "AG8001")
        self.replies = [login(), expired]
        r = self.broker.submit_order("ORD-000001", entry_request())
        self.assertIs(r.outcome, SubmissionOutcome.REJECTED)
        self.assertEqual(len(self.calls), 2)  # login + one placeOrder; no re-login, no repeat

    def test_broker_rejection(self):
        self.replies = [login(), _env(False, None, "Insufficient funds", "AB4036")]
        r = self.broker.submit_order("ORD-000001", entry_request())
        self.assertIs(r.outcome, SubmissionOutcome.REJECTED)
        self.assertIn("Insufficient funds", r.message)

    def test_unknown_outcomes_are_ambiguous_and_sent_once(self):
        cases = {
            "timeout": TimeoutError("read timed out"),
            "transport": urllib.error.URLError("reset"),
            "http500": urllib.error.HTTPError("u", 502, "bad gateway", {}, io.BytesIO(b"<html>")),
            "garbage": _Resp(b"<html>oops</html>"),
            "generic": _env(False, None, "Something Went Wrong, Please Try After Sometime", "AB1004"),
            "no_orderid": _ok({"script": "RELIANCE-EQ"}),
            "null_data": _ok(None),
        }
        for name, reply in cases.items():
            with self.subTest(name):
                self.calls.clear()
                self.client = SmartApiTradingClient(CREDS, min_relogin_interval=0)
                self.broker = AngelOneAdapter(self.client, RESOLVED)
                self.replies = [_ok({"jwtToken": "J1", "feedToken": "F"}), reply]
                r = self.broker.submit_order("ORD-000001", entry_request())
                self.assertIs(r.outcome, SubmissionOutcome.AMBIGUOUS, r.message)
                self.assertEqual(len(self.calls), 2)

    def test_unsendable_orders_rejected_locally(self):
        from trading_bot.domain import Exchange, Instrument, Segment

        unknown = Instrument("INFY", Exchange.NSE, Segment.CASH_EQUITY)
        for oid, req in [("ORD-1", entry_request(instrument=unknown)),
                         ("ORD-THIS-ID-IS-WAY-TOO-LONG", entry_request()),
                         ("ORD_1", entry_request())]:
            with self.subTest(oid):
                r = self.broker.submit_order(oid, req)
                self.assertIs(r.outcome, SubmissionOutcome.REJECTED)
        self.assertEqual(self.calls, [])

    def test_reused_tag_refused(self):
        self.replies = [login(), _ok({"orderid": "1"})]
        self.broker.submit_order("ORD-000001", entry_request())
        r = self.broker.submit_order("ORD-000001", entry_request())
        self.assertIs(r.outcome, SubmissionOutcome.REJECTED)
        self.assertEqual(len(self.calls), 2)

    def test_brief_aliases(self):
        self.assertEqual(AngelOneAdapter.place_order, AngelOneAdapter.submit_order)
        self.assertEqual(AngelOneAdapter.get_order_status, AngelOneAdapter.get_order_report)


class CancelTests(_Wire):
    def test_cancel_uses_variety_of_placed_order(self):
        self.replies = [login(), _ok({"orderid": "B1"}), _ok({"orderid": "B1"})]
        self.broker.submit_order("ORD-1", stop_request())
        r = self.broker.cancel_order("ORD-1", "B1")
        self.assertIs(r.outcome, SubmissionOutcome.ACCEPTED)
        method, url, _, body = self.calls[2]
        self.assertTrue(url.endswith("/order/v1/cancelOrder"))
        self.assertEqual(body, {"variety": "STOPLOSS", "orderid": "B1"})

    def test_cancel_rejected(self):
        self.replies = [login(), _env(False, None, "Order already completed", "AB4008")]
        self.assertIs(self.broker.cancel_order("ORD-1", "B9").outcome, SubmissionOutcome.REJECTED)


class OrderBookTests(_Wire):
    ROW = {"orderid": "B1", "status": "complete", "filledshares": "7", "unfilledshares": "0",
           "averageprice": 1012.35, "text": "", "ordertag": "ORD-000001", "tradingsymbol": "RELIANCE-EQ"}

    def test_status_mapping(self):
        cases = [("complete", "7", OrderStatus.FILLED), ("rejected", "0", OrderStatus.REJECTED),
                 ("cancelled", "0", OrderStatus.CANCELLED), ("open", "0", OrderStatus.ACKNOWLEDGED),
                 ("open", "3", OrderStatus.PARTIALLY_FILLED), ("trigger pending", "0", OrderStatus.ACKNOWLEDGED),
                 ("validation pending", "0", OrderStatus.SUBMITTED), ("cancel pending", "0", OrderStatus.CANCEL_PENDING),
                 ("something new", "0", OrderStatus.UNKNOWN), ("Complete", "7", OrderStatus.FILLED)]
        for raw, filled, want in cases:
            with self.subTest(raw):
                r = parse_order_report({**self.ROW, "status": raw, "filledshares": filled}, {})
                self.assertIs(r.status, want)

    def test_list_and_get_via_get_request(self):
        self.replies = [login(), _ok([self.ROW, {"junk": 1}]), _ok([self.ROW])]
        reports = self.broker.list_order_reports()
        self.assertEqual(len(reports), 1)
        r = reports[0]
        self.assertEqual((r.broker_order_id, r.filled_quantity, r.average_price, r.client_reference),
                         ("B1", 7, D("1012.35"), "ORD-000001"))
        method, url, _, body = self.calls[1]
        self.assertEqual((method, body), ("GET", None))
        self.assertTrue(url.endswith("/order/v1/getOrderBook"))
        self.assertEqual(self.broker.get_order_report("B1").status, OrderStatus.FILLED)

    def test_empty_book_is_null(self):
        self.replies = [login(), _ok(None)]
        self.assertEqual(self.broker.list_order_reports(), [])

    def test_reads_relogin_once(self):
        self.replies = [login(), _env(False, None, "Invalid Token", "AG8001"), _ok({"jwtToken": "J2", "feedToken": "F"}),
                        _ok([])]
        self.assertEqual(self.broker.list_order_reports(), [])
        self.assertEqual(self.calls[3][2]["Authorization"], "Bearer J2")


class PositionTests(_Wire):
    def row(self, **kw):
        base = {"exchange": "NSE", "symboltoken": "2885", "tradingsymbol": "RELIANCE-EQ", "producttype": "INTRADAY",
                "netqty": "7", "buyavgprice": "1012.35", "sellavgprice": "0", "avgnetprice": "1012.35"}
        return {**base, **kw}

    def test_long_flat_and_unmanaged(self):
        self.replies = [login(), _ok([
            self.row(),
            self.row(symboltoken="11536", tradingsymbol="TCS-EQ", netqty="0", buyavgprice="3000", sellavgprice="3010"),
            self.row(symboltoken="1594", tradingsymbol="INFY-EQ", netqty="5"),
        ])]
        ps = self.broker.get_positions()
        self.assertEqual([(p.instrument.symbol, p.quantity, p.average_price, p.product) for p in ps],
                         [("RELIANCE", 7, D("1012.35"), ProductType.INTRADAY), ("TCS", 0, D("0"), ProductType.INTRADAY)])
        self.assertEqual(self.broker.unmanaged_positions, [{"symbol": "INFY-EQ", "netqty": 5}])
        self.assertTrue(self.calls[1][1].endswith("/order/v1/getPosition"))

    def test_short_uses_sell_average(self):
        self.replies = [login(), _ok([self.row(netqty="-3", sellavgprice="1020")])]
        (p,) = self.broker.get_positions()
        self.assertEqual((p.quantity, p.average_price), (-3, D("1020")))

    def test_malformed_rows_raise_rather_than_look_flat(self):
        for bad in (self.row(netqty="x"), self.row(producttype="MARGIN"),
                    self.row(buyavgprice="0", avgnetprice=None), "junk"):
            with self.subTest(bad=bad):
                self.client = SmartApiTradingClient(CREDS)
                self.broker = AngelOneAdapter(self.client, RESOLVED)
                self.replies = [login(), _ok([bad])]
                with self.assertRaises(SmartApiError):
                    self.broker.get_positions()

    def test_no_positions_is_null(self):
        self.replies = [login(), _ok(None)]
        self.assertEqual(list(self.broker.get_positions()), [])


class LiveStillRefusedTests(unittest.TestCase):
    def test_broker_declares_live_and_service_refuses_it(self):
        broker = AngelOneAdapter(SmartApiTradingClient(CREDS), RESOLVED)
        self.assertIs(broker.environment, BrokerEnvironment.LIVE)
        clock = ManualClock(NOW)
        with self.assertRaises(LiveTradingDisabledError):
            ExecutionService(settings=AppSettings(), session=session(), instrument=RELIANCE,
                             strategy=OpeningRangeBreakout(), risk_engine=RiskEngine(AppSettings().risk),
                             order_manager=OrderManager(clock), position_tracker=PositionTracker(), executor=broker,
                             kill_switch=InMemoryKillSwitch(), clock=clock)

    def test_paper_runner_never_imports_order_adapter(self):
        import ast
        from pathlib import Path

        # Concrete adapters are reachable only via brokers/adapter.py (BrokerAdapter). BrokerAdapter is
        # imported only by app/cli.py (read-only ``check``), runners/main.py (builds it, never hands it to
        # the bot) and the dashboard (display names). The trading path never imports either.
        root = Path(__file__).resolve().parents[2] / "src" / "trading_bot"
        adapter_users, registry_users = set(), set()
        for f in root.rglob("*.py"):
            rel = f.relative_to(root).as_posix()
            for node in ast.walk(ast.parse(f.read_text())):
                if isinstance(node, ast.ImportFrom) and node.module:
                    if node.module.endswith(("smartapi.orders", "fivepaisa.adapter")):
                        adapter_users.add(rel)
                    if node.module.endswith("brokers.adapter"):
                        registry_users.add(rel)
        self.assertEqual(adapter_users, {"brokers/adapter.py"})
        self.assertEqual(registry_users, {"app/cli.py", "runners/main.py", "dashboard/app.py"})


if __name__ == "__main__":
    unittest.main()
