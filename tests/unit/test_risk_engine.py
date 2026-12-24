import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D

from trading_bot.domain import IST, ConfigurationError, OrderType, ProductType, Side
from trading_bot.risk import ALL_CHECKS, RiskContext, RiskEngine, RiskLimits, size_long_entry

from .helpers import NIFTY_FUT, NOW, RELIANCE, TCS, account, entry_request, exit_request, long_position, session, tick


def ctx(**overrides) -> RiskContext:
    base = dict(
        now=NOW,
        session=session(),
        account=account(),
        positions={},
        positions_reconciled=True,
        latest_tick=tick(),
    )
    base.update(overrides)
    return RiskContext(**base)


class RiskTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = RiskEngine(RiskLimits())

    def assertRejectedBy(self, decision, check_name):
        self.assertFalse(decision.approved, decision.reasons)
        names = {c.name for c in decision.failed_checks}
        self.assertIn(check_name, names, decision.reasons)


class ApprovalTests(RiskTestCase):
    def test_baseline_entry_approved_with_reasons_for_every_check(self):
        d = self.engine.evaluate(entry_request(), ctx())
        self.assertTrue(d.approved, d.reasons)
        self.assertEqual(len(d.checks), len(ALL_CHECKS))
        self.assertTrue(all(c.message for c in d.checks))
        self.assertEqual(len(d.reasons), len(ALL_CHECKS))

    def test_rejection_lists_all_failures_not_just_first(self):
        d = self.engine.evaluate(entry_request(), ctx(kill_switch_engaged=True, positions_reconciled=False))
        names = {c.name for c in d.failed_checks}
        self.assertTrue({"kill_switch", "reconciliation"} <= names)

    def test_deterministic(self):
        c = ctx()
        self.assertEqual(self.engine.evaluate(entry_request(), c), self.engine.evaluate(entry_request(), c))

    def test_limit_entry_approved(self):
        d = self.engine.evaluate(entry_request(order_type=OrderType.LIMIT, limit="1001"), ctx())
        self.assertTrue(d.approved, d.reasons)


class StateGateTests(RiskTestCase):
    def test_kill_switch(self):
        self.assertRejectedBy(self.engine.evaluate(entry_request(), ctx(kill_switch_engaged=True)), "kill_switch")

    def test_unknown_account(self):
        d = self.engine.evaluate(entry_request(), ctx(account=None))
        self.assertRejectedBy(d, "account_state")
        for name in ("risk_per_trade", "daily_loss", "capital"):
            self.assertIn(name, {c.name for c in d.failed_checks})

    def test_stale_account(self):
        stale = account(at=NOW - timedelta(minutes=5))
        self.assertRejectedBy(self.engine.evaluate(entry_request(), ctx(account=stale)), "account_state")

    def test_future_account_snapshot(self):
        future = account(at=NOW + timedelta(minutes=5))
        self.assertRejectedBy(self.engine.evaluate(entry_request(), ctx(account=future)), "account_state")

    def test_reconciliation_incomplete(self):
        self.assertRejectedBy(self.engine.evaluate(entry_request(), ctx(positions_reconciled=False)), "reconciliation")

    def test_unknown_orders_block_everything(self):
        self.assertRejectedBy(self.engine.evaluate(entry_request(), ctx(has_unknown_orders=True)), "ambiguous_orders")
        c = ctx(has_unknown_orders=True, positions={"NSE:RELIANCE": long_position()})
        self.assertRejectedBy(self.engine.evaluate(exit_request(), c), "ambiguous_orders")


