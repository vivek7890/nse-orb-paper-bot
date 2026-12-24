import io
import json
import unittest
import urllib.error
from datetime import datetime, timedelta
from decimal import Decimal as D
from unittest import mock

from trading_bot.brokers.smartapi import client as client_mod
from trading_bot.brokers.smartapi.client import SmartApiClient, SmartApiCredentials, SmartApiError
from trading_bot.brokers.smartapi.instruments import resolve_from_records
from trading_bot.brokers.smartapi.market_data import (
    SmartApiQuoteSource,
    parse_candle_row,
    parse_exchange_time,
    parse_quote,
)
from trading_bot.brokers.smartapi.totp import totp
from trading_bot.domain import IST, ManualClock

from .helpers import NOW, RELIANCE

RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # base32("12345678901234567890")
CREDS = SmartApiCredentials("key123", "A123", "1234", RFC_SECRET)


class TotpTests(unittest.TestCase):
    def test_rfc6238_vectors_sha1(self):
        # RFC 6238 Appendix B (8-digit values; TOTP-6 is the last six digits)
        self.assertEqual(totp(RFC_SECRET, at=59, digits=8), "94287082")
        self.assertEqual(totp(RFC_SECRET, at=1111111109, digits=8), "07081804")
        self.assertEqual(totp(RFC_SECRET, at=1234567890), "005924")

    def test_bad_secret(self):
        for bad in ("", "not base32 !!"):
            with self.assertRaises(ValueError):
                totp(bad)


class CredentialTests(unittest.TestCase):
    def test_from_env_requires_all(self):
        with self.assertRaises(SmartApiError) as cm:
            SmartApiCredentials.from_env({"ANGEL_API_KEY": "x"})
        self.assertIn("ANGEL_TOTP_SECRET", str(cm.exception))

    def test_repr_hides_secrets(self):
        text = repr(CREDS) + repr(SmartApiClient(CREDS))
        for secret in ("key123", "1234", RFC_SECRET, "A123"):
            self.assertNotIn(secret, text)


class QuoteParsingTests(unittest.TestCase):
    ITEM = {
        "exchange": "NSE", "tradingSymbol": "RELIANCE-EQ", "symbolToken": "2885",
        "ltp": D("1012.4"), "exchFeedTime": "18-Nov-2026 10:29:59", "tradeVolume": 1234567,
        "depth": {"buy": [{"price": D("1012.3"), "quantity": 10}], "sell": [{"price": D("1012.5"), "quantity": 5}]},
    }

    def test_parses_full_quote(self):
        t = parse_quote(self.ITEM, RELIANCE, NOW)
        self.assertEqual(t.last_price, D("1012.4"))
        self.assertEqual(t.exchange_timestamp, datetime(2026, 11, 18, 10, 29, 59, tzinfo=IST))
        self.assertEqual((t.bid, t.ask, t.volume), (D("1012.3"), D("1012.5"), 1234567))

    def test_iso_timestamp_accepted(self):
        self.assertEqual(parse_exchange_time("2026-11-18T10:29:59+05:30"), datetime(2026, 11, 18, 10, 29, 59, tzinfo=IST))

    def test_malformed_quotes_dropped(self):
        for patch in ({"ltp": None}, {"ltp": "abc"}, {"ltp": 0}, {"exchFeedTime": "yesterday"}, {"exchFeedTime": None}):
            item = {**self.ITEM, **patch}
            self.assertIsNone(parse_quote(item, RELIANCE, NOW), patch)
        self.assertIsNone(parse_quote("garbage", RELIANCE, NOW))

    def test_crossed_or_missing_depth_ignored(self):
        crossed = {**self.ITEM, "depth": {"buy": [{"price": 1013}], "sell": [{"price": 1012}]}}
        t = parse_quote(crossed, RELIANCE, NOW)
        self.assertIsNone(t.bid)
        self.assertIsNone(t.ask)
        t = parse_quote({**self.ITEM, "depth": None}, RELIANCE, NOW)
        self.assertIsNotNone(t)

    def test_candle_row(self):
        c = parse_candle_row(["2026-11-18T09:15:00+05:30", 1000, 1010, 995, 1005, 5000], RELIANCE)
        self.assertEqual((c.start.time().isoformat(), c.high, c.volume), ("09:15:00", D(1010), 5000))
        self.assertIsNone(parse_candle_row(["2026-11-18T09:15:00+05:30", 1000, 990, 995, 1005, 1], RELIANCE))
        self.assertIsNone(parse_candle_row([1, 2], RELIANCE))


class InstrumentMasterTests(unittest.TestCase):
    RECORDS = [
        {"token": "2885", "symbol": "RELIANCE-EQ", "name": "RELIANCE", "lotsize": "1", "exch_seg": "NSE", "tick_size": "10.000000"},
        {"token": "3045", "symbol": "SBIN-EQ", "name": "SBIN", "lotsize": "1", "exch_seg": "NSE", "tick_size": "5.000000"},
        {"token": "2031", "symbol": "M&M-EQ", "name": "M&M", "lotsize": "1", "exch_seg": "NSE", "tick_size": "10.000000"},
        {"token": "500325", "symbol": "RELIANCE", "name": "RELIANCE", "lotsize": "1", "exch_seg": "BSE", "tick_size": "5.000000"},
    ]

    def test_tick_size_is_paise(self):
        r = {x.instrument.symbol: x for x in resolve_from_records(["RELIANCE", "SBIN", "M&M"], self.RECORDS)}
        self.assertEqual(r["RELIANCE"].instrument.tick_size, D("0.1"))
        self.assertEqual(r["SBIN"].instrument.tick_size, D("0.05"))
        self.assertEqual(r["RELIANCE"].token, "2885")
        self.assertEqual(r["M&M"].token, "2031")

    def test_missing_symbol_fails(self):
        with self.assertRaises(ValueError):
            resolve_from_records(["NOPE"], self.RECORDS)


