"""Short-side support: sizing, paper book, trade-log maths, strategy settings. Flags default OFF."""

import unittest
from datetime import timedelta
from decimal import Decimal as D

from trading_bot.domain import DomainValidationError, ManualClock, Side, SignalIntent
from trading_bot.domain.errors import ConfigurationError
from trading_bot.execution import PaperExecutor
from trading_bot.risk.sizing import size_long_entry, size_short_entry
from trading_bot.storage.trade_log import _is_short, summarize
from trading_bot.strategies.orb import OrbParams

from .helpers import NOW, RELIANCE, entry_request, tick


def make_exec(allow_short, book=None):
    """A PaperExecutor with only the attributes _reject_reason/_apply_to_book use."""
    ex = object.__new__(PaperExecutor)
    ex._clock = ManualClock(NOW)
    ex._latest = lambda inst: tick(inst, "1000")
    ex._max_age = timedelta(seconds=5)
    ex._book = dict(book or {})
    ex._allow_short = allow_short
    return ex


def short_book(qty, avg="1000"):
    return {RELIANCE.instrument_id: (RELIANCE, -qty, D(avg))}


def long_book(qty, avg="1000"):
    return {RELIANCE.instrument_id: (RELIANCE, qty, D(avg))}


class SizingTests(unittest.TestCase):
    KW = dict(equity=D("100000"), max_risk_pct=D("0.005"), available_cash=D("100000"), lot_size=1)

    def test_short_mirrors_long(self):
        self.assertEqual(size_long_entry(entry_price=D("100"), stop_loss_price=D("98"), **self.KW), 250)
        self.assertEqual(size_short_entry(entry_price=D("100"), stop_loss_price=D("102"), **self.KW), 250)

    def test_short_limited_by_cash(self):
        kw = {**self.KW, "available_cash": D("10000")}
        self.assertEqual(size_short_entry(entry_price=D("100"), stop_loss_price=D("102"), **kw), 100)

    def test_stop_must_be_on_the_correct_side(self):
        with self.assertRaises(DomainValidationError):
            size_short_entry(entry_price=D("100"), stop_loss_price=D("98"), **self.KW)
        with self.assertRaises(DomainValidationError):
            size_long_entry(entry_price=D("100"), stop_loss_price=D("102"), **self.KW)


class PaperBookTests(unittest.TestCase):
    def test_short_open_partial_cover_full_cover(self):
        ex = make_exec(True)
        ex._apply_to_book(RELIANCE, Side.SELL, 10, D("100"))
        self.assertEqual(ex._book[RELIANCE.instrument_id][1:], (-10, D("100")))
        ex._apply_to_book(RELIANCE, Side.BUY, 4, D("96"))
        self.assertEqual(ex._book[RELIANCE.instrument_id][1:], (-6, D("100")))  # average unchanged on cover
        ex._apply_to_book(RELIANCE, Side.BUY, 6, D("96"))
        self.assertEqual(ex._book[RELIANCE.instrument_id][1:], (0, D("0")))

    def test_long_average_unchanged_behaviour(self):
        ex = make_exec(False)
        ex._apply_to_book(RELIANCE, Side.BUY, 10, D("100"))
        ex._apply_to_book(RELIANCE, Side.BUY, 10, D("110"))
        self.assertEqual(ex._book[RELIANCE.instrument_id][1:], (20, D("105")))
        ex._apply_to_book(RELIANCE, Side.SELL, 20, D("108"))
        self.assertEqual(ex._book[RELIANCE.instrument_id][1:], (0, D("0")))

    def test_short_entry_refused_unless_enabled(self):
        req = entry_request(side=Side.SELL, quantity=10, stop="1010")
        self.assertIn("no shorting", make_exec(False)._reject_reason(req))
        self.assertEqual(make_exec(True)._reject_reason(req), "")

    def test_selling_more_than_a_long_is_still_refused_when_enabled(self):
        req = entry_request(side=Side.SELL, intent=SignalIntent.EXIT, quantity=15, stop=None)
        self.assertNotEqual(make_exec(True, long_book(10))._reject_reason(req), "")

    def test_cover_cannot_flip_to_long(self):
        ex = make_exec(True, short_book(10))
        too_big = entry_request(side=Side.BUY, intent=SignalIntent.EXIT, quantity=15, stop=None)
        exact = entry_request(side=Side.BUY, intent=SignalIntent.EXIT, quantity=10, stop=None)
        self.assertIn("would flip", ex._reject_reason(too_big))
        self.assertEqual(ex._reject_reason(exact), "")


class TradeLogMathTests(unittest.TestCase):
    def test_is_short_detection(self):
        self.assertTrue(_is_short({"entry_price": "100", "stop_loss": "102", "target": "96"}))
        self.assertFalse(_is_short({"entry_price": "100", "stop_loss": "98", "target": "104"}))
        # breakeven: stop moved to entry, so the target decides
        self.assertTrue(_is_short({"entry_price": "100", "stop_loss": "100", "target": "96"}))
        self.assertFalse(_is_short({"entry_price": "100", "stop_loss": "100", "target": "104"}))

    def test_short_r_multiples(self):
        stopped = {"status": "SL_HIT", "pnl": "-100", "entry_price": "100", "stop_loss": "102",
                   "exit_price": "102", "target": "96"}
        s = summarize([stopped])
        self.assertEqual(D(s["avg_rr"]), D("-1"))
        self.assertEqual(D(s["avg_planned_rr"]), D("2"))

    def test_winning_short_has_positive_r(self):
        won = {"status": "TARGET_HIT", "pnl": "200", "entry_price": "100", "stop_loss": "102",
               "exit_price": "96", "target": "96"}
        self.assertEqual(D(summarize([won])["avg_rr"]), D("2"))

    def test_long_r_multiples_unchanged(self):
        won = {"status": "TARGET_HIT", "pnl": "200", "entry_price": "100", "stop_loss": "98",
               "exit_price": "104", "target": "104"}
        s = summarize([won])
        self.assertEqual(D(s["avg_rr"]), D("2"))
        self.assertEqual(D(s["avg_planned_rr"]), D("2"))


class OrbParamsTests(unittest.TestCase):
    def test_defaults_are_off(self):
        p = OrbParams()
        self.assertIs(p.allow_short, False)
        self.assertEqual(p.breakout_buffer_pct, D("0"))

    def test_valid_values(self):
        p = OrbParams(allow_short=True, breakout_buffer_pct=D("0.001"))
        self.assertTrue(p.allow_short)

    def test_invalid_values_rejected(self):
        for bad in (D("-0.1"), D("0.05"), "0.001", 0.001):
            with self.assertRaises(ConfigurationError):
                OrbParams(breakout_buffer_pct=bad)
        with self.assertRaises(ConfigurationError):
            OrbParams(allow_short="yes")


if __name__ == "__main__":
    unittest.main()
