import unittest
from datetime import datetime, time, timedelta
from decimal import Decimal as D

from trading_bot.domain import (
    IST,
    Candle,
    Exchange,
    Instrument,
    ManualClock,
    MarketTick,
    OrderType,
    Segment,
    Side,
    SignalIntent,
)
from trading_bot.brokers.interfaces import SubmissionOutcome
from trading_bot.execution.paper import ChargeModel, PaperExecutor, round_to_tick
from trading_bot.market_data.candles import CandleBuilder, aggregate
from trading_bot.strategies import OpeningRangeBreakout, OrbParams, StrategyContext

from .helpers import SESSION_DATE, entry_request, exit_request, session

REL = Instrument("RELIANCE", Exchange.NSE, Segment.CASH_EQUITY, tick_size=D("0.1"))
OPEN = datetime(2026, 11, 18, 9, 15, tzinfo=IST)


def at(h, m, s=0):
    return datetime(2026, 11, 18, h, m, s, tzinfo=IST)


def tk(ts, price, vol=None, bid=None, ask=None, inst=REL):
    return MarketTick(inst, D(str(price)), ts, ts, volume=vol,
                      bid=D(str(bid)) if bid else None, ask=D(str(ask)) if ask else None)


def bar(start, o, h, l, c, minutes=5, inst=REL):
    return Candle(inst, start, start + timedelta(minutes=minutes), D(str(o)), D(str(h)), D(str(l)), D(str(c)), 100)


class CandleBuilderTests(unittest.TestCase):
    def test_buckets_aligned_to_open_and_volume_delta(self):
        b = CandleBuilder(REL, session(), 5)
        self.assertEqual(b.add(tk(at(9, 15, 1), 100, vol=1000)), [])
        b.add(tk(at(9, 17), 105, vol=1500))
        b.add(tk(at(9, 19, 59), 99, vol=1800))
        out = b.add(tk(at(9, 20, 0), 101, vol=2000))
        self.assertEqual(len(out), 1)
        c = out[0]
        self.assertEqual((c.start, c.end), (at(9, 15), at(9, 20)))
        self.assertEqual((c.open, c.high, c.low, c.close, c.volume), (D(100), D(105), D(99), D(99), 800))
        out = b.add(tk(at(9, 25, 1), 102, vol=2600))
        self.assertEqual(out[0].volume, 200)  # 09:20 bar: cumulative 1800 (prev close) -> 2000

    def test_pre_open_and_late_ticks_ignored(self):
        b = CandleBuilder(REL, session(), 5)
        self.assertEqual(b.add(tk(at(9, 14, 59), 100)), [])
        b.add(tk(at(9, 21), 100))
        self.assertEqual(b.add(tk(at(9, 19), 120)), [])
        self.assertEqual(b.flush_due(at(9, 26))[0].high, D(100))

    def test_flush_due_respects_grace(self):
        b = CandleBuilder(REL, session(), 5)
        b.add(tk(at(9, 16), 100))
        self.assertEqual(b.flush_due(at(9, 20, 1)), [])
        self.assertEqual(len(b.flush_due(at(9, 20, 5))), 1)
        self.assertEqual(b.flush_due(at(9, 30)), [])

    def test_aggregate_skips_incomplete_buckets(self):
        minutes = [bar(OPEN + timedelta(minutes=i), 100, 101 + i, 99, 100, minutes=1) for i in range(10) if i != 7]
        out = aggregate(minutes, session(), 5)
        self.assertEqual([c.start for c in out], [OPEN])
        self.assertEqual(out[0].high, D(105))


