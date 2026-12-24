import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal as D

from trading_bot.domain import (
    IST,
    AccountBalance,
    Candle,
    DomainValidationError,
    Exchange,
    Instrument,
    MarketTick,
    OrderFill,
    OrderRequest,
    OrderType,
    Position,
    ProductType,
    RiskCheckResult,
    RiskDecision,
    Segment,
    Side,
    SignalIntent,
    TradeRecord,
    TradingSession,
    TradingSignal,
)

from .helpers import NOW, RELIANCE, entry_request


class InstrumentTests(unittest.TestCase):
    def test_valid_symbols(self):
        for sym in ("RELIANCE", "M&M", "BAJAJ-AUTO", "3MINDIA"):
            self.assertEqual(Instrument(sym, Exchange.NSE, Segment.CASH_EQUITY).symbol, sym)

    def test_instrument_id_is_broker_independent(self):
        self.assertEqual(RELIANCE.instrument_id, "NSE:RELIANCE")

    def test_invalid_symbols_rejected(self):
        for sym in ("", "reliance", "RELI ANCE", "A" * 31, None, "-ABC"):
            with self.assertRaises(DomainValidationError, msg=sym):
                Instrument(sym, Exchange.NSE, Segment.CASH_EQUITY)

    def test_exchange_must_be_enum(self):
        with self.assertRaises(DomainValidationError):
            Instrument("TCS", "NSE", Segment.CASH_EQUITY)

    def test_tick_and_lot_validation(self):
        with self.assertRaises(DomainValidationError):
            Instrument("TCS", Exchange.NSE, Segment.CASH_EQUITY, tick_size=D("0"))
        with self.assertRaises(DomainValidationError):
            Instrument("TCS", Exchange.NSE, Segment.CASH_EQUITY, lot_size=0)

    def test_float_prices_rejected(self):
        with self.assertRaises(DomainValidationError):
            Instrument("TCS", Exchange.NSE, Segment.CASH_EQUITY, tick_size=0.05)

    def test_string_numbers_become_decimal(self):
        i = Instrument("TCS", Exchange.NSE, Segment.CASH_EQUITY, tick_size="0.05")
        self.assertIsInstance(i.tick_size, D)


class MarketTickTests(unittest.TestCase):
    def test_valid(self):
        t = MarketTick(RELIANCE, D("1000.5"), NOW, NOW, volume=10, bid=D("1000"), ask=D("1001"))
        self.assertEqual(t.last_price, D("1000.5"))

    def test_non_positive_price(self):
        for p in (D("0"), D("-1"), D("NaN"), D("Infinity")):
            with self.assertRaises(DomainValidationError):
                MarketTick(RELIANCE, p, NOW, NOW)

    def test_naive_timestamp_rejected(self):
        with self.assertRaises(DomainValidationError):
            MarketTick(RELIANCE, D("1"), datetime(2026, 11, 18, 10, 0), NOW)

    def test_crossed_quote_rejected(self):
        with self.assertRaises(DomainValidationError):
            MarketTick(RELIANCE, D("1"), NOW, NOW, bid=D("2"), ask=D("1"))

    def test_negative_volume(self):
        with self.assertRaises(DomainValidationError):
            MarketTick(RELIANCE, D("1"), NOW, NOW, volume=-1)


class CandleTests(unittest.TestCase):
    def make(self, **kw):
        base = dict(instrument=RELIANCE, start=NOW, end=NOW + timedelta(minutes=5), open=D("10"), high=D("12"), low=D("9"), close=D("11"), volume=100)
        base.update(kw)
        return Candle(**base)

    def test_valid(self):
        self.assertEqual(self.make().interval, timedelta(minutes=5))

    def test_inconsistent_ohlc(self):
        with self.assertRaises(DomainValidationError):
            self.make(high=D("10.5"))  # below close
        with self.assertRaises(DomainValidationError):
            self.make(low=D("10.5"))  # above open

    def test_end_before_start(self):
        with self.assertRaises(DomainValidationError):
            self.make(end=NOW)


class SignalTests(unittest.TestCase):
    def make(self, **kw):
        base = dict(signal_id="S1", strategy_id="orb", instrument=RELIANCE, side=Side.BUY, intent=SignalIntent.ENTRY,
                    generated_at=NOW, reference_price=D("100"), stop_loss_price=D("99"))
        base.update(kw)
        return TradingSignal(**base)

    def test_valid(self):
        self.assertEqual(self.make().side, Side.BUY)

    def test_entry_requires_stop(self):
        with self.assertRaises(DomainValidationError):
            self.make(stop_loss_price=None)

    def test_stop_on_wrong_side(self):
        with self.assertRaises(DomainValidationError):
            self.make(stop_loss_price=D("101"))
        with self.assertRaises(DomainValidationError):
            self.make(side=Side.SELL, stop_loss_price=D("99"))

    def test_side_must_be_enum(self):
        with self.assertRaises(DomainValidationError):
            self.make(side="BUY")

    def test_bad_identifier(self):
        with self.assertRaises(DomainValidationError):
            self.make(signal_id="has space")

    def test_exit_needs_no_stop(self):
        self.assertIsNone(self.make(intent=SignalIntent.EXIT, side=Side.SELL, stop_loss_price=None).stop_loss_price)


