import unittest
from datetime import timedelta
from decimal import Decimal as D

from trading_bot.domain import Position, Side
from trading_bot.market_data import DataQualityPolicy, LatestTickCache, assess_tick
from trading_bot.positions import PositionTracker, ReconciliationStatus

from .helpers import NOW, RELIANCE, TCS, fill, tick


class PositionTrackerTests(unittest.TestCase):
    def setUp(self):
        self.pt = PositionTracker()

    def test_starts_unreconciled(self):
        self.assertIs(self.pt.reconciliation_status, ReconciliationStatus.UNRECONCILED)
        self.assertFalse(self.pt.is_reconciled)

    def test_long_round_trip_and_trade_record(self):
        self.pt.apply_fill(RELIANCE, Side.BUY, fill("O1", "F1", 6, "100"), "s")
        self.pt.apply_fill(RELIANCE, Side.BUY, fill("O1", "F2", 4, "105"), "s")
        p = self.pt.position(RELIANCE)
        self.assertEqual((p.quantity, p.average_price), (10, D("102")))
        self.assertIsNone(self.pt.apply_fill(RELIANCE, Side.SELL, fill("O2", "F3", 5, "110"), "s"))
        rec = self.pt.apply_fill(RELIANCE, Side.SELL, fill("O2", "F4", 5, "100"), "s")
        self.assertIsNotNone(rec)
        self.assertEqual(rec.quantity, 10)
        self.assertEqual(rec.entry_price, D("102"))
        self.assertEqual(rec.exit_price, D("105"))
        self.assertEqual(rec.gross_pnl, D("30"))  # 5*8 + 5*(-2)
        self.assertEqual(self.pt.realized_pnl(), D("30"))
        self.assertTrue(self.pt.position(RELIANCE).is_flat)

    def test_charges_reduce_realized(self):
        from trading_bot.domain import OrderFill
        self.pt.apply_fill(RELIANCE, Side.BUY, OrderFill("F1", "O1", 1, D("100"), NOW, charges=D("2")), "s")
        self.pt.apply_fill(RELIANCE, Side.SELL, OrderFill("F2", "O2", 1, D("101"), NOW, charges=D("2")), "s")
        self.assertEqual(self.pt.realized_pnl(), D("-3"))
        self.assertEqual(self.pt.trades()[0].net_pnl, D("-3"))

    def test_duplicate_fill_ignored(self):
        f = fill("O1", "F1", 5)
        self.pt.apply_fill(RELIANCE, Side.BUY, f, "s")
        self.pt.apply_fill(RELIANCE, Side.BUY, f, "s")
        self.assertEqual(self.pt.position(RELIANCE).quantity, 5)

    def test_unrealized_and_missing_mark(self):
        self.pt.apply_fill(RELIANCE, Side.BUY, fill("O1", "F1", 10, "100"), "s")
        self.assertEqual(self.pt.unrealized_pnl({"NSE:RELIANCE": D("95")}), D("-50"))
        with self.assertRaises(KeyError):
            self.pt.unrealized_pnl({})

    def test_reconcile_match_and_mismatch(self):
        self.pt.apply_fill(RELIANCE, Side.BUY, fill("O1", "F1", 10, "100"), "s")
        r = self.pt.reconcile([Position(RELIANCE, 10, D("100.1"))], NOW)
        self.assertIs(r.status, ReconciliationStatus.RECONCILED)
        r = self.pt.reconcile([Position(RELIANCE, 5, D("100"))], NOW)
        self.assertIs(r.status, ReconciliationStatus.MISMATCH)
        self.assertFalse(self.pt.is_reconciled)
        r = self.pt.reconcile([Position(RELIANCE, 10, D("100")), Position(TCS, 1, D("1"))], NOW)
        self.assertIs(r.status, ReconciliationStatus.MISMATCH)  # unexpected broker position

    def test_reconcile_duplicate_broker_rows(self):
        r = self.pt.reconcile([Position(RELIANCE, 0, D("0")), Position(RELIANCE, 0, D("0"))], NOW)
        self.assertIs(r.status, ReconciliationStatus.MISMATCH)

    def test_mark_unreconciled(self):
        self.pt.reconcile([], NOW)
        self.assertTrue(self.pt.is_reconciled)
        self.pt.mark_unreconciled("ambiguous order")
        self.assertFalse(self.pt.is_reconciled)


class MarketDataQualityTests(unittest.TestCase):
    policy = DataQualityPolicy(timedelta(seconds=5), timedelta(seconds=2))

    def test_fresh(self):
        self.assertEqual(assess_tick(tick(), RELIANCE, NOW, self.policy), [])

    def test_problems(self):
        self.assertTrue(assess_tick(None, RELIANCE, NOW, self.policy))
        self.assertTrue(assess_tick(tick(age=timedelta(seconds=6)), RELIANCE, NOW, self.policy))
        self.assertTrue(assess_tick(tick(age=timedelta(seconds=-3)), RELIANCE, NOW, self.policy))
        self.assertTrue(assess_tick(tick(TCS), RELIANCE, NOW, self.policy))

    def test_cache_rejects_out_of_order(self):
        c = LatestTickCache()
        self.assertTrue(c.update(tick(age=timedelta(seconds=1))))
        self.assertFalse(c.update(tick(age=timedelta(seconds=3))))
        self.assertEqual(c.get(RELIANCE).exchange_timestamp, NOW - timedelta(seconds=1))
        self.assertIsNone(c.get(TCS))


if __name__ == "__main__":
    unittest.main()
