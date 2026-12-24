"""5paisa adapter: TOTP login, wire format, outcome classification, order book, positions, config selection."""

import dataclasses
import io
import json
import unittest
import urllib.error
from decimal import Decimal as D
from unittest import mock

from trading_bot.brokers.fivepaisa import client as fp_client
from trading_bot.brokers.fivepaisa.adapter import FivePaisaAdapter, fivepaisa_status
from trading_bot.brokers.fivepaisa.client import FivePaisaClient, FivePaisaCredentials, FivePaisaError
from trading_bot.brokers.interfaces import BrokerEnvironment, SubmissionOutcome
from trading_bot.brokers.adapter import BrokerAdapter
from trading_bot.brokers.smartapi.instruments import ResolvedInstrument
from trading_bot.brokers.smartapi.orders import AngelOneAdapter
from trading_bot.config.settings import AppSettings
from trading_bot.domain import ManualClock, OrderType, ProductType, Side
from trading_bot.domain.errors import ConfigurationError, LiveTradingDisabledError
from trading_bot.domain.order import OrderStatus
from trading_bot.execution.kill_switch import InMemoryKillSwitch
from trading_bot.execution.service import ExecutionService
from trading_bot.orders.manager import OrderManager
from trading_bot.positions.tracker import PositionTracker
from trading_bot.risk.engine import RiskEngine
from trading_bot.strategies.orb import OpeningRangeBreakout

from .helpers import NOW, RELIANCE, TCS, entry_request, session

SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
CREDS = FivePaisaCredentials("UKEY", "EKEY", "UID9", "5055", "4321", SECRET)
ENV = {"FIVEPAISA_USER_KEY": "UKEY", "FIVEPAISA_ENCRYPTION_KEY": "EKEY", "FIVEPAISA_USER_ID": "UID9",
       "FIVEPAISA_CLIENT_CODE": "5055", "FIVEPAISA_PIN": "4321", "FIVEPAISA_TOTP_SECRET": SECRET}
RESOLVED = [ResolvedInstrument(RELIANCE, "2885"), ResolvedInstrument(TCS, "11536")]


class _Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def body(**b):
    return _Resp(json.dumps({"head": {"status": "0"}, "body": b}).encode())


def http_error(code, payload=b"{}"):
    return urllib.error.HTTPError("https://openapi.5paisa.com/x", code, "err", {}, io.BytesIO(payload))


LOGIN = [lambda: body(Status=0, Message="Success", RequestToken="RT1"),
         lambda: body(Status=0, Message="Success", AccessToken="AT1", ClientCode="5055")]


