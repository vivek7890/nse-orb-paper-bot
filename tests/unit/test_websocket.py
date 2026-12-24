"""SmartAPI WebSocket: binary parsing, tick conversion, stream lifecycle, streaming quote source."""

import json
import struct
import threading
import unittest
from datetime import datetime, timedelta
from decimal import Decimal as D

from trading_bot.brokers.smartapi.client import StreamCredentials
from trading_bot.brokers.smartapi.instruments import ResolvedInstrument
from trading_bot.brokers.smartapi.websocket import (
    MODE_LTP,
    MODE_QUOTE,
    MODE_SNAP_QUOTE,
    SmartApiTickStream,
    auth_headers,
    parse_packet,
    subscribe_message,
    tick_from_packet,
)
from trading_bot.domain import IST, ManualClock, MarketTick
from trading_bot.market_data.feed import FeedDisconnected, QuoteSource, StreamingQuoteSource

from .helpers import RELIANCE, TCS

TS = datetime(2026, 11, 18, 10, 30, 0, 250000, tzinfo=IST)
TS_MS = int(TS.timestamp() * 1000)


def make_packet(mode=MODE_SNAP_QUOTE, token="2885", ltp=101235, ts_ms=TS_MS, seq=7, volume=1_234_567,
                bids=((101230, 50),), asks=((101240, 20),)) -> bytes:
    size = {MODE_LTP: 51, MODE_QUOTE: 123, MODE_SNAP_QUOTE: 379}[mode]
    b = bytearray(size)
    b[0], b[1] = mode, 1
    tok = token.encode()
    b[2:2 + len(tok)] = tok
    struct.pack_into("<qqq", b, 27, seq, ts_ms, ltp)
    if mode >= MODE_QUOTE:
        struct.pack_into("<qqq", b, 51, 10, ltp - 5, volume)                         # ltq, atp, volume
        struct.pack_into("<dd", b, 75, 1000.0, 2000.0)                               # total buy/sell qty
        struct.pack_into("<qqqq", b, 91, ltp - 100, ltp + 100, ltp - 200, ltp - 50)  # o h l c
    if mode == MODE_SNAP_QUOTE:
        struct.pack_into("<qqq", b, 123, ts_ms, 0, 0)
        # SDK convention (after its relabelling): flag != 0 -> buy side, flag == 0 -> sell side
        # Real packets always carry 5 levels per side; unused levels are zero.
        pad = lambda side: list(side)[:5] + [(0, 0)] * (5 - len(side))  # noqa: E731
        entries = [(1, q, p) for p, q in pad(bids)] + [(0, q, p) for p, q in pad(asks)]
        for i, (flag, qty, price) in enumerate(entries):
            struct.pack_into("<HqqH", b, 147 + 20 * i, flag, qty, price, 3)
        struct.pack_into("<qqqq", b, 347, ltp * 2, ltp // 2, ltp * 2, ltp // 2)
    return bytes(b)


class PacketTests(unittest.TestCase):
    def test_snap_quote(self):
        p = parse_packet(make_packet())
        self.assertEqual((p["subscription_mode"], p["exchange_type"], p["token"], p["sequence_number"]),
                         (3, 1, "2885", 7))
        self.assertEqual((p["exchange_timestamp"], p["last_traded_price"], p["volume_trade_for_the_day"]),
                         (TS_MS, 101235, 1_234_567))
        self.assertEqual(p["best_buy"], [(101230, 50)] + [(0, 0)] * 4)
        self.assertEqual(p["best_sell"], [(101240, 20)] + [(0, 0)] * 4)

    def test_ltp_and_quote_modes(self):
        self.assertNotIn("volume_trade_for_the_day", parse_packet(make_packet(MODE_LTP)))
        q = parse_packet(make_packet(MODE_QUOTE))
        self.assertEqual(q["volume_trade_for_the_day"], 1_234_567)
        self.assertNotIn("best_buy", q)

    def test_rejects_short_or_unknown(self):
        good = make_packet()
        for bad in (b"", b"pong", good[:200], bytes([9]) + good[1:], "text"):
            self.assertIsNone(parse_packet(bad))

    def test_tick_conversion(self):
        received = TS + timedelta(milliseconds=40)
        t = tick_from_packet(parse_packet(make_packet()), RELIANCE, received)
        self.assertEqual((t.last_price, t.bid, t.ask, t.volume), (D("1012.35"), D("1012.3"), D("1012.4"), 1_234_567))
        self.assertEqual(t.exchange_timestamp, TS)
        self.assertEqual(t.exchange_timestamp.utcoffset(), timedelta(hours=5, minutes=30))
        self.assertEqual(t.received_at, received)

    def test_bad_values_dropped_and_crossed_book_cleared(self):
        self.assertIsNone(tick_from_packet(parse_packet(make_packet(ltp=0)), RELIANCE, TS))
        self.assertIsNone(tick_from_packet(parse_packet(make_packet(ts_ms=0)), RELIANCE, TS))
        crossed = tick_from_packet(parse_packet(make_packet(bids=((101300, 5),), asks=((101200, 5),))), RELIANCE, TS)
        self.assertEqual((crossed.bid, crossed.ask), (None, None))
        empty = tick_from_packet(parse_packet(make_packet(bids=((0, 0),), asks=())), RELIANCE, TS)
        self.assertEqual((empty.bid, empty.ask), (None, None))

    def test_protocol_messages(self):
        msg = json.loads(subscribe_message(["2885", "11536"]))
        self.assertEqual(msg["action"], 1)
        self.assertEqual(msg["params"], {"mode": 3, "tokenList": [{"exchangeType": 1, "tokens": ["2885", "11536"]}]})
        creds = StreamCredentials("JWT", "KEY", "A1", "FEED")
        self.assertEqual(auth_headers(creds), {"Authorization": "JWT", "x-api-key": "KEY", "x-client-code": "A1",
                                               "x-feed-token": "FEED"})
        self.assertNotIn("JWT", repr(creds))


try:  # cross-check against the official SDK parser when it is installed (.venv)
    from SmartApi.smartWebSocketV2 import SmartWebSocketV2  # type: ignore
except Exception:  # noqa: BLE001
    SmartWebSocketV2 = None


@unittest.skipIf(SmartWebSocketV2 is None, "smartapi-python not installed")
class SdkCrossCheckTests(unittest.TestCase):
    def test_same_fields_as_sdk(self):
        sdk = object.__new__(SmartWebSocketV2)  # skip __init__ (it creates log files)
        for mode in (MODE_LTP, MODE_QUOTE, MODE_SNAP_QUOTE):
            with self.subTest(mode=mode):
                raw = make_packet(mode, bids=((101230, 50), (101225, 10)), asks=((101240, 20),))
                theirs, ours = sdk._parse_binary_data(raw), parse_packet(raw)
                for k in ("subscription_mode", "exchange_type", "token", "sequence_number",
                          "exchange_timestamp", "last_traded_price"):
                    self.assertEqual(ours[k], theirs[k], k)
                if mode != MODE_LTP:
                    self.assertEqual(ours["volume_trade_for_the_day"], theirs["volume_trade_for_the_day"])
                if mode == MODE_SNAP_QUOTE:
                    self.assertEqual(ours["best_buy"], [(e["price"], e["quantity"]) for e in theirs["best_5_buy_data"]])
                    self.assertEqual(ours["best_sell"], [(e["price"], e["quantity"]) for e in theirs["best_5_sell_data"]])


class FakeApp:
    """Stands in for websocket.WebSocketApp. Each run_forever plays one scripted session."""

    sessions: list = []
    instances: list = []

    def __init__(self, url, *, header, on_open, on_data, on_error, on_close):
        self.url, self.header = url, header
        self.on_open, self.on_data, self.on_error, self.on_close = on_open, on_data, on_error, on_close
        self.sent = []
        self.run_kwargs = None
        FakeApp.instances.append(self)

    def send(self, msg):
        self.sent.append(msg)

    def close(self):
        pass

    def run_forever(self, **kw):
        self.run_kwargs = kw
        script = FakeApp.sessions.pop(0) if FakeApp.sessions else "stop"
        if script == "stop":
            self.stream.stop_flag_for_test()
            return
        if isinstance(script, Exception):
            raise script
        self.on_open(self)
        for frame, kind in script:
            self.on_data(self, frame, kind, True)
        self.on_close(self, 1000, "bye")


class StreamTests(unittest.TestCase):
    def setUp(self):
        FakeApp.instances = []
        self.ticks: list[MarketTick] = []
        self.status: list[tuple[bool, str]] = []
        self.sleeps: list[float] = []
        self.clock = ManualClock(TS + timedelta(seconds=1))
        resolved = [ResolvedInstrument(RELIANCE, "2885"), ResolvedInstrument(TCS, "11536")]
        self.stream = SmartApiTickStream(
            lambda: StreamCredentials("J", "K", "C", "F"), resolved, self.clock, self.ticks.append,
            on_status=lambda c, w: self.status.append((c, w)), app_factory=self._factory, sleep=self.sleeps.append,
        )
        self.stream.stop_flag_for_test = self.stream._stop.set  # used by FakeApp to end the run loop

    def _factory(self, url, **kw):
        app = FakeApp(url, **kw)
        app.stream = self.stream
        return app

    def run_stream(self):
        self.stream.start()
        self.stream._thread.join(5)
        self.assertFalse(self.stream._thread.is_alive())

    def test_subscribes_parses_and_reconnects(self):
        FakeApp.sessions = [
            [(make_packet(token="2885"), 2), (b"pong", 1), (make_packet(token="11536", ltp=350000), 2),
             (make_packet(token="99999"), 2), (b"\x01junk", 2), ('{"errorCode":"E1"}', 1)],
            ConnectionResetError("reset"),
            [(make_packet(token="2885", seq=8), 2)],
            "stop",
        ]
        self.run_stream()
        self.assertEqual([t.instrument.symbol for t in self.ticks], ["RELIANCE", "TCS", "RELIANCE"])
        self.assertEqual(self.ticks[1].last_price, D("3500"))
        first = FakeApp.instances[0]
        self.assertEqual(json.loads(first.sent[0])["params"]["tokenList"][0]["tokens"], ["2885", "11536"])
        self.assertEqual(first.header["x-feed-token"], "F")
        ctx = first.run_kwargs["sslopt"]["context"]
        import ssl

        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(self.stream.dropped_packets, 2)
        self.assertEqual(self.stream.connects, 2)
        self.assertEqual([c for c, _ in self.status], [True, False, True, False])
        self.assertEqual(self.sleeps, [1.0, 2.0, 4.0])  # backoff between the 3 reconnects

    def test_stop_ends_thread(self):
        FakeApp.sessions = ["stop"]
        self.run_stream()
        self.stream.stop()

    def test_limits(self):
        with self.assertRaises(ValueError):
            SmartApiTickStream(lambda: None, [], self.clock, print)


class _History(QuoteSource):
    def fetch_ticks(self, instruments):
        raise AssertionError("not used")

    def fetch_intraday_candles(self, instrument, start, end):
        return ["history"]


class StreamingQuoteSourceTests(unittest.TestCase):
    def tick(self, inst=RELIANCE, price="100", sec=0):
        ts = TS + timedelta(seconds=sec)
        return MarketTick(inst, D(price), ts, ts)

    def test_drains_all_ticks_in_order(self):
        src = StreamingQuoteSource(_History())
        src.set_connected(True)
        for i in range(5):
            src.push(self.tick(price=str(100 + i), sec=i))
        src.push(self.tick(TCS, "3000"))
        got = src.fetch_ticks([RELIANCE])
        self.assertEqual([t.last_price for t in got], [D(100 + i) for i in range(5)])
        self.assertEqual(src.fetch_ticks([RELIANCE]), [])  # drained (TCS tick discarded: not requested)

    def test_disconnected_raises_only_when_nothing_buffered(self):
        src = StreamingQuoteSource(_History())
        with self.assertRaises(FeedDisconnected):
            src.fetch_ticks([RELIANCE])
        src.push(self.tick())
        self.assertEqual(len(src.fetch_ticks([RELIANCE])), 1)  # ticks received before the drop still count
        with self.assertRaises(FeedDisconnected):
            src.fetch_ticks([RELIANCE])

    def test_overflow_drops_oldest(self):
        src = StreamingQuoteSource(_History(), max_buffer=3)
        src.set_connected(True)
        for i in range(5):
            src.push(self.tick(price=str(100 + i), sec=i))
        self.assertEqual([t.last_price for t in src.fetch_ticks([RELIANCE])], [D(102), D(103), D(104)])
        self.assertEqual(src.overflowed, 2)

    def test_history_delegated_and_thread_safe_push(self):
        src = StreamingQuoteSource(_History())
        src.set_connected(True)
        self.assertEqual(src.fetch_intraday_candles(RELIANCE, TS, TS), ["history"])
        threads = [threading.Thread(target=lambda: [src.push(self.tick()) for _ in range(500)]) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(src.fetch_ticks([RELIANCE])), 2000)


if __name__ == "__main__":
    unittest.main()