class SessionTests(RiskTestCase):
    def test_before_open_and_after_cutoff(self):
        for t in (datetime(2026, 11, 18, 9, 0, tzinfo=IST), datetime(2026, 11, 18, 14, 50, tzinfo=IST)):
            c = ctx(now=t, account=account(at=t), latest_tick=tick(at=t))
            self.assertRejectedBy(self.engine.evaluate(entry_request(), c), "session")

    def test_exit_allowed_after_entry_cutoff(self):
        t = datetime(2026, 11, 18, 15, 0, tzinfo=IST)
        c = ctx(now=t, account=account(at=t), latest_tick=tick(at=t), positions={"NSE:RELIANCE": long_position()})
        d = self.engine.evaluate(exit_request(), c)
        self.assertTrue(d.approved, d.reasons)

    def test_holiday(self):
        from trading_bot.domain import TradingSession
        hol = TradingSession.nse_equity(NOW.date(), is_trading_day=False)
        self.assertRejectedBy(self.engine.evaluate(entry_request(), ctx(session=hol)), "session")

    def test_wrong_session_date(self):
        t = NOW + timedelta(days=1)
        c = ctx(now=t, account=account(at=t), latest_tick=tick(at=t))
        self.assertRejectedBy(self.engine.evaluate(entry_request(), c), "session")


class MarketDataTests(RiskTestCase):
    def test_stale_tick(self):
        self.assertRejectedBy(self.engine.evaluate(entry_request(), ctx(latest_tick=tick(age=timedelta(seconds=30)))), "market_data")

    def test_missing_tick(self):
        self.assertRejectedBy(self.engine.evaluate(entry_request(), ctx(latest_tick=None)), "market_data")

    def test_future_tick(self):
        self.assertRejectedBy(self.engine.evaluate(entry_request(), ctx(latest_tick=tick(age=timedelta(seconds=-10)))), "market_data")

    def test_tick_for_other_instrument(self):
        self.assertRejectedBy(self.engine.evaluate(entry_request(), ctx(latest_tick=tick(TCS))), "market_data")

    def test_stale_tick_blocks_exit_too(self):
        c = ctx(latest_tick=tick(age=timedelta(minutes=1)), positions={"NSE:RELIANCE": long_position()})
        self.assertRejectedBy(self.engine.evaluate(exit_request(), c), "market_data")

    def test_limit_far_from_market(self):
        d = self.engine.evaluate(entry_request(order_type=OrderType.LIMIT, limit="1100"), ctx())
        self.assertRejectedBy(d, "price_sanity")


class PolicyTests(RiskTestCase):
    def test_no_short_selling(self):
        d = self.engine.evaluate(entry_request(side=Side.SELL, stop="1010"), ctx())
        self.assertRejectedBy(d, "direction")

    def test_exit_without_position_would_short(self):
        self.assertRejectedBy(self.engine.evaluate(exit_request(), ctx()), "direction")

    def test_exit_exceeding_holding(self):
        c = ctx(positions={"NSE:RELIANCE": long_position(5)})
        self.assertRejectedBy(self.engine.evaluate(exit_request(quantity=10), c), "direction")

    def test_exit_must_be_sell(self):
        c = ctx(positions={"NSE:RELIANCE": long_position(10)})
        self.assertRejectedBy(self.engine.evaluate(exit_request(side=Side.BUY), c), "direction")

    def test_no_derivatives(self):
        req = entry_request(instrument=NIFTY_FUT, quantity=75)
        self.assertRejectedBy(self.engine.evaluate(req, ctx(latest_tick=tick(NIFTY_FUT))), "instrument")

    def test_intraday_only(self):
        self.assertRejectedBy(self.engine.evaluate(entry_request(product=ProductType.DELIVERY), ctx()), "product")

    def test_exchange_allow_list(self):
        from trading_bot.domain import Exchange, Instrument, Segment
        bse = Instrument("RELIANCE", Exchange.BSE, Segment.CASH_EQUITY)
        self.assertRejectedBy(self.engine.evaluate(entry_request(instrument=bse), ctx(latest_tick=tick(bse))), "instrument")