class _Wire(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.replies = []

        def urlopen(req, timeout, context):
            self.assertTrue(context.check_hostname)  # TLS verification stays on
            self.calls.append((req.full_url, {k.lower(): v for k, v in req.header_items()}, json.loads(req.data)))
            r = self.replies.pop(0)
            r = r() if callable(r) else r
            if isinstance(r, Exception):
                raise r
            return r

        self.client = FivePaisaClient(CREDS, urlopen=urlopen, min_relogin_interval=0)
        self.broker = FivePaisaAdapter(self.client, RESOLVED)

    def login(self):
        self.replies = list(LOGIN) + self.replies
        self.broker.login()
        del self.calls[:2]


class SessionTests(_Wire):
    def test_totp_login_flow(self):
        self.replies = list(LOGIN)
        with mock.patch.object(fp_client, "totp", return_value="123456") as gen:
            self.broker.login()
        gen.assert_called_once_with(SECRET)
        (url1, h1, b1), (url2, h2, b2) = self.calls
        self.assertTrue(url1.endswith("/VendorsAPI/Service1.svc/TOTPLogin"))
        self.assertEqual(b1, {"head": {"Key": "UKEY"}, "body": {"Email_ID": "5055", "TOTP": "123456", "PIN": "4321"}})
        self.assertNotIn("authorization", h1)
        self.assertTrue(url2.endswith("/GetAccessToken"))
        self.assertEqual(b2["body"], {"RequestToken": "RT1", "EncryKey": "EKEY", "UserId": "UID9"})
        self.assertTrue(self.broker.is_logged_in)

    def test_bad_totp_refused(self):
        self.replies = [body(Status=2, Message="Invalid TOTP")]
        with self.assertRaises(FivePaisaError) as cm:
            self.broker.login()
        self.assertIn("Invalid TOTP", str(cm.exception))
        self.assertTrue(cm.exception.is_auth_error)
        self.assertFalse(self.broker.is_logged_in)

    def test_access_token_refused(self):
        self.replies = [LOGIN[0](), body(Status=1, Message="Invalid Encryption Key")]
        with self.assertRaises(FivePaisaError):
            self.broker.login()
        self.assertFalse(self.broker.is_logged_in)

    def test_context_manager_and_secrets_hidden(self):
        self.replies = list(LOGIN) + [body(Status=0, OrderBookDetail=[])]
        with self.broker as b:
            self.assertEqual(b.order_book(), [])
        self.assertFalse(self.broker.is_logged_in)
        for text in (repr(self.broker), repr(self.client), repr(CREDS)):
            for secret in ("UKEY", "EKEY", "4321", SECRET, "AT1"):
                self.assertNotIn(secret, text)

    def test_from_env_and_broker_adapter(self):
        with self.assertRaises(FivePaisaError):
            FivePaisaAdapter.from_env({}, RESOLVED)
        self.assertIsInstance(BrokerAdapter("fivepaisa", ENV, RESOLVED)._broker, FivePaisaAdapter)
        angel_env = {"ANGEL_API_KEY": "k", "ANGEL_CLIENT_CODE": "c", "ANGEL_PIN": "1", "ANGEL_TOTP_SECRET": SECRET}
        self.assertIsInstance(BrokerAdapter("angel_one", angel_env, RESOLVED)._broker, AngelOneAdapter)
        with self.assertRaises(NotImplementedError):
            BrokerAdapter("zerodha", ENV, RESOLVED)

    def test_reads_relogin_once_on_auth_error(self):
        self.login()
        self.replies = [http_error(401)] + list(LOGIN) + [body(Status=0, NetPositionDetail=[])]
        self.assertEqual(self.broker.position_book(), [])
        self.assertEqual(len(self.calls), 4)


class PlaceOrderTests(_Wire):
    def test_market_mis_buy_wire_format(self):
        self.login()
        self.replies = [body(Status=0, Message="Success", BrokerOrderID=448100, ExchOrderID="0", RMSResponseCode=0)]
        r = self.broker.place_order("ORD-000001", entry_request(quantity=7))
        self.assertIs(r.outcome, SubmissionOutcome.ACCEPTED)
        self.assertEqual(r.broker_order_id, "448100")
        url, headers, sent = self.calls[0]
        self.assertTrue(url.endswith("/V1/PlaceOrderRequest"))
        self.assertEqual(headers["authorization"], "Bearer AT1")
        self.assertEqual(headers["5paisa-api-uid"], fp_client.API_UID)
        self.assertEqual(sent, {"head": {"key": "UKEY"}, "body": {
            "ClientCode": "5055", "Exchange": "N", "ExchangeType": "C", "ScripCode": 2885, "OrderType": "B", "Qty": 7,
            "Price": 0, "StopLossPrice": 0, "DisQty": 0, "IsIntraday": True, "iOrderValidity": 0, "AHPlaced": "N",
            "RemoteOrderID": "ORD-000001"}})

    def test_limit_and_stop_limit(self):
        lim = self.broker.order_body("ORD-1", entry_request(order_type=OrderType.LIMIT, limit="1001.55"))
        self.assertEqual((lim["Price"], lim["StopLossPrice"]), (1001.55, 0))
        sl = dataclasses.replace(entry_request(order_type=OrderType.LIMIT, limit="995"), side=Side.SELL,
                                 order_type=OrderType.STOP_LIMIT, trigger_price=D("996"))
        b = self.broker.order_body("ORD-2", sl)
        self.assertEqual((b["OrderType"], b["Price"], b["StopLossPrice"]), ("S", 995, 996))

    def test_refused_locally_before_any_request(self):
        cases = [
            ("ORD-1", dataclasses.replace(entry_request(), product=ProductType.DELIVERY), "intraday"),
            ("ORD-2", dataclasses.replace(entry_request(), order_type=OrderType.STOP_MARKET, trigger_price=D("1")),
             "not supported"),
            ("ORDER ID WITH SPACES", entry_request(), "RemoteOrderID"),
        ]
        for oid, req, why in cases:
            with self.subTest(why):
                r = self.broker.submit_order(oid, req)
                self.assertIs(r.outcome, SubmissionOutcome.REJECTED)
                self.assertIn(why, r.message)
        self.assertEqual(self.calls, [])

    def test_unknown_symbol_and_reused_tag(self):
        self.login()
        import trading_bot.domain as d

        other = d.Instrument("INFY", d.Exchange.NSE, d.Segment.CASH_EQUITY, tick_size=D("0.05"))
        r = self.broker.submit_order("ORD-1", dataclasses.replace(entry_request(), instrument=other))
        self.assertIn("scrip code", r.message)
        self.replies = [body(Status=1, Message="Insufficient margin", RMSResponseCode=-1)]
        self.assertIs(self.broker.submit_order("ORD-2", entry_request()).outcome, SubmissionOutcome.REJECTED)
        r = self.broker.submit_order("ORD-2", entry_request())
        self.assertIn("already used", r.message)
        self.assertEqual(len(self.calls), 1)

    def test_classification_and_sent_once(self):
        cases = [
            (body(Status=1, Message="Insufficient margin"), SubmissionOutcome.REJECTED),
            (body(Status=0, Message="Success", BrokerOrderID=0), SubmissionOutcome.AMBIGUOUS),
            (body(Status=1, Message="Request timed out, please try again"), SubmissionOutcome.AMBIGUOUS),
            (body(Message="??"), SubmissionOutcome.AMBIGUOUS),
            (http_error(500), SubmissionOutcome.AMBIGUOUS),
            (http_error(502), SubmissionOutcome.AMBIGUOUS),
            (http_error(401), SubmissionOutcome.REJECTED),
            (http_error(400), SubmissionOutcome.REJECTED),
            (TimeoutError("read timed out"), SubmissionOutcome.AMBIGUOUS),
            (urllib.error.URLError("conn reset"), SubmissionOutcome.AMBIGUOUS),
            (_Resp(b"<html>gateway</html>"), SubmissionOutcome.AMBIGUOUS),
            (_Resp(b'{"head": {}}'), SubmissionOutcome.AMBIGUOUS),
        ]
        self.login()
        for i, (reply, want) in enumerate(cases):
            with self.subTest(i=i, want=want):
                self.calls.clear()
                self.replies = [reply]
                r = self.broker.submit_order(f"ORD-{i:03d}", entry_request())
                self.assertIs(r.outcome, want)
                self.assertEqual(len(self.calls), 1)  # exactly one request, never repeated
                self.assertEqual(self.replies, [])

    def test_not_logged_in_is_rejected_not_sent(self):
        r = self.broker.submit_order("ORD-1", entry_request())
        self.assertIs(r.outcome, SubmissionOutcome.REJECTED)
        self.assertEqual(self.calls, [])

    def test_request_bodies_never_leak_between_calls(self):
        self.login()
        self.replies = [body(Status=0, OrderBookDetail=[{"BrokerOrderId": 7, "ExchOrderID": "1100000017", "OrderStatus": "Pending"}]),
                        body(Status=0, Message="Success"),
                        body(Status=0, Message="Success", BrokerOrderID=8)]
        self.broker.cancel_order("ORD-1", "7")
        self.broker.submit_order("ORD-2", entry_request())
        self.assertEqual(self.calls[1][2]["body"], {"ClientCode": "5055", "ExchOrderID": "1100000017"})
        self.assertNotIn("ExchOrderID", self.calls[2][2]["body"])  # the SDK's shared dict would leak this


class CancelAndBookTests(_Wire):
    ROW = {"BrokerOrderId": 448100, "ExchOrderID": "1100000017861430", "OrderStatus": "Fully Executed",
           "TradedQty": 7, "Qty": 7, "AveragePrice": 1012.35, "RemoteOrderID": "ORD-000001", "Reason": ""}

    def test_cancel_looks_up_exchange_id(self):
        self.login()
        self.replies = [body(Status=0, OrderBookDetail=[{**self.ROW, "OrderStatus": "Pending", "TradedQty": 0}]),
                        body(Status=0, Message="Success")]
        r = self.broker.cancel_order("ORD-000001", "448100")
        self.assertIs(r.outcome, SubmissionOutcome.ACCEPTED)
        self.assertTrue(self.calls[1][0].endswith("/V1/CancelOrderRequest"))
        self.assertEqual(self.calls[1][2]["body"]["ExchOrderID"], "1100000017861430")

    def test_cancel_without_exchange_id_not_sent(self):
        self.login()
        self.replies = [body(Status=0, OrderBookDetail=[{**self.ROW, "ExchOrderID": "0", "OrderStatus": "Placed"}])]
        r = self.broker.cancel_order("ORD-000001", "448100")
        self.assertIs(r.outcome, SubmissionOutcome.REJECTED)
        self.assertEqual(len(self.calls), 1)  # order book only

    def test_cancel_refused_and_unclear(self):
        self.login()
        self.broker._exch_ids["448100"] = "1100"
        self.replies = [body(Status=1, Message="Order already executed"), http_error(503)]
        self.assertIs(self.broker.cancel_order("o", "448100").outcome, SubmissionOutcome.REJECTED)
        self.assertIs(self.broker.cancel_order("o", "448100").outcome, SubmissionOutcome.AMBIGUOUS)

    def test_order_book_and_status(self):
        self.login()
        self.replies = [body(Status=0, OrderBookDetail=[self.ROW, {"junk": 1}, "x"]), body(Status=0, OrderBookDetail=[self.ROW])]
        reports = self.broker.order_book()
        self.assertEqual(len(reports), 1)
        r = reports[0]
        self.assertEqual((r.broker_order_id, r.status, r.filled_quantity, r.average_price, r.client_reference),
                         ("448100", OrderStatus.FILLED, 7, D("1012.35"), "ORD-000001"))
        self.assertTrue(self.calls[0][0].endswith("/V3/OrderBook"))
        self.assertEqual(self.calls[0][2], {"head": {"key": "UKEY"}, "body": {"ClientCode": "5055"}})
        self.assertIs(self.broker.get_order_status("448100").status, OrderStatus.FILLED)

    def test_status_mapping(self):
        for raw, traded, want in [("Fully Executed", 7, OrderStatus.FILLED), ("Pending", 0, OrderStatus.ACKNOWLEDGED),
                                  ("Pending", 3, OrderStatus.PARTIALLY_FILLED),
                                  ("Partially Executed", 3, OrderStatus.PARTIALLY_FILLED),
                                  ("Cancelled", 0, OrderStatus.CANCELLED), ("Rejected By 5P", 0, OrderStatus.REJECTED),
                                  ("Rejected by Exch", 0, OrderStatus.REJECTED), ("Something New", 0, OrderStatus.UNKNOWN),
                                  ("", 0, OrderStatus.UNKNOWN)]:
            self.assertIs(fivepaisa_status(raw, traded), want, raw)

    def test_unreadable_book_raises(self):
        self.login()
        for reply in (body(Status=0, Message="x"), body(Status=0, OrderBookDetail={"a": 1}), http_error(500)):
            self.replies = [reply]
            with self.assertRaises(FivePaisaError):
                self.broker.order_book()


class PositionTests(_Wire):
    def row(self, **kw):
        base = {"Exch": "N", "ExchType": "C", "ScripCode": 2885, "ScripName": "RELIANCE", "OrderFor": "I",
                "NetQty": 7, "BuyAvgRate": 1012.35, "SellAvgRate": 0, "AvgRate": 1012.35}
        return {**base, **kw}

    def test_positions(self):
        self.login()
        self.replies = [body(Status=0, NetPositionDetail=[
            self.row(), self.row(ScripCode=11536, ScripName="TCS", NetQty=0),
            self.row(ScripCode=1660, ScripName="ITC", NetQty=-5, SellAvgRate=440)])]
        pos = self.broker.position_book()
        self.assertTrue(self.calls[0][0].endswith("/V2/NetPositionNetWise"))
        self.assertEqual([(p.instrument.symbol, p.quantity, p.average_price, p.product) for p in pos],
                         [("RELIANCE", 7, D("1012.35"), ProductType.INTRADAY), ("TCS", 0, D("0"), ProductType.INTRADAY)])
        self.assertEqual(self.broker.unmanaged_positions, [{"symbol": "ITC", "netqty": -5}])

    def test_short_and_delivery(self):
        self.login()
        self.replies = [body(Status=0, NetPositionDetail=[self.row(NetQty=-3, SellAvgRate=1020, OrderFor="D")])]
        p = self.broker.get_positions()[0]
        self.assertEqual((p.quantity, p.average_price, p.product), (-3, D("1020"), ProductType.DELIVERY))

    def test_malformed_rows_raise_rather_than_look_flat(self):
        self.login()
        for bad in (self.row(NetQty="x"), self.row(OrderFor="Z"), self.row(BuyAvgRate=0, AvgRate=None), "row"):
            with self.subTest(bad=bad):
                self.replies = [body(Status=0, NetPositionDetail=[bad])]
                with self.assertRaises(FivePaisaError):
                    self.broker.get_positions()

    def test_empty_book(self):
        self.login()
        self.replies = [body(Status=0, NetPositionDetail=None)]
        self.assertEqual(self.broker.get_positions(), [])


class LiveStillRefusedTests(unittest.TestCase):
    def test_declares_live_and_service_refuses_it(self):
        adapter = FivePaisaAdapter(FivePaisaClient(CREDS), RESOLVED)
        self.assertIs(adapter.environment, BrokerEnvironment.LIVE)
        clock = ManualClock(NOW)
        with self.assertRaises(LiveTradingDisabledError):
            ExecutionService(settings=AppSettings(), session=session(), instrument=RELIANCE,
                             strategy=OpeningRangeBreakout(), risk_engine=RiskEngine(AppSettings().risk),
                             order_manager=OrderManager(clock), position_tracker=PositionTracker(), executor=adapter,
                             kill_switch=InMemoryKillSwitch(), clock=clock)

    def test_config_selects_broker_but_paper_stays_default(self):
        from trading_bot.runners.main import DEFAULTS, build_settings
        from trading_bot.config.settings import TradingMode, settings_from_mapping

        self.assertEqual(build_settings().broker, "angel_one")
        self.assertEqual(settings_from_mapping({**DEFAULTS, "broker": "angelone"}).broker, "angel_one")  # alias
        s = settings_from_mapping({**DEFAULTS, "broker": "fivepaisa"})
        self.assertEqual((s.broker, s.mode), ("fivepaisa", TradingMode.PAPER))
        self.assertEqual(settings_from_mapping({**DEFAULTS, "broker": "FIVEPAISA"}).broker, "fivepaisa")
        for bad in ("zerodha", "", None, "kite"):
            with self.assertRaises(ConfigurationError):
                settings_from_mapping({**DEFAULTS, "broker": bad})

    def test_trading_loop_never_imports_brokers(self):
        """The bot loop and ExecutionService never see a broker. runners/main.py may build a BrokerAdapter
        (it never passes it on) and may import broker *error* classes, but not concrete adapters."""
        import ast
        from pathlib import Path

        root = Path(__file__).parents[2] / "src" / "trading_bot"
        for rel in ("app/runner.py", "execution/service.py", "execution/paper.py"):
            tree = ast.parse((root / rel).read_text())
            for m in [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]:
                self.assertFalse("fivepaisa" in m or "smartapi" in m or m.endswith("adapter"), (rel, m))
        tree = ast.parse((root / "runners/main.py").read_text())
        for m in [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]:
            self.assertNotIn(m.rsplit(".", 1)[-1], ("orders",) if "smartapi" in m else ())
            self.assertFalse(m.endswith("fivepaisa.adapter"), m)


def _jwt(claims):
    import base64
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return f"{enc({'alg': 'HS256'})}.{enc(claims)}.c2ln"


NOW_TS = 1_800_000_000.0
TOKEN = _jwt({"RedirectServer": "A", "exp": NOW_TS + 3600})
BASE = {k: v for k, v in ENV.items() if k != "FIVEPAISA_TOTP_SECRET"}


class LoginChoiceTests(unittest.TestCase):
    """FIVEPAISA_TOTP_SECRET (automatic) if set, else FIVEPAISA_ACCESS_TOKEN (pasted daily), else an error."""

    def test_which_login(self):
        self.assertEqual(FivePaisaCredentials.from_env(ENV).login_method, "totp")
        self.assertEqual(FivePaisaCredentials.from_env({**BASE, "FIVEPAISA_ACCESS_TOKEN": TOKEN}).login_method,
                         "access_token")
        both = {**ENV, "FIVEPAISA_ACCESS_TOKEN": TOKEN}
        self.assertEqual(FivePaisaCredentials.from_env(both).login_method, "totp")  # TOTP wins
        self.assertEqual(FivePaisaCredentials.from_env({**both, "FIVEPAISA_TOTP_SECRET": "  "}).login_method,
                         "access_token")  # blank counts as unset

    def test_neither_is_an_error_naming_both(self):
        with self.assertRaisesRegex(FivePaisaError, "FIVEPAISA_TOTP_SECRET or FIVEPAISA_ACCESS_TOKEN"):
            FivePaisaCredentials.from_env(BASE)
        with self.assertRaisesRegex(FivePaisaError, "FIVEPAISA_TOTP_SECRET or FIVEPAISA_ACCESS_TOKEN"):
            FivePaisaCredentials("u", "e", "i", "c", "1")
        self.assertEqual(fp_client.missing_fivepaisa_env({"FIVEPAISA_USER_KEY": "u"})[-1],
                         "FIVEPAISA_TOTP_SECRET or FIVEPAISA_ACCESS_TOKEN")

    def test_placeholder_totp_secret_explained(self):
        env = {**BASE, "FIVEPAISA_TOTP_SECRET": "your_totp_secret", "FIVEPAISA_ACCESS_TOKEN": TOKEN}
        with self.assertRaisesRegex(FivePaisaError, "leave FIVEPAISA_TOTP_SECRET empty"):
            FivePaisaCredentials.from_env(env)

    def test_token_never_printed(self):
        creds = FivePaisaCredentials.from_env({**BASE, "FIVEPAISA_ACCESS_TOKEN": TOKEN})
        self.assertNotIn(TOKEN, repr(creds))
        self.assertIn("login=access_token", repr(creds))

    def test_credential_rules(self):
        from trading_bot.brokers.credentials import check_credentials

        self.assertTrue(check_credentials({**BASE, "FIVEPAISA_ACCESS_TOKEN": TOKEN}, "fivepaisa", paper=True).ok)
        r = check_credentials(BASE, "fivepaisa", paper=True)
        self.assertFalse(r.ok)
        self.assertEqual(r.market_data_missing, ["FIVEPAISA_TOTP_SECRET or FIVEPAISA_ACCESS_TOKEN"])
        self.assertIn("FIVEPAISA_TOTP_SECRET or FIVEPAISA_ACCESS_TOKEN", r.error())


class AccessTokenLoginTests(unittest.TestCase):
    def setUp(self):
        self.calls, self.replies = [], []

        def urlopen(req, timeout, context):
            self.calls.append((req.full_url, {k.lower(): v for k, v in req.header_items()}))
            r = self.replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r

        self.urlopen = urlopen

    def client(self, token=TOKEN, **env):
        creds = FivePaisaCredentials.from_env({**BASE, "FIVEPAISA_ACCESS_TOKEN": token, **env})
        return FivePaisaClient(creds, urlopen=self.urlopen, min_relogin_interval=0, wall_clock=lambda: NOW_TS)

    def test_uses_token_without_any_login_call(self):
        c = self.client()
        c.login()
        self.assertEqual(self.calls, [])  # no TOTPLogin / GetAccessToken
        self.assertTrue(c.is_logged_in)
        self.replies = [body(Status=0, OrderBookDetail=[])]
        self.assertEqual(c.order_book(), [])
        url, headers = self.calls[0]
        self.assertTrue(url.endswith("/V3/OrderBook"))
        self.assertEqual(headers["authorization"], f"Bearer {TOKEN}")
        self.assertEqual(c.feed_url(), f"wss://aopenfeed.5paisa.com/feeds/api/chat?Value1={TOKEN}|5055")

    def test_expired_or_malformed_token_refused_at_login(self):
        old = _jwt({"exp": NOW_TS - 60})
        with self.assertRaisesRegex(FivePaisaError, "expired at .*get_token"):
            self.client(old).login()
        with self.assertRaisesRegex(FivePaisaError, "does not look like a 5paisa access token"):
            self.client("your_daily_access_token").login()
        no_exp = self.client(_jwt({"RedirectServer": "B"}))
        no_exp.login()  # no exp claim: accepted; 5paisa itself will reject it if stale
        self.assertTrue(no_exp.is_logged_in)
        self.assertEqual(self.calls, [])

    def test_rejected_mid_day_asks_for_new_token_instead_of_relogin(self):
        c = self.client()
        c.login()
        self.replies = [http_error(401)]
        with self.assertRaisesRegex(FivePaisaError, "rejected FIVEPAISA_ACCESS_TOKEN.*paste today's token") as cm:
            c.order_book()
        self.assertTrue(cm.exception.is_auth_error)
        self.assertEqual(len(self.calls), 1)  # no TOTPLogin attempt, no repeat
        self.assertFalse(c.is_logged_in)
        self.replies = [http_error(401)]
        with self.assertRaisesRegex(FivePaisaError, "paste today's token"):
            c.login()
            c.historical_candles("2885", "1m", "2026-12-07", "2026-12-07")

    def test_orders_are_never_repeated_in_token_mode(self):
        c = self.client()
        c.login()
        self.replies = [http_error(401)]
        with self.assertRaises(FivePaisaError):
            c.place_order({"ScripCode": 2885})
        self.assertEqual(len(self.calls), 1)

    def test_totp_mode_unchanged(self):
        creds = FivePaisaCredentials.from_env({**ENV, "FIVEPAISA_ACCESS_TOKEN": TOKEN})
        c = FivePaisaClient(creds, urlopen=self.urlopen)
        self.replies = [LOGIN[0](), LOGIN[1]()]
        c.login()
        self.assertTrue(self.calls[0][0].endswith("/TOTPLogin"))
        self.assertTrue(self.calls[1][0].endswith("/GetAccessToken"))


if __name__ == "__main__":
    unittest.main()
