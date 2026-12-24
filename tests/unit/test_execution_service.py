import unittest
from datetime import timedelta
from decimal import Decimal as D

from trading_bot.brokers import BrokerEnvironment
from trading_bot.config import AppSettings
from trading_bot.domain import (
    DomainValidationError,
    LiveTradingDisabledError,
    ManualClock,
    OrderStatus,
    Position,
    Side,
    SignalIntent,
    TradingSignal,
)
from trading_bot.execution import ExecutionService, InMemoryKillSwitch, OutcomeStatus
from trading_bot.orders import OrderManager, ReconciliationResolution
from trading_bot.positions import PositionTracker
from trading_bot.risk import RiskEngine, RiskLimits
from trading_bot.strategies import Strategy

from .helpers import NOW, RELIANCE, TCS, FakeExecutor, account, fill, session, tick


class ScriptedStrategy(Strategy):
    """Emits pre-programmed signals; records the contexts it saw."""

    def __init__(self, script=None, raise_exc=None):
        super().__init__("scripted")
        self.script = list(script or [])
        self.raise_exc = raise_exc
        self.contexts = []
        self.n = 0

    def on_tick(self, ctx):
        self.contexts.append(ctx)
        if self.raise_exc:
            raise self.raise_exc
        if not self.script:
            return ()
        return self.script.pop(0)


def signal(sid="S1", intent=SignalIntent.ENTRY, side=Side.BUY, stop="990", ref="1000", instrument=RELIANCE, strategy_id="scripted"):
    return TradingSignal(sid, strategy_id, instrument, side, intent, NOW, D(ref), D(stop) if stop else None)


class Harness:
    def __init__(self, script=None, behaviour="accept", strategy=None, reconciled=True):
        self.clock = ManualClock(NOW)
        self.executor = FakeExecutor(behaviour)
        self.om = OrderManager(self.clock)
        self.pt = PositionTracker()
        if reconciled:
            self.pt.reconcile([], NOW)
        self.kill = InMemoryKillSwitch()
        self.strategy = strategy or ScriptedStrategy(script)
        self.svc = ExecutionService(
            settings=AppSettings(), session=session(), instrument=RELIANCE, strategy=self.strategy,
            risk_engine=RiskEngine(RiskLimits()), order_manager=self.om, position_tracker=self.pt,
            executor=self.executor, kill_switch=self.kill, clock=self.clock,
        )
        self.svc.update_account(account())


class PipelineTests(unittest.TestCase):
    def test_signal_flows_through_risk_to_executor(self):
        h = Harness([[signal()]])
        [out] = h.svc.on_tick(tick())
        self.assertIs(out.status, OutcomeStatus.ACCEPTED, out.message)
        self.assertTrue(out.decision.approved)
        self.assertEqual(len(h.executor.submissions), 1)
        order_id, req = h.executor.submissions[0]
        order = h.om.get(order_id)
        self.assertIs(order.status, OrderStatus.ACKNOWLEDGED)
        self.assertEqual(order.broker_order_id, "B0001")
        # sized by risk: budget 500 / (1005 - 990) = 33
        self.assertEqual(req.quantity, 33)

    def test_risk_rejection_never_reaches_executor(self):
        h = Harness([[signal()]], reconciled=False)
        [out] = h.svc.on_tick(tick())
        self.assertIs(out.status, OutcomeStatus.RISK_REJECTED)
        self.assertIn("reconciliation", out.message)
        self.assertEqual(h.executor.submissions, [])
        self.assertEqual(h.om.all_orders(), ())

    def test_unknown_account_rejected(self):
        h = Harness([[signal()]])
        h.svc.update_account(None)
        [out] = h.svc.on_tick(tick())
        self.assertIs(out.status, OutcomeStatus.RISK_REJECTED)
        self.assertIn("account_state", out.message)
        self.assertEqual(h.executor.submissions, [])

    def test_stale_tick_rejected(self):
        h = Harness([[signal()]])
        [out] = h.svc.on_tick(tick(age=timedelta(seconds=30)))
        self.assertIs(out.status, OutcomeStatus.RISK_REJECTED)
        self.assertIn("market_data", out.message)

    def test_kill_switch_blocks(self):
        h = Harness([[signal()]])
        h.svc.engage_kill_switch("manual test")
        [out] = h.svc.on_tick(tick())
        self.assertIs(out.status, OutcomeStatus.RISK_REJECTED)
        self.assertIn("kill_switch", out.message)
        self.assertEqual(h.executor.submissions, [])

    def test_kill_switch_latches_until_attributed_reset(self):
        k = InMemoryKillSwitch()
        k.engage("a", NOW)
        k.engage("b", NOW)
        self.assertEqual(k.reason, "a")
        with self.assertRaises(ValueError):
            k.reset("", "x", NOW)
        k.reset("owner", "reviewed", NOW)
        self.assertFalse(k.is_engaged())

    def test_duplicate_signal_rejected(self):
        h = Harness([[signal("S1")], [signal("S1")]])
        h.svc.on_tick(tick())
        h.clock.advance(timedelta(seconds=1))
        [out] = h.svc.on_tick(tick(at=h.clock.now()))
        self.assertIs(out.status, OutcomeStatus.RISK_REJECTED)
        self.assertIn("duplicate_order", out.message)
        self.assertEqual(len(h.executor.submissions), 1)

    def test_broker_rejection(self):
        h = Harness([[signal()]], behaviour="reject")
        [out] = h.svc.on_tick(tick())
        self.assertIs(out.status, OutcomeStatus.BROKER_REJECTED)
        self.assertIs(h.om.get(out.order_id).status, OrderStatus.REJECTED)


