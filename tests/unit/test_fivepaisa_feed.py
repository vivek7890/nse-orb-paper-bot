"""5paisa market data: tick parsing, candles from ticks, the stream lifecycle, history, a whole paper day
through the 5paisa wire format, MARKET_DATA_BROKER selection and the credential rules."""

import base64
import io
import json
import logging
import threading
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from unittest import mock

from trading_bot.brokers.adapter import market_data_broker_from
from trading_bot.brokers.credentials import check_credentials
from trading_bot.brokers.fivepaisa.client import FivePaisaClient, FivePaisaCredentials, FivePaisaError, redirect_server
from trading_bot.brokers.smartapi.instruments import ResolvedInstrument
from trading_bot.domain import IST, ManualClock
from trading_bot.market_data.candles import CandleBuilder
from trading_bot.market_data.feed import FeedDisconnected, QuoteSource, StreamingQuoteSource
from trading_bot.market_data.fivepaisa_feed import (
    FivePaisaFeed,
    FivePaisaHistory,
    parse_feed_message,
    parse_history_row,
    parse_tick_time,
    start_fivepaisa_feed,
    subscribe_message,
    tick_from_feed,
)

from . import test_paper_runner
from .helpers import RELIANCE, TCS, session

SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
ANGEL = {"ANGEL_API_KEY": "k", "ANGEL_CLIENT_CODE": "c", "ANGEL_PIN": "1", "ANGEL_TOTP_SECRET": SECRET}
FIVE = {"FIVEPAISA_USER_KEY": "u", "FIVEPAISA_ENCRYPTION_KEY": "e", "FIVEPAISA_USER_ID": "i",
        "FIVEPAISA_CLIENT_CODE": "c", "FIVEPAISA_PIN": "1", "FIVEPAISA_TOTP_SECRET": SECRET}
RESOLVED = [ResolvedInstrument(RELIANCE, "2885"), ResolvedInstrument(TCS, "11536")]
T0 = datetime(2026, 11, 18, 9, 15, 0, tzinfo=IST)


def dotnet(dt: datetime) -> str:
    return f"/Date({int(dt.timestamp() * 1000)})/"


def item(token=2885, price="1000", at=T0, total_qty=1000, bid="999.9", ask="1000.1", **extra):
    d = {"Exch": "N", "ExchType": "C", "Token": token, "LastRate": price, "LastQty": 1, "TotalQty": total_qty,
         "BidRate": bid, "OffRate": ask, "TickDt": dotnet(at), "Time": 0}
    d.update(extra)
    return d


def message(*items) -> str:
    # 5paisa sends JSON numbers; dump Decimals/strings as numbers like the real feed.
    return json.dumps([{k: (float(v) if k in ("LastRate", "BidRate", "OffRate") else v) for k, v in i.items()}
                       for i in items])


def jwt(claims: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return f"{enc({'alg': 'HS256'})}.{enc(claims)}.c2ln"


class _Logs(unittest.TestCase):
    """The test package silences logging; these tests assert on log output (e.g. that no token leaks)."""

    def setUp(self):
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)