class OrbTests(unittest.TestCase):
    def setUp(self):
        self.s = OpeningRangeBreakout(OrbParams(range_minutes=15))
        self.sess = session()

    def ctx(self, now, pos=0, price=None):
        return StrategyContext(now, self.sess, REL, tk(now, price) if price else None, (), pos)

    def build_range(self, high=1010, low=1000):
        for i in range(3):
            st = OPEN + timedelta(minutes=5 * i)
            self.assertEqual(self.s.on_candle(bar(st, low + 2, high, low, low + 5), self.ctx(st + timedelta(minutes=5))), ())

    def test_breakout_entry_with_range_low_stop(self):
        self.build_range()
        self.assertEqual(self.s.on_candle(bar(at(9, 30), 1005, 1009, 1004, 1008), self.ctx(at(9, 35))), ())
        sigs = self.s.on_candle(bar(at(9, 35), 1008, 1013, 1007, 1012), self.ctx(at(9, 40)))
        self.assertEqual(len(sigs), 1)
        sig = sigs[0]
        self.assertEqual((sig.side, sig.intent, sig.reference_price, sig.stop_loss_price),
                         (Side.BUY, SignalIntent.ENTRY, D(1012), D(1000)))
        self.s.on_entry_fill()  # as ExecutionService does once the entry fill is confirmed
        # only one entry per day
        self.assertEqual(self.s.on_candle(bar(at(9, 40), 1012, 1020, 1011, 1019), self.ctx(at(9, 45))), ())

    def test_gap_in_opening_range_disables_day(self):
        self.s.on_candle(bar(OPEN, 1000, 1010, 1000, 1005), self.ctx(at(9, 20)))
        self.s.on_candle(bar(at(9, 25), 1000, 1010, 1000, 1005), self.ctx(at(9, 30)))
        self.assertEqual(self.s.on_candle(bar(at(9, 35), 1010, 1030, 1010, 1029), self.ctx(at(9, 40))), ())
        self.assertIn("gap", self.s.status)

    def test_late_start_without_range_disables_day(self):
        self.assertEqual(self.s.on_candle(bar(at(10, 0), 1010, 1030, 1010, 1029), self.ctx(at(10, 5))), ())
        self.assertIn("no trading today", self.s.status)

    def test_too_wide_range_skipped(self):
        self.build_range(high=1030, low=1000)  # 2.9 % > 2 %
        self.assertEqual(self.s.on_candle(bar(at(9, 30), 1030, 1040, 1030, 1039), self.ctx(at(9, 35))), ())
        self.assertIn("range width", self.s.status)

    def test_no_entry_after_cutoff_or_when_holding(self):
        self.build_range()
        self.assertEqual(self.s.on_candle(bar(at(14, 45), 1012, 1013, 1011, 1012), self.ctx(at(14, 50))), ())
        self.assertEqual(self.s.on_candle(bar(at(9, 35), 1012, 1013, 1011, 1012), self.ctx(at(9, 40), pos=10)), ())

    def test_exits_stop_target_squareoff_and_retry_throttle(self):
        self.build_range()
        self.s.on_candle(bar(at(9, 35), 1008, 1013, 1007, 1012), self.ctx(at(9, 40)))  # target 1036
        self.assertEqual(self.s.on_tick(self.ctx(at(9, 41), pos=10, price=1020)), ())
        self.assertEqual(self.s.on_tick(self.ctx(at(9, 42), pos=10, price=1036))[0].rationale[:10], "target hit")
        self.assertEqual(self.s.on_tick(self.ctx(at(9, 42, 2), pos=10, price=1036)), ())  # throttled
        self.assertEqual(self.s.on_tick(self.ctx(at(9, 42, 6), pos=10, price=999))[0].rationale[:8], "stop hit")
        self.assertEqual(self.s.on_tick(self.ctx(at(15, 10), pos=10, price=1020))[0].rationale, "square-off time")
        self.assertEqual(self.s.on_tick(self.ctx(at(9, 50), pos=0, price=999)), ())

    def test_signal_ids_are_valid_for_symbols_with_ampersand(self):
        mm = Instrument("M&M", Exchange.NSE, Segment.CASH_EQUITY)
        s = OpeningRangeBreakout()
        ctx = lambda now: StrategyContext(now, self.sess, mm, None, (), 0)  # noqa: E731
        for i in range(3):
            st = OPEN + timedelta(minutes=5 * i)
            s.on_candle(bar(st, 1002, 1010, 1000, 1005, inst=mm), ctx(st + timedelta(minutes=5)))
        sig = s.on_candle(bar(at(9, 30), 1008, 1013, 1007, 1012, inst=mm), ctx(at(9, 35)))[0]
        self.assertNotIn("&", sig.signal_id)


class PaperExecutorTests(unittest.TestCase):
    def setUp(self):
        self.clock = ManualClock(at(10, 0))
        self.tick = tk(at(10, 0), "1012.37", bid="1012.30", ask="1012.40")
        self.ex = PaperExecutor(clock=self.clock, latest_tick=lambda i: self.tick, slippage_bps=D("5"))

    def req(self, **kw):
        from dataclasses import replace
        return replace(entry_request(**kw), instrument=REL)

    def test_buy_fills_at_ask_plus_slippage_rounded_up_to_tick(self):
        r = self.ex.submit_order("ORD-1", self.req(stop="1000"))
        self.assertIs(r.outcome, SubmissionOutcome.ACCEPTED)
        fill = self.ex.pop_fills()[0]
        self.assertEqual(fill.price, D("1013.0"))  # 1012.40 * 1.0005 = 1012.906 -> rounded UP to 0.1
        self.assertEqual(self.ex.pop_fills(), [])
        self.assertEqual(self.ex.positions()[0].quantity, 10)

    def test_sell_requires_held_quantity(self):
        from dataclasses import replace
        sell = replace(exit_request(quantity=10), instrument=REL)
        self.assertIs(self.ex.submit_order("ORD-2", sell).outcome, SubmissionOutcome.REJECTED)
        self.ex.submit_order("ORD-1", self.req(stop="1000"))
        self.ex.pop_fills()
        self.assertIs(self.ex.submit_order("ORD-3", sell).outcome, SubmissionOutcome.ACCEPTED)
        f = self.ex.pop_fills()[0]
        self.assertEqual(f.price, D("1011.7"))  # 1012.30 * 0.9995 = 1011.79 -> floor to 0.1
        self.assertEqual(self.ex.positions()[0].quantity, 0)

    def test_stale_quote_and_limit_orders_rejected(self):
        self.clock.advance(timedelta(seconds=10))
        self.assertIs(self.ex.submit_order("ORD-1", self.req(stop="1000")).outcome, SubmissionOutcome.REJECTED)
        self.clock.set(at(10, 0))
        lim = self.req(stop="1000", order_type=OrderType.LIMIT, limit="1012")
        self.assertIs(self.ex.submit_order("ORD-2", lim).outcome, SubmissionOutcome.REJECTED)
        self.assertEqual(len(self.ex.list_order_reports()), 2)

    def test_round_to_tick(self):
        self.assertEqual(round_to_tick(D("100.01"), D("0.05"), up=True), D("100.05"))
        self.assertEqual(round_to_tick(D("100.04"), D("0.05"), up=False), D("100.00"))

    def test_charges_model(self):
        cm = ChargeModel()
        buy = cm.charges(Side.BUY, 100, D("1000"))   # turnover 1,00,000
        sell = cm.charges(Side.SELL, 100, D("1000"))
        # brokerage 20 + txn 2.97 + sebi 0.10 + gst 18% of 23.07 = 4.1526 (+ stamp 3 buy | + stt 25 sell)
        self.assertEqual(buy, D("30.22"))
        self.assertEqual(sell, D("52.22"))
        self.assertEqual(cm.charges(Side.BUY, 1, D("100")), D("0.12"))  # 0.1 % brokerage below Rs 20 cap


if __name__ == "__main__":
    unittest.main()