class SizingLimitTests(RiskTestCase):
    def test_risk_per_trade_exceeded(self):
        # 0.5% of 100000 = 500; (1005 - 950) * 10 = 550
        self.assertRejectedBy(self.engine.evaluate(entry_request(stop="950"), ctx()), "risk_per_trade")

    def test_risk_uses_lower_of_current_and_sod_equity(self):
        c = ctx(account=account(equity="50000"))
        # budget 250; (1005-990)*20 = 300
        self.assertRejectedBy(self.engine.evaluate(entry_request(quantity=20), c), "risk_per_trade")

    def test_capital_exceeded_no_leverage(self):
        c = ctx(account=account(cash="5000"))
        self.assertRejectedBy(self.engine.evaluate(entry_request(), c), "capital")

    def test_absolute_caps(self):
        eng = RiskEngine(RiskLimits(max_order_value=D("5000")))
        self.assertRejectedBy(eng.evaluate(entry_request(), ctx()), "capital")
        eng = RiskEngine(RiskLimits(max_order_quantity=5))
        self.assertRejectedBy(eng.evaluate(entry_request(), ctx()), "capital")

    def test_stop_must_be_below_estimated_entry(self):
        self.assertRejectedBy(self.engine.evaluate(entry_request(stop="1010"), ctx()), "stop_loss")


class DailyLossTests(RiskTestCase):
    def test_limit_reached_blocks_entries(self):
        c = ctx(realized_pnl_today=D("-1000"))
        self.assertRejectedBy(self.engine.evaluate(entry_request(), c), "daily_loss")

    def test_unrealized_counts(self):
        c = ctx(realized_pnl_today=D("-600"), unrealized_pnl=D("-400"))
        self.assertRejectedBy(self.engine.evaluate(entry_request(), c), "daily_loss")

    def test_trade_risk_would_breach_remaining_budget(self):
        # loss 900, trade risk 150 -> 1050 > 1000
        c = ctx(realized_pnl_today=D("-900"))
        self.assertRejectedBy(self.engine.evaluate(entry_request(), c), "daily_loss")

    def test_within_budget(self):
        c = ctx(realized_pnl_today=D("-800"))
        self.assertTrue(self.engine.evaluate(entry_request(), c).approved)

    def test_profit_does_not_trip(self):
        self.assertTrue(self.engine.evaluate(entry_request(), ctx(realized_pnl_today=D("5000"))).approved)

    def test_exit_still_allowed_after_daily_loss(self):
        c = ctx(realized_pnl_today=D("-5000"), positions={"NSE:RELIANCE": long_position()})
        d = self.engine.evaluate(exit_request(), c)
        self.assertTrue(d.approved, d.reasons)


class PositionAndTradeCountTests(RiskTestCase):
    def test_max_open_positions(self):
        c = ctx(positions={"NSE:TCS": long_position(instrument=TCS)})
        self.assertRejectedBy(self.engine.evaluate(entry_request(), c), "open_positions")

    def test_pending_order_counts_as_exposure(self):
        c = ctx(active_order_instruments=frozenset({"NSE:TCS"}))
        self.assertRejectedBy(self.engine.evaluate(entry_request(), c), "open_positions")

    def test_no_pyramiding(self):
        eng = RiskEngine(RiskLimits(max_open_positions=5))
        c = ctx(positions={"NSE:RELIANCE": long_position()})
        self.assertRejectedBy(eng.evaluate(entry_request(), c), "open_positions")

    def test_flat_positions_not_counted(self):
        from trading_bot.domain import Position
        c = ctx(positions={"NSE:TCS": Position(TCS, 0, D("0"))})
        self.assertTrue(self.engine.evaluate(entry_request(), c).approved)

    def test_max_trades_per_day(self):
        self.assertTrue(self.engine.evaluate(entry_request(), ctx(entries_today=2)).approved)
        self.assertRejectedBy(self.engine.evaluate(entry_request(), ctx(entries_today=3)), "trades_per_day")