class ParsingTests(unittest.TestCase):
    def test_subscribe_message(self):
        msg = json.loads(subscribe_message("5055", ["2885", "11536"]))
        self.assertEqual(msg, {"Method": "MarketFeedV3", "Operation": "Subscribe", "ClientCode": "5055",
                               "MarketFeedData": [{"Exch": "N", "ExchType": "C", "ScripCode": 2885},
                                                  {"Exch": "N", "ExchType": "C", "ScripCode": 11536}]})
        with self.assertRaises(ValueError):
            subscribe_message("5055", ["2885"], "Delete")

    def test_tick_time_is_utc_milliseconds(self):
        self.assertEqual(parse_tick_time(dotnet(T0)), T0)
        self.assertEqual(parse_tick_time(f"/Date({int(T0.timestamp() * 1000)}+0530)/"), T0)
        for bad in ("", "2026-11-18T09:15:00", "/Date(abc)/", None, 5, "/Date(99999999999999999999)/"):
            self.assertIsNone(parse_tick_time(bad), bad)

    def test_tick_from_feed(self):
        recv = T0 + timedelta(milliseconds=300)
        t = tick_from_feed(parse_feed_message(message(item()))[0], RELIANCE, recv)
        self.assertEqual((t.last_price, t.bid, t.ask, t.volume, t.exchange_timestamp, t.received_at),
                         (D("1000"), D("999.9"), D("1000.1"), 1000, T0, recv))
        self.assertIsInstance(t.last_price, D)

    def test_bad_ticks_are_dropped_not_guessed(self):
        recv = T0
        for bad in (item(Exch="B"), item(ExchType="D"), item(price="0"), item(price="-5"), item(TickDt="soon"),
                    item(LastRate=None), "not a dict"):
            with self.subTest(bad=bad):
                self.assertIsNone(tick_from_feed(bad, RELIANCE, recv))
        crossed = tick_from_feed(item(bid="1001", ask="1000"), RELIANCE, recv)
        self.assertEqual((crossed.bid, crossed.ask), (None, None))
        self.assertIsNone(tick_from_feed(item(total_qty=-1), RELIANCE, recv).volume)
        self.assertIsNone(parse_feed_message("<html>"))
        self.assertEqual(parse_feed_message('{"Token": 1}'), [{"Token": 1}])

    def test_history_rows(self):
        c = parse_history_row(["2026-11-18T09:15:00", 1000, 1010, 995, 1005, 1234], RELIANCE)
        self.assertEqual((c.start, c.end, c.open, c.high, c.low, c.close, c.volume),
                         (T0, T0 + timedelta(minutes=1), D(1000), D(1010), D(995), D(1005), 1234))
        for bad in (["x", 1, 1, 1, 1, 1], ["2026-11-18T09:15:00", 1, 1, 1], ["2026-11-18T09:15:00", 1, 2, 3, 1, 5],
                    ["2026-11-18T09:15:00", 1, 1, 1, 1, 1.5], None):
            self.assertIsNone(parse_history_row(bad, RELIANCE), bad)


class CandleBuildingTests(_Logs):
    """Ticks off the 5paisa wire -> StreamingQuoteSource -> the existing CandleBuilder -> 1-minute OHLCV."""

    def test_one_minute_ohlcv_from_feed_ticks(self):
        clock = ManualClock(T0)
        source = StreamingQuoteSource(mock.Mock())
        feed = FivePaisaFeed(lambda: ("wss://x", "5055"), RESOLVED, clock, source.push)
        path = [(0, "1000", 5000), (10, "1004", 5100), (25, "998", 5150), (59, "1002", 5300),   # 09:15 candle
                (61, "1003", 5320), (90, "1010", 5400)]                                       # 09:16 candle
        for sec, price, qty in path:
            feed._handle_message(None, message(item(price=price, at=T0 + timedelta(seconds=sec), total_qty=qty),
                                               item(token=11536, price="3500", at=T0 + timedelta(seconds=sec))))
        builder = CandleBuilder(RELIANCE, session(), 1)
        candles = []
        for t in source.fetch_ticks([RELIANCE]):
            candles += builder.add(t)
        candles += builder.flush_due(T0 + timedelta(minutes=2, seconds=5))
        self.assertEqual([(c.start, c.open, c.high, c.low, c.close, c.volume) for c in candles], [
            (T0, D(1000), D(1004), D(998), D(1002), 300),                            # 5300 - 5000
            (T0 + timedelta(minutes=1), D(1003), D(1010), D(1003), D(1010), 100),    # 5400 - 5300
        ])
        self.assertEqual(feed.dropped_packets, 0)

    def test_unknown_tokens_and_junk_are_counted(self):
        source = StreamingQuoteSource(mock.Mock())
        feed = FivePaisaFeed(lambda: ("wss://x", "5055"), RESOLVED, ManualClock(T0), source.push)
        with self.assertLogs("trading_bot.market_data.fivepaisa_feed", logging.WARNING):
            feed._handle_message(None, message(item(token=999)))
            feed._handle_message(None, "garbage")
            feed._handle_message(None, message(item(token="12ab")))
        self.assertEqual(feed.dropped_packets, 3)
        self.assertEqual(source.received, 0)


class FakeApp:
    """Stands in for websocket.WebSocketApp: on run_forever it opens, delivers messages, then stays up."""

    def __init__(self, url, *, on_open, on_message, on_error, on_close, messages=(), fail=None):
        self.url, self.sent, self.closed = url, [], threading.Event()
        self._cb = (on_open, on_message, on_error, on_close)
        self._messages, self._fail = list(messages), fail
        self.sslopt = None

    def run_forever(self, sslopt, **kw):
        self.sslopt = sslopt
        on_open, on_message, on_error, on_close = self._cb
        if self._fail is not None:
            on_error(self, self._fail)
            on_close(self)
            return
        on_open(self)
        for m in self._messages:
            on_message(self, m)
        self.closed.wait(5)
        on_close(self)

    def send(self, data):
        self.sent.append(data)

    def close(self):
        self.closed.set()