class AmbiguityTests(unittest.TestCase):
    def check_ambiguous(self, behaviour):
        h = Harness([[signal("S1")], [signal("S2")]], behaviour=behaviour)
        [out] = h.svc.on_tick(tick())
        self.assertIs(out.status, OutcomeStatus.AMBIGUOUS, out.message)
        self.assertIs(h.om.get(out.order_id).status, OrderStatus.UNKNOWN)
        self.assertFalse(h.pt.is_reconciled)
        self.assertEqual(len(h.executor.submissions), 1, "must not retry")
        # a later, different signal is blocked until reconciliation
        h.clock.advance(timedelta(seconds=1))
        [out2] = h.svc.on_tick(tick(at=h.clock.now()))
        self.assertIs(out2.status, OutcomeStatus.RISK_REJECTED)
        self.assertIn("ambiguous_orders", out2.message)
        self.assertEqual(len(h.executor.submissions), 1)
        return h, out

    def test_timeout_exception(self):
        self.check_ambiguous("raise")

    def test_ambiguous_response(self):
        self.check_ambiguous("ambiguous")

    def test_malformed_response(self):
        self.check_ambiguous("garbage")

    def test_reconciliation_restores_trading(self):
        h, out = self.check_ambiguous("raise")
        oid = out.order_id
        qty = h.om.get(oid).quantity
        h.svc.resolve_unknown(oid, ReconciliationResolution(
            OrderStatus.FILLED, "broker order book: complete", h.clock.now(), "B77",
            (fill(oid, "F1", qty, "1001"),)))
        self.assertIs(h.om.get(oid).status, OrderStatus.FILLED)
        self.assertEqual(h.pt.position(RELIANCE).quantity, qty)
        h.pt.reconcile([Position(RELIANCE, qty, D("1001"))], h.clock.now())
        self.assertTrue(h.pt.is_reconciled)

    def test_fill_on_unknown_rejected_outside_reconciliation(self):
        from trading_bot.domain import ReconciliationRequiredError
        h, out = self.check_ambiguous("raise")
        with self.assertRaises(ReconciliationRequiredError):
            h.svc.on_fill(fill(out.order_id, "F1", 1))
        self.assertTrue(h.pt.position(RELIANCE).is_flat)