class _Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _ok(data):
    return _Resp(json.dumps({"status": True, "message": "SUCCESS", "errorcode": "", "data": data}).encode())


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.replies = []

        def fake_urlopen(req, timeout, context):
            self.calls.append((req.full_url, dict(req.header_items()), json.loads(req.data)))
            r = self.replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r

        patcher = mock.patch.object(client_mod.urllib.request, "urlopen", fake_urlopen)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_login_then_quote_sends_bearer(self):
        self.replies = [_ok({"jwtToken": "Bearer JWT1", "refreshToken": "R", "feedToken": "F"}), _ok({"fetched": []})]
        c = SmartApiClient(CREDS)
        c.quote("FULL", {"NSE": ["2885"]})
        login_url, login_headers, login_body = self.calls[0]
        self.assertTrue(login_url.endswith("/rest/auth/angelbroking/user/v1/loginByPassword"))
        self.assertEqual(set(login_body), {"clientcode", "password", "totp"})
        self.assertNotIn("Authorization", login_headers)
        self.assertEqual(login_headers["X-privatekey"], "key123")
        url, headers, body = self.calls[1]
        self.assertTrue(url.endswith("/rest/secure/angelbroking/market/v1/quote"))
        self.assertEqual(headers["Authorization"], "Bearer JWT1")
        self.assertEqual(body, {"mode": "FULL", "exchangeTokens": {"NSE": ["2885"]}})

    def test_error_envelope_raises(self):
        self.replies = [_Resp(json.dumps({"status": False, "message": "Invalid totp", "errorcode": "AB1050"}).encode())]
        with self.assertRaises(SmartApiError) as cm:
            SmartApiClient(CREDS).login()
        self.assertEqual(cm.exception.code, "AB1050")

    def test_transport_and_garbage_raise_smartapi_error(self):
        self.replies = [urllib.error.URLError("down")]
        with self.assertRaises(SmartApiError):
            SmartApiClient(CREDS).login()
        self.replies = [_Resp(b"<html>")]
        with self.assertRaises(SmartApiError):
            SmartApiClient(CREDS).login()

    def test_relogin_once_on_expired_token(self):
        expired = _Resp(json.dumps({"status": False, "message": "Invalid Token", "errorcode": "AG8001"}).encode())
        self.replies = [_ok({"jwtToken": "J1"}), expired, _ok({"jwtToken": "J2"}), _ok({"fetched": []})]
        c = SmartApiClient(CREDS, min_relogin_interval=0)
        c.quote("LTP", {"NSE": ["1"]})
        self.assertEqual(self.calls[3][1]["Authorization"], "Bearer J2")

    def test_client_has_no_order_methods(self):
        names = [n for n in dir(SmartApiClient) if not n.startswith("__")]
        for word in ("order", "place", "modify", "cancel", "gtt"):
            self.assertFalse([n for n in names if word in n.lower()], word)
        self.assertFalse([r for r in client_mod.ROUTES.values() if "order" in r.lower()])


class QuoteSourceTests(unittest.TestCase):
    def test_maps_tokens_and_drops_bad_items(self):
        from trading_bot.brokers.smartapi.instruments import ResolvedInstrument

        client = mock.Mock()
        client.quote.return_value = {"fetched": [
            {**QuoteParsingTests.ITEM},
            {"symbolToken": "2885", "ltp": None},
            {"symbolToken": "99999", "ltp": 5, "exchFeedTime": "18-Nov-2026 10:29:59"},
        ], "unfetched": []}
        src = SmartApiQuoteSource(client, [ResolvedInstrument(RELIANCE, "2885")], ManualClock(NOW))
        ticks = src.fetch_ticks([RELIANCE])
        self.assertEqual(len(ticks), 1)
        self.assertEqual(src.dropped_quotes, 2)

    def test_candles_filtered_to_window(self):
        from trading_bot.brokers.smartapi.instruments import ResolvedInstrument

        client = mock.Mock()
        client.candles.return_value = [
            ["2026-11-18T09:15:00+05:30", 1000, 1001, 999, 1000, 10],
            ["2026-11-18T09:16:00+05:30", 1000, 1002, 999, 1001, 10],
            ["bad"],
        ]
        src = SmartApiQuoteSource(client, [ResolvedInstrument(RELIANCE, "2885")], ManualClock(NOW), sleep=lambda s: None)
        start = datetime(2026, 11, 18, 9, 15, tzinfo=IST)
        out = src.fetch_intraday_candles(RELIANCE, start, start + timedelta(minutes=1))
        self.assertEqual([c.start for c in out], [start])
        self.assertEqual(client.candles.call_args.args, ("NSE", "2885", "ONE_MINUTE", "2026-11-18 09:15", "2026-11-18 09:16"))


if __name__ == "__main__":
    unittest.main()