class FeedLifecycleTests(_Logs):
    def test_feed_starts_subscribes_and_produces_candles(self):
        clock = ManualClock(T0 + timedelta(minutes=1, seconds=5))
        apps, status = [], []
        msgs = [message(item(price=p, at=T0 + timedelta(seconds=s), total_qty=q))
                for s, p, q in [(1, "1000", 10), (30, "1006", 20), (58, "1001", 50)]]

        def factory(url, **kw):
            apps.append(FakeApp(url, messages=msgs, **kw))
            return apps[-1]

        client = mock.Mock(client_code="5055")
        client.feed_url.return_value = "wss://openfeed.5paisa.com/Feeds/api/chat?Value1=TOKEN|5055"
        source, feed = start_fivepaisa_feed(client, RESOLVED, clock, app_factory=factory,
                                            on_status=lambda c, why: status.append(c))
        try:
            for _ in range(200):
                if source.received == 3:
                    break
                threading.Event().wait(0.01)
            self.assertTrue(source.connected)
            self.assertEqual(json.loads(apps[0].sent[0])["MarketFeedData"][0]["ScripCode"], 2885)
            self.assertTrue(apps[0].sslopt["context"].check_hostname)  # TLS verification on
            builder = CandleBuilder(RELIANCE, session(), 1)
            candles = []
            for t in source.fetch_ticks([RELIANCE, TCS]):
                candles += builder.add(t)
            candles += builder.flush_due(clock.now())
            self.assertEqual([(c.open, c.high, c.low, c.close, c.volume) for c in candles],
                             [(D(1000), D(1006), D(1000), D(1001), 40)])
        finally:
            feed.stop()
        self.assertEqual(status, [True, False])
        self.assertFalse(source.connected)
        with self.assertRaises(FeedDisconnected):
            source.fetch_ticks([RELIANCE])

    def test_reconnects_and_never_logs_the_token(self):
        sleeps, attempts = [], []
        handshake = type("WebSocketBadStatusException", (Exception,), {"status_code": 401})(
            "Handshake status 401 wss://openfeed.5paisa.com/Feeds/api/chat?Value1=SECRET-TOKEN|5055")

        def factory(url, **kw):
            attempts.append(url)
            return FakeApp(url, fail=handshake, **kw)

        feed = FivePaisaFeed(lambda: ("wss://x?Value1=SECRET-TOKEN|5055", "5055"), RESOLVED, ManualClock(T0),
                             lambda t: None, app_factory=factory, sleep=lambda s: (sleeps.append(s),
                                                                                    len(sleeps) >= 3 and feed._stop.set()))
        with self.assertLogs("trading_bot.market_data.fivepaisa_feed", logging.WARNING) as logs:
            feed.start()
            feed._thread.join(5)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(sleeps, [1.0, 2.0, 4.0])
        self.assertEqual(feed.last_error, "WebSocketBadStatusException: HTTP 401")
        self.assertNotIn("SECRET-TOKEN", "\n".join(logs.output))

    def test_limits(self):
        with self.assertRaises(ValueError):
            FivePaisaFeed(lambda: ("", ""), [], ManualClock(T0), lambda t: None)