class FillAndLimitTests(unittest.TestCase):
    def test_fills_update_positions_and_exit_flow(self):
        h = Harness([[signal("S1")], [signal("S2", SignalIntent.EXIT, Side.SELL, stop=None)]])
        [out] = h.svc.on_tick(tick())
        order = h.om.get(out.order_id)
        h.svc.on_fill(fill(order.order_id, "F1", 10, "1000", broker_id="B0001"))
        self.assertIs(order.status, OrderStatus.PARTIALLY_FILLED)
        h.svc.on_fill(fill(order.order_id, "F2", order.quantity - 10, "1000", broker_id="B0001"))
        self.assertIs(order.status, OrderStatus.FILLED)
        self.assertEqual(h.pt.position(RELIANCE).quantity, order.quantity)

        h.pt.reconcile([Position(RELIANCE, order.quantity, D("1000"))], NOW)
        h.clock.advance(timedelta(seconds=1))
        [ex] = h.svc.on_tick(tick(at=h.clock.now(), price="1010"))
        self.assertIs(ex.status, OutcomeStatus.ACCEPTED, ex.message)
        self.assertEqual(ex.request.quantity, order.quantity)
        self.assertEqual(ex.request.side, Side.SELL)

    def test_max_trades_per_day_enforced_by_pipeline(self):
        script = [[signal(f"S{i}")] for i in range(4)]
        h = Harness(script, behaviour="reject")  # rejected orders still count as attempts
        results = []
        for i in range(4):
            h.clock.set(NOW + timedelta(seconds=i))
            results.extend(h.svc.on_tick(tick(at=h.clock.now())))
        self.assertEqual([r.status for r in results[:3]], [OutcomeStatus.BROKER_REJECTED] * 3)
        self.assertIs(results[3].status, OutcomeStatus.RISK_REJECTED)
        self.assertIn("trades_per_day", results[3].message)

    def test_daily_loss_blocks_new_entries(self):
        h = Harness([[signal("S9")]])
        # realise a 1200 loss on TCS outside the pipeline
        h.pt.apply_fill(TCS, Side.BUY, fill("X", "FX1", 100, "100"), "manual")
        h.pt.apply_fill(TCS, Side.SELL, fill("X2", "FX2", 100, "88"), "manual")
        h.pt.reconcile([], NOW)
        [out] = h.svc.on_tick(tick())
        self.assertIs(out.status, OutcomeStatus.RISK_REJECTED)
        self.assertIn("daily_loss", out.message)


class StrategyFailureTests(unittest.TestCase):
    def test_strategy_exception_contained(self):
        h = Harness(strategy=ScriptedStrategy(raise_exc=RuntimeError("bug")))
        [out] = h.svc.on_tick(tick())
        self.assertIs(out.status, OutcomeStatus.STRATEGY_ERROR)
        self.assertEqual(h.executor.submissions, [])

    def test_non_signal_output_rejected(self):
        h = Harness([["BUY RELIANCE 1000"]])
        [out] = h.svc.on_tick(tick())
        self.assertIs(out.status, OutcomeStatus.STRATEGY_ERROR)
        self.assertEqual(h.executor.submissions, [])

    def test_signal_for_other_strategy_or_instrument_rejected(self):
        h = Harness([[signal(strategy_id="impostor"), signal("S2", instrument=TCS)]])
        outs = h.svc.on_tick(tick())
        self.assertEqual([o.status for o in outs], [OutcomeStatus.STRATEGY_ERROR] * 2)
        self.assertEqual(h.executor.submissions, [])


class LiveGuardTests(unittest.TestCase):
    def test_live_executor_refused(self):
        clock = ManualClock(NOW)
        with self.assertRaises(LiveTradingDisabledError):
            ExecutionService(
                settings=AppSettings(), session=session(), instrument=RELIANCE, strategy=ScriptedStrategy(),
                risk_engine=RiskEngine(RiskLimits()), order_manager=OrderManager(clock), position_tracker=PositionTracker(),
                executor=FakeExecutor(environment=BrokerEnvironment.LIVE), kill_switch=InMemoryKillSwitch(), clock=clock,
            )

    def test_executor_not_exposed(self):
        h = Harness()
        public = [n for n in dir(h.svc) if not n.startswith("_")]
        for name in public:
            self.assertNotIsInstance(getattr(h.svc, name), FakeExecutor, name)
        self.assertFalse(any("executor" in n.lower() for n in public))


if __name__ == "__main__":
    unittest.main()
