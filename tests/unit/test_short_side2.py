"""Short side: risk-engine rules and a full short cycle through ExecutionService (fake executor)."""

import unittest
from decimal import Decimal as D

from trading_bot.config import AppSettings
from trading_bot.domain import ManualClock, Position, Side, SignalIntent, TradingSignal
from trading_bot.execution import ExecutionService, InMemoryKillSwitch
from trading_bot.orders import OrderManager
from trading_bot.positions import PositionTracker
from trading_bot.risk import RiskEngine, RiskLimits
from trading_bot.risk.sizing import size_short_entry

from .helpers import NOW, RELIANCE, FakeExecutor, account, entry_request, exit_request, fill, long_position, session, tick
from .test_execution_service import ScriptedStrategy
from .test_risk_engine import ctx

SHORT = dict(side=Side.SELL, quantity=10, stop="1010")


def short_pos(qty=10):
    return {RELIANCE.instrument_id: Position(RELIANCE, -qty, D("1000"))}


class ShortRiskTests(unittest.TestCase):
    def setUp(self):
        self.off = RiskEngine(RiskLimits())
        self.on = RiskEngine(RiskLimits(allow_short_selling=True))

    @staticmethod
    def failed(d):
        return {c.name for c in d.failed_checks}

    def test_short_entry_rejected_when_flag_off(self):
        d = self.off.evaluate(entry_request(**SHORT), ctx())
        self.assertFalse(d.approved)
        self.assertIn("direction", self.failed(d))

    def test_short_entry_approved_when_flag_on(self):
        d = self.on.evaluate(entry_request(**SHORT), ctx())
        self.assertTrue(d.approved, d.reasons)
        self.assertIn("above", {c.name: c.message for c in d.checks}["stop_loss"])

    def test_short_stop_below_entry_rejected(self):
        d = self.on.evaluate(entry_request(side=Side.SELL, quantity=10, stop="990"), ctx())
        self.assertIn("stop_loss", self.failed(d))

    def test_short_oversized_risk_rejected(self):
        d = self.on.evaluate(entry_request(side=Side.SELL, quantity=1000, stop="1010"), ctx())
        self.assertIn("risk_per_trade", self.failed(d))

    def test_cover_allowed_against_a_short(self):
        d = self.off.evaluate(exit_request(side=Side.BUY, quantity=10), ctx(positions=short_pos()))
        self.assertTrue(d.approved, d.reasons)

    def test_wrong_way_exits_rejected(self):
        for req, pos in (
            (exit_request(side=Side.SELL, quantity=10), short_pos()),      # selling more of a short
            (exit_request(side=Side.BUY, quantity=15), short_pos()),       # cover larger than the short
            (exit_request(side=Side.BUY, quantity=10), {}),                # cover with nothing held
        ):
            d = self.on.evaluate(req, ctx(positions=pos))
            self.assertIn("direction", self.failed(d))

    def test_long_exit_unchanged(self):
        pos = {RELIANCE.instrument_id: long_position(10)}
        d = self.off.evaluate(exit_request(side=Side.SELL, quantity=10), ctx(positions=pos))
        self.assertTrue(d.approved, d.reasons)


class ShortCycleTests(unittest.TestCase):
    def build(self, allow):
        self.limits = RiskLimits(allow_short_selling=allow)
        self.clock = ManualClock(NOW)
        self.executor = FakeExecutor("accept")
        self.pt = PositionTracker()
        self.pt.reconcile([], NOW)
        sig = TradingSignal("S1", "scripted", RELIANCE, Side.SELL, SignalIntent.ENTRY, NOW, D("1000"), D("1010"))
        self.svc = ExecutionService(
            settings=AppSettings(), session=session(), instrument=RELIANCE, strategy=ScriptedStrategy([[sig]]),
            risk_engine=RiskEngine(self.limits), order_manager=OrderManager(self.clock), position_tracker=self.pt,
            executor=self.executor, kill_switch=InMemoryKillSwitch(), clock=self.clock,
        )
        self.svc.update_account(account())

    def test_flag_off_sends_no_order(self):
        self.build(False)
        self.svc.on_tick(tick())
        self.assertEqual(self.executor.submissions, [])

    def test_full_short_cycle(self):
        self.build(True)
        self.svc.on_tick(tick())
        self.assertEqual(len(self.executor.submissions), 1)
        order_id, req = self.executor.submissions[0]
        self.assertIs(req.side, Side.SELL)
        expected = size_short_entry(
            entry_price=D("1000") * (1 - self.limits.market_order_price_buffer_pct),
            stop_loss_price=D("1010"), equity=D("100000"),
            max_risk_pct=self.limits.max_risk_per_trade_pct, available_cash=D("100000"), lot_size=1)
        self.assertGreater(expected, 0)
        self.assertEqual(req.quantity, expected)
        self.assertEqual(req.stop_loss_price, D("1010"))

        self.svc.on_fill(fill(order_id, "F1", req.quantity, "1000"))
        self.assertEqual(self.pt.position(RELIANCE).quantity, -req.quantity)

        self.svc.square_off("test")          # the 15:15 cover
        self.assertEqual(len(self.executor.submissions), 2)
        cover_id, cover = self.executor.submissions[1]
        self.assertIs(cover.side, Side.BUY)
        self.assertEqual(cover.quantity, req.quantity)

        self.svc.on_fill(fill(cover_id, "F2", req.quantity, "990"))
        self.assertEqual(self.pt.position(RELIANCE).quantity, 0)
        [trade] = self.pt.trades()
        self.assertIs(trade.direction, Side.SELL)
        self.assertEqual(trade.gross_pnl, D(10) * req.quantity)   # sold 1000, covered 990: profit


if __name__ == "__main__":
    unittest.main()