class _Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class ClientMarketDataTests(_Logs):
    def setUp(self):
        super().setUp()
        self.calls, self.replies = [], []

        def urlopen(req, timeout, context):
            self.assertTrue(context.check_hostname)
            self.calls.append((req.full_url, req.get_method(), {k.lower(): v for k, v in req.header_items()}))
            r = self.replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r

        self.client = FivePaisaClient(FivePaisaCredentials("UK", "EK", "UID", "5055", "1234", SECRET),
                                      urlopen=urlopen, min_relogin_interval=0)

    def login(self, token):
        body = lambda **b: _Resp(json.dumps({"head": {}, "body": b}).encode())  # noqa: E731
        self.replies[:0] = [body(Status=0, RequestToken="RT"), body(Message="Success", AccessToken=token,
                                                                    ClientCode="5055")]
        self.client.login()
        del self.calls[:2]

    def test_feed_url_follows_redirect_server(self):
        with self.assertRaises(FivePaisaError):
            self.client.feed_url()
        for server, host in (("A", "aopenfeed"), ("B", "bopenfeed"), ("C", "openfeed")):
            token = jwt({"RedirectServer": server})
            self.login(token)
            self.assertEqual(self.client.feed_url(), f"wss://{host}.5paisa.com/feeds/api/chat?Value1={token}|5055")
        self.login("not-a-jwt")
        self.assertTrue(self.client.feed_url().startswith("wss://openfeed.5paisa.com/Feeds/api/chat?Value1="))
        self.assertIsNone(redirect_server("x.###.y"))
        self.assertNotIn("not-a-jwt", repr(self.client))

    def test_historical_candles_request_and_relogin(self):
        token = jwt({"RedirectServer": "A"})
        self.login(token)
        rows = [["2026-11-18T09:15:00", 1000, 1010, 995, 1005, 1234]]
        self.replies.append(urllib.error.HTTPError("u", 401, "x", {}, io.BytesIO(b"")))
        body = lambda **b: _Resp(json.dumps({"head": {}, "body": b}).encode())  # noqa: E731
        self.replies += [body(Status=0, RequestToken="RT"), body(Message="Success", AccessToken=token),
                         _Resp(json.dumps({"status": "success", "data": {"candles": rows}}).encode())]
        self.assertEqual(self.client.historical_candles("2885", "1m", "2026-11-18", "2026-11-18"),
                         [["2026-11-18T09:15:00", 1000, 1010, 995, 1005, 1234]])
        url, method, headers = self.calls[0]
        self.assertEqual(url, "https://openapi.5paisa.com/V2/historical/N/C/2885/1m?from=2026-11-18&end=2026-11-18")
        self.assertEqual(method, "GET")
        self.assertEqual(headers["authorization"], f"Bearer {token}")
        self.assertIn("ocp-apim-subscription-key", headers)
        self.assertEqual(len(self.calls), 4)  # 401, re-login (2 calls), repeat
        with self.assertRaises(ValueError):
            self.client.historical_candles("2885", "2m", "2026-11-18", "2026-11-18")
        with self.assertRaises(ValueError):
            self.client.historical_candles("../x", "1m", "2026-11-18", "2026-11-18")

    def test_history_source_filters_window(self):
        client = mock.Mock()
        client.historical_candles.return_value = [
            ["2026-11-18T09:15:00", 1000, 1010, 995, 1005, 10], ["2026-11-18T09:16:00", 1005, 1006, 1001, 1002, 20],
            ["2026-11-18T09:17:00", 1002, 1003, 1000, 1001, 30], ["junk"]]
        h = FivePaisaHistory(client, RESOLVED, sleep=lambda s: None)
        with self.assertLogs("trading_bot.market_data.fivepaisa_feed", logging.WARNING):
            out = h.fetch_intraday_candles(RELIANCE, T0, T0 + timedelta(minutes=2))
        self.assertEqual([c.volume for c in out], [10, 20])
        client.historical_candles.assert_called_once_with("2885", "1m", "2026-11-18", "2026-11-18")
        self.assertEqual(h.dropped_rows, 1)
        with self.assertRaises(NotImplementedError):
            h.fetch_ticks([RELIANCE])


class WireSource(QuoteSource):
    """Wraps the paper-runner FakeSource: every tick is encoded as a 5paisa feed message and parsed back
    through FivePaisaFeed, so the bot only ever sees what the 5paisa parser produced."""

    def __init__(self, inner, clock):
        self.inner = inner
        self.stream = StreamingQuoteSource(inner)
        self.stream.set_connected(True, "test")
        tokens = {s: str(1000 + i) for i, s in enumerate(sorted(inner_symbols(inner)))}
        self.token_of = tokens
        resolved = [ResolvedInstrument(inst, tokens[inst.symbol]) for inst in inner_instruments(inner)]
        self.feed = FivePaisaFeed(lambda: ("wss://x", "5055"), resolved, clock, self.stream.push)

    def fetch_ticks(self, instruments):
        ticks = self.inner.fetch_ticks(instruments)
        if ticks:
            self.feed._handle_message(None, json.dumps([
                {"Exch": "N", "ExchType": "C", "Token": int(self.token_of[t.instrument.symbol]),
                 "LastRate": float(t.last_price), "TotalQty": t.volume, "BidRate": float(t.bid) if t.bid else 0,
                 "OffRate": float(t.ask) if t.ask else 0, "TickDt": dotnet(t.exchange_timestamp)} for t in ticks]))
        return self.stream.fetch_ticks(instruments)

    def fetch_intraday_candles(self, instrument, start, end):
        return self.inner.fetch_intraday_candles(instrument, start, end)