class DuplicateTests(RiskTestCase):
    def test_reused_request_id(self):
        c = ctx(seen_request_ids=frozenset({"REQ-1"}))
        self.assertRejectedBy(self.engine.evaluate(entry_request("REQ-1"), c), "duplicate_order")

    def test_active_order_same_instrument(self):
        c = ctx(active_order_instruments=frozenset({"NSE:RELIANCE"}), positions={"NSE:RELIANCE": long_position()})
        self.assertRejectedBy(self.engine.evaluate(exit_request(), c), "duplicate_order")


class CrashingCheckTests(RiskTestCase):
    def test_exception_in_check_rejects(self):
        import trading_bot.risk.engine as eng_mod

        def boom(_e):
            raise RuntimeError("bug")

        original = eng_mod.ALL_CHECKS
        eng_mod.ALL_CHECKS = original + (boom,)
        try:
            d = self.engine.evaluate(entry_request(), ctx())
        finally:
            eng_mod.ALL_CHECKS = original
        self.assertFalse(d.approved)
        self.assertIn("boom", {c.name for c in d.failed_checks})


class LimitsConfigTests(unittest.TestCase):
    def test_defaults(self):
        l = RiskLimits()
        self.assertEqual((l.max_risk_per_trade_pct, l.max_daily_loss_pct, l.max_open_positions, l.max_trades_per_day),
                         (D("0.005"), D("0.01"), 1, 3))

    def test_configurable(self):
        l = RiskLimits(max_risk_per_trade_pct=D("0.0025"), max_trades_per_day=1)
        self.assertEqual(l.max_trades_per_day, 1)

    def test_invalid_values(self):
        for kw in (dict(max_risk_per_trade_pct=D("0")), dict(max_daily_loss_pct=D("1.5")), dict(max_open_positions=0),
                   dict(max_trades_per_day=True), dict(max_tick_age=timedelta(0)), dict(max_risk_per_trade_pct=0.005)):
            with self.assertRaises(ConfigurationError, msg=kw):
                RiskLimits(**kw)

    def test_unsafe_capabilities_refused(self):
        for kw in ("allow_leverage", "allow_derivatives", "allow_overnight"):
            with self.assertRaises(ConfigurationError, msg=kw):
                RiskLimits(**{kw: True})
        self.assertTrue(RiskLimits(allow_short_selling=True).allow_short_selling)
        with self.assertRaises(ConfigurationError):
            RiskLimits(allow_short_selling="yes")
        with self.assertRaises(ConfigurationError):
            RiskLimits(intraday_only=False)

    def test_limits_immutable(self):
        l = RiskLimits()
        with self.assertRaises(Exception):
            l.max_trades_per_day = 10  # type: ignore[misc]
        self.assertEqual(replace(l, max_trades_per_day=2).max_trades_per_day, 2)


class SizingTests(unittest.TestCase):
    def test_size_by_risk(self):
        # budget 500, per-share 10 -> 50; cash allows 100
        self.assertEqual(size_long_entry(entry_price=D("1000"), stop_loss_price=D("990"), equity=D("100000"),
                                         max_risk_pct=D("0.005"), available_cash=D("100000")), 50)

    def test_size_by_cash(self):
        self.assertEqual(size_long_entry(entry_price=D("1000"), stop_loss_price=D("990"), equity=D("100000"),
                                         max_risk_pct=D("0.005"), available_cash=D("20500")), 20)

    def test_lot_rounding_and_zero(self):
        self.assertEqual(size_long_entry(entry_price=D("1000"), stop_loss_price=D("990"), equity=D("100000"),
                                         max_risk_pct=D("0.005"), available_cash=D("100000"), lot_size=15), 45)
        self.assertEqual(size_long_entry(entry_price=D("1000"), stop_loss_price=D("990"), equity=D("100000"),
                                         max_risk_pct=D("0.005"), available_cash=D("500")), 0)


if __name__ == "__main__":
    unittest.main()