class OrderRequestTests(unittest.TestCase):
    def test_valid_market(self):
        self.assertEqual(entry_request().quantity, 10)

    def test_quantity_validation(self):
        for q in (0, -5, True, 1.5):
            with self.assertRaises(DomainValidationError, msg=q):
                entry_request(quantity=q)

    def test_lot_size_multiple(self):
        inst = Instrument("X", Exchange.NSE, Segment.CASH_EQUITY, lot_size=5)
        with self.assertRaises(DomainValidationError):
            entry_request(instrument=inst, quantity=7)

    def test_limit_requires_price(self):
        with self.assertRaises(DomainValidationError):
            entry_request(order_type=OrderType.LIMIT)
        self.assertEqual(entry_request(order_type=OrderType.LIMIT, limit="1000.05").limit_price, D("1000.05"))

    def test_market_must_not_have_limit(self):
        with self.assertRaises(DomainValidationError):
            entry_request(limit="1000")

    def test_tick_size_enforced(self):
        with self.assertRaises(DomainValidationError):
            entry_request(order_type=OrderType.LIMIT, limit="1000.03")

    def test_entry_requires_stop(self):
        with self.assertRaises(DomainValidationError):
            entry_request(stop=None)

    def test_stop_order_requires_trigger(self):
        with self.assertRaises(DomainValidationError):
            OrderRequest("R", "s", RELIANCE, Side.BUY, SignalIntent.ENTRY, 1, OrderType.STOP_MARKET, ProductType.INTRADAY, NOW, stop_loss_price=D("90"))


class OtherModelTests(unittest.TestCase):
    def test_fill(self):
        with self.assertRaises(DomainValidationError):
            OrderFill("F1", "ORD-1", 0, D("1"), NOW)
        with self.assertRaises(DomainValidationError):
            OrderFill("F1", "ORD-1", 1, D("1"), NOW, charges=D("-1"))

    def test_position(self):
        p = Position(RELIANCE, 10, D("100"))
        self.assertEqual(p.unrealized_pnl(D("105")), D("50"))
        self.assertTrue(Position(RELIANCE, 0, D("0")).is_flat)
        with self.assertRaises(DomainValidationError):
            Position(RELIANCE, 10, D("0"))

    def test_account(self):
        with self.assertRaises(DomainValidationError):
            AccountBalance(D("-1"), D("1"), D("1"), NOW)
        with self.assertRaises(DomainValidationError):
            AccountBalance(D("1"), D("0"), D("1"), NOW)

    def test_risk_decision_consistency(self):
        ok = RiskCheckResult("a", True, "fine")
        bad = RiskCheckResult("b", False, "nope")
        with self.assertRaises(DomainValidationError):
            RiskDecision("R1", True, (ok, bad), NOW)
        with self.assertRaises(DomainValidationError):
            RiskDecision("R1", True, (), NOW)
        d = RiskDecision("R1", False, (ok, bad), NOW)
        self.assertEqual(d.reasons, ("b: nope",))

    def test_risk_check_needs_message(self):
        with self.assertRaises(DomainValidationError):
            RiskCheckResult("a", True, "")

    def test_trade_record(self):
        t = TradeRecord("T1", "s", RELIANCE, Side.BUY, 10, D("100"), D("110"), NOW, NOW, D("100"), D("5"))
        self.assertEqual(t.net_pnl, D("95"))
        with self.assertRaises(DomainValidationError):
            TradeRecord("T1", "s", RELIANCE, Side.BUY, 10, D("100"), D("110"), NOW, NOW - timedelta(1), D("100"))

    def test_session_windows(self):
        s = TradingSession.nse_equity(date(2026, 11, 18))
        at = lambda h, m: datetime(2026, 11, 18, h, m, tzinfo=IST)  # noqa: E731
        self.assertFalse(s.entries_allowed(at(9, 0)))
        self.assertTrue(s.entries_allowed(at(9, 15)))
        self.assertFalse(s.entries_allowed(at(14, 45)))
        self.assertTrue(s.exits_allowed(at(15, 0)))
        self.assertFalse(s.exits_allowed(at(15, 30)))
        holiday = TradingSession.nse_equity(date(2026, 11, 18), is_trading_day=False)
        self.assertFalse(holiday.entries_allowed(at(10, 0)))

    def test_session_order_validated(self):
        from datetime import time
        with self.assertRaises(DomainValidationError):
            TradingSession.nse_equity(date(2026, 11, 18), entry_cutoff=time(15, 20), square_off=time(15, 10))


if __name__ == "__main__":
    unittest.main()