def inner_instruments(inner):
    return [test_paper_runner.INSTRUMENTS[s] for s in inner.paths]


def inner_symbols(inner):
    return list(inner.paths)


class PaperDayOverFivePaisaWireTests(unittest.TestCase):
    """The same ORB day as test_paper_runner, with every tick passing through the 5paisa parser."""

    def test_breakout_then_target_matches_angel_path(self):
        real = test_paper_runner.FakeSource
        with mock.patch.object(test_paper_runner, "FakeSource",
                               lambda clock, paths, lag=timedelta(0): WireSource(real(clock, paths, lag=lag), clock)):
            h = test_paper_runner.Harness({"RELIANCE": test_paper_runner.orb_day(lambda m: 1012 if m < 30 else 1040)})
        summary = h.run()
        self.assertEqual(h.source.feed.dropped_packets, 0)
        self.assertGreater(h.source.stream.received, 0)
        t = summary["trades"]
        self.assertEqual(len(t), 1)
        self.assertEqual((t[0]["entry"], t[0]["exit"], t[0]["qty"], t[0]["exit_time"]),
                         (D("1012.6"), D("1039.4"), 29, test_paper_runner.at(9, 45)))  # identical to the Angel path


class SelectionAndCredentialRuleTests(unittest.TestCase):
    def test_market_data_broker_selection(self):
        self.assertEqual(market_data_broker_from({}, "fivepaisa"), "fivepaisa")
        self.assertEqual(market_data_broker_from({}, "angel_one"), "angel_one")
        self.assertEqual(market_data_broker_from({"MARKET_DATA_BROKER": "fivepaisa"}, "angel_one"), "fivepaisa")
        self.assertEqual(market_data_broker_from({"MARKET_DATA_BROKER": " 5paisa "}, "angel_one"), "fivepaisa")
        self.assertEqual(market_data_broker_from({"MARKET_DATA_BROKER": "angelone"}, "fivepaisa"), "angel_one")
        self.assertEqual(market_data_broker_from({"MARKET_DATA_BROKER": ""}, "fivepaisa"), "fivepaisa")
        for bad in ("zerodha", "icici"):
            with self.assertRaisesRegex(ValueError, "MARKET_DATA_BROKER"):
                market_data_broker_from({"MARKET_DATA_BROKER": bad}, "fivepaisa")

    def test_fivepaisa_paper_needs_only_fivepaisa_keys(self):
        r = check_credentials(FIVE, "fivepaisa", paper=True)
        self.assertTrue(r.ok)
        self.assertEqual(r.market_data, "fivepaisa")
        self.assertFalse(any(n.startswith("ANGEL_") for n in r.required))
        r = check_credentials(ANGEL, "fivepaisa", paper=True)
        self.assertFalse(r.ok)
        self.assertIn("FIVEPAISA_USER_KEY", r.error())
        self.assertIn("market data comes from 5paisa", r.error())

    def test_fivepaisa_live_needs_fivepaisa_keys(self):
        self.assertTrue(check_credentials(FIVE, "fivepaisa", paper=False).ok)
        r = check_credentials(ANGEL, "fivepaisa", paper=False)
        self.assertFalse(r.ok)
        self.assertEqual(r.error().count("FIVEPAISA_USER_KEY"), 1)  # not repeated for data and orders

    def test_angel_one_needs_angel_keys_in_any_mode(self):
        for paper in (True, False):
            with self.subTest(paper=paper):
                self.assertTrue(check_credentials(ANGEL, "angel_one", paper=paper).ok)
                r = check_credentials(FIVE, "angel_one", paper=paper)
                self.assertFalse(r.ok)
                self.assertIn("ANGEL_API_KEY", r.error())

    def test_explicit_market_data_broker(self):
        env = {**ANGEL, "MARKET_DATA_BROKER": "angel_one"}
        r = check_credentials(env, "fivepaisa", paper=True)
        self.assertTrue(r.ok)  # Angel data, 5paisa orders simulated
        self.assertIn("not needed in paper mode", r.order_broker_note())
        self.assertFalse(check_credentials(env, "fivepaisa", paper=False).ok)
        self.assertTrue(check_credentials({**FIVE, "MARKET_DATA_BROKER": "fivepaisa"}, "angel_one", paper=True).ok)
        self.assertEqual(check_credentials({**FIVE, "FIVEPAISA_PIN": " "}, "fivepaisa", paper=True).market_data_missing,
                         ["FIVEPAISA_PIN"])


if __name__ == "__main__":
    unittest.main()
