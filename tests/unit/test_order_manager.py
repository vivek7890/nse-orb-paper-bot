import unittest
from datetime import timedelta

from trading_bot.domain import (
    DomainValidationError,
    DuplicateOrderError,
    ManualClock,
    OrderStatus,
    ReconciliationRequiredError,
    RiskApprovalRequiredError,
    RiskCheckResult,
    RiskDecision,
)
from trading_bot.orders import OrderManager, ReconciliationResolution

from .helpers import NOW, SESSION_DATE, entry_request, fill


def approved(request_id="REQ-1"):
    return RiskDecision(request_id, True, (RiskCheckResult("all", True, "ok"),), NOW)


def rejected(request_id="REQ-1"):
    return RiskDecision(request_id, False, (RiskCheckResult("all", False, "no"),), NOW)


class OrderManagerTests(unittest.TestCase):
    def setUp(self):
        self.clock = ManualClock(NOW)
        self.om = OrderManager(self.clock)

    def test_requires_approved_matching_decision(self):
        with self.assertRaises(RiskApprovalRequiredError):
            self.om.create_order(entry_request(), rejected())
        with self.assertRaises(RiskApprovalRequiredError):
            self.om.create_order(entry_request("REQ-1"), approved("REQ-2"))
        with self.assertRaises(RiskApprovalRequiredError):
            self.om.create_order(entry_request(), None)  # type: ignore[arg-type]

    def test_request_id_single_use_forever(self):
        o = self.om.create_order(entry_request(), approved())
        self.om.mark_submitted(o.order_id)
        self.om.record_rejected(o.order_id, "RMS")
        with self.assertRaises(DuplicateOrderError):
            self.om.create_order(entry_request(), approved())

    def test_internal_and_broker_ids(self):
        o = self.om.create_order(entry_request(), approved())
        self.assertTrue(o.order_id.startswith("ORD-"))
        self.om.mark_submitted(o.order_id)
        self.om.record_acknowledged(o.order_id, "B123")
        self.assertIs(self.om.get_by_broker_id("B123"), o)
        self.assertNotEqual(o.order_id, o.broker_order_id)

    def test_broker_id_cannot_bind_two_orders(self):
        a = self.om.create_order(entry_request("R-A"), approved("R-A"))
        b = self.om.create_order(entry_request("R-B"), approved("R-B"))
        for o in (a, b):
            self.om.mark_submitted(o.order_id)
        self.om.record_acknowledged(a.order_id, "B1")
        with self.assertRaises(DomainValidationError):
            self.om.record_acknowledged(b.order_id, "B1")

    def test_ambiguous_blocks_and_has_no_retry_path(self):
        o = self.om.create_order(entry_request(), approved())
        self.om.mark_submitted(o.order_id)
        self.om.record_ambiguous(o.order_id, "timeout")
        self.assertTrue(self.om.has_unresolved_ambiguity())
        self.assertEqual(self.om.unknown_orders(), (o,))
        self.assertFalse(hasattr(self.om, "retry"))
        self.assertFalse(hasattr(self.om, "resubmit"))
        with self.assertRaises(ReconciliationRequiredError):
            self.om.record_acknowledged(o.order_id, "B1")
        with self.assertRaises(ReconciliationRequiredError):
            self.om.record_fill(fill(o.order_id, "F1", 10))
        with self.assertRaises(DuplicateOrderError):
            self.om.create_order(entry_request(), approved())

    def test_resolve_unknown_requires_evidence(self):
        with self.assertRaises(DomainValidationError):
            ReconciliationResolution(OrderStatus.FILLED, "  ", NOW)
        with self.assertRaises(DomainValidationError):
            ReconciliationResolution(OrderStatus.UNKNOWN, "x", NOW)

    def test_resolve_unknown_to_filled(self):
        o = self.om.create_order(entry_request(), approved())
        self.om.mark_submitted(o.order_id)
        self.om.record_ambiguous(o.order_id, "timeout")
        res = ReconciliationResolution(
            OrderStatus.FILLED, "order book shows complete", NOW + timedelta(seconds=10),
            broker_order_id="B9", fills=(fill(o.order_id, "F1", 6), fill(o.order_id, "F2", 4)),
        )
        self.om.resolve_unknown(o.order_id, res)
        self.assertIs(o.status, OrderStatus.FILLED)
        self.assertEqual(o.broker_order_id, "B9")
        self.assertFalse(self.om.has_unresolved_ambiguity())

    def test_resolve_unknown_to_partial_then_cancelled(self):
        o = self.om.create_order(entry_request(), approved())
        self.om.mark_submitted(o.order_id)
        self.om.record_ambiguous(o.order_id, "timeout")
        res = ReconciliationResolution(OrderStatus.CANCELLED, "book: 3 filled then cancelled", NOW, "B9", (fill(o.order_id, "F1", 3),))
        self.om.resolve_unknown(o.order_id, res)
        self.assertIs(o.status, OrderStatus.CANCELLED)
        self.assertEqual(o.filled_quantity, 3)

    def test_resolve_unknown_to_not_placed(self):
        o = self.om.create_order(entry_request(), approved())
        self.om.mark_submitted(o.order_id)
        self.om.record_ambiguous(o.order_id, "timeout")
        self.om.resolve_unknown(o.order_id, ReconciliationResolution(OrderStatus.REJECTED, "absent from order book after grace period", NOW))
        self.assertIs(o.status, OrderStatus.REJECTED)

    def test_resolve_only_unknown_orders(self):
        o = self.om.create_order(entry_request(), approved())
        with self.assertRaises(ReconciliationRequiredError):
            self.om.resolve_unknown(o.order_id, ReconciliationResolution(OrderStatus.REJECTED, "x", NOW))

    def test_entries_counted_when_submitted(self):
        for i in range(3):
            o = self.om.create_order(entry_request(f"R{i}"), approved(f"R{i}"))
            if i < 2:
                self.om.mark_submitted(o.order_id)
        self.assertEqual(self.om.entries_submitted_on(SESSION_DATE), 2)

    def test_active_order_views(self):
        o = self.om.create_order(entry_request(), approved())
        self.assertEqual(self.om.active_order_instruments(), {"NSE:RELIANCE"})
        self.om.mark_submitted(o.order_id)
        self.om.record_acknowledged(o.order_id, "B1")
        self.om.record_fill(fill(o.order_id, "F1", 10, broker_id="B1"))
        self.assertEqual(self.om.active_orders(), ())


if __name__ == "__main__":
    unittest.main()
