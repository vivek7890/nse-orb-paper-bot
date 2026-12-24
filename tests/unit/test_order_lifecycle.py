import unittest
from datetime import timedelta

from trading_bot.domain import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATUSES,
    DomainValidationError,
    InvalidOrderTransitionError,
    Order,
    OrderStatus,
    ReconciliationRequiredError,
)

from .helpers import NOW, entry_request, fill

S = OrderStatus

EXPECTED = {
    S.CREATED: {S.SUBMITTED, S.CANCELLED},
    S.SUBMITTED: {S.ACKNOWLEDGED, S.REJECTED, S.PARTIALLY_FILLED, S.FILLED, S.UNKNOWN},
    S.ACKNOWLEDGED: {S.PARTIALLY_FILLED, S.FILLED, S.CANCEL_PENDING, S.CANCELLED, S.REJECTED, S.EXPIRED, S.UNKNOWN},
    S.PARTIALLY_FILLED: {S.FILLED, S.CANCEL_PENDING, S.CANCELLED, S.EXPIRED, S.UNKNOWN},
    S.CANCEL_PENDING: {S.CANCELLED, S.FILLED, S.PARTIALLY_FILLED, S.ACKNOWLEDGED, S.EXPIRED, S.UNKNOWN},
    S.UNKNOWN: {S.ACKNOWLEDGED, S.PARTIALLY_FILLED, S.FILLED, S.REJECTED, S.CANCELLED, S.EXPIRED, S.CANCEL_PENDING},
    S.FILLED: set(),
    S.REJECTED: set(),
    S.CANCELLED: set(),
    S.EXPIRED: set(),
}


def new_order(qty=10):
    return Order("ORD-1", entry_request(quantity=qty), NOW)


def drive(order, *path):
    for st in path:
        order.transition_to(st, at=NOW, reason="test")


class TransitionTableTests(unittest.TestCase):
    def test_table_matches_specification(self):
        self.assertEqual(set(ALLOWED_TRANSITIONS), set(OrderStatus))
        for st, targets in EXPECTED.items():
            self.assertEqual(set(ALLOWED_TRANSITIONS[st]), targets, st)

    def test_terminal_states_have_no_exits(self):
        self.assertEqual(TERMINAL_STATUSES, {S.FILLED, S.REJECTED, S.CANCELLED, S.EXPIRED})
        for st in TERMINAL_STATUSES:
            self.assertFalse(ALLOWED_TRANSITIONS[st])

    def test_table_is_immutable(self):
        with self.assertRaises(TypeError):
            ALLOWED_TRANSITIONS[S.FILLED] = frozenset({S.CREATED})  # type: ignore[index]

    def test_every_forbidden_transition_raises(self):
        """Exhaustive: from every reachable state, every non-listed target is rejected."""
        reach = {
            S.CREATED: (),
            S.SUBMITTED: (S.SUBMITTED,),
            S.ACKNOWLEDGED: (S.SUBMITTED, S.ACKNOWLEDGED),
            S.CANCEL_PENDING: (S.SUBMITTED, S.ACKNOWLEDGED, S.CANCEL_PENDING),
            S.REJECTED: (S.SUBMITTED, S.REJECTED),
            S.CANCELLED: (S.CANCELLED,),
            S.EXPIRED: (S.SUBMITTED, S.ACKNOWLEDGED, S.EXPIRED),
        }
        for start, path in reach.items():
            for target in OrderStatus:
                if target in EXPECTED[start]:
                    continue
                o = new_order()
                drive(o, *path)
                self.assertIs(o.status, start)
                with self.assertRaises(InvalidOrderTransitionError, msg=f"{start}->{target}"):
                    o.transition_to(target, at=NOW, reason="x")
                self.assertIs(o.status, start)

    def test_happy_path_and_history(self):
        o = new_order()
        drive(o, S.SUBMITTED, S.ACKNOWLEDGED)
        o.apply_fill(fill("ORD-1", "F1", 10))
        self.assertIs(o.status, S.FILLED)
        self.assertEqual([h.to_status for h in o.history], [S.SUBMITTED, S.ACKNOWLEDGED, S.FILLED])
        self.assertTrue(o.is_terminal)

    def test_cannot_skip_submission(self):
        o = new_order()
        with self.assertRaises(InvalidOrderTransitionError):
            o.transition_to(S.ACKNOWLEDGED, at=NOW, reason="x")

    def test_filled_requires_quantity(self):
        o = new_order()
        drive(o, S.SUBMITTED, S.ACKNOWLEDGED)
        with self.assertRaises(InvalidOrderTransitionError):
            o.transition_to(S.FILLED, at=NOW, reason="claimed filled without fills")

    def test_transition_requires_reason(self):
        o = new_order()
        with self.assertRaises(DomainValidationError):
            o.transition_to(S.SUBMITTED, at=NOW, reason="")


class PartialFillTests(unittest.TestCase):
    def setUp(self):
        self.o = new_order(10)
        drive(self.o, S.SUBMITTED, S.ACKNOWLEDGED)

    def test_partial_then_complete(self):
        self.o.apply_fill(fill("ORD-1", "F1", 3, "100"))
        self.assertIs(self.o.status, S.PARTIALLY_FILLED)
        self.assertEqual((self.o.filled_quantity, self.o.remaining_quantity), (3, 7))
        self.o.apply_fill(fill("ORD-1", "F2", 3, "102"))
        self.assertIs(self.o.status, S.PARTIALLY_FILLED)
        self.o.apply_fill(fill("ORD-1", "F3", 4, "101"))
        self.assertIs(self.o.status, S.FILLED)
        self.assertEqual(self.o.remaining_quantity, 0)
        # (300 + 306 + 404) / 10
        from decimal import Decimal
        self.assertEqual(self.o.average_fill_price, Decimal("101"))

    def test_overfill_rejected(self):
        self.o.apply_fill(fill("ORD-1", "F1", 8))
        with self.assertRaises(DomainValidationError):
            self.o.apply_fill(fill("ORD-1", "F2", 3))
        self.assertEqual(self.o.filled_quantity, 8)

    def test_duplicate_fill_is_idempotent(self):
        f = fill("ORD-1", "F1", 3)
        self.assertTrue(self.o.apply_fill(f))
        self.assertFalse(self.o.apply_fill(f))
        self.assertEqual(self.o.filled_quantity, 3)

    def test_conflicting_duplicate_fill_rejected(self):
        self.o.apply_fill(fill("ORD-1", "F1", 3))
        with self.assertRaises(DomainValidationError):
            self.o.apply_fill(fill("ORD-1", "F1", 4))

    def test_fill_for_other_order_rejected(self):
        with self.assertRaises(DomainValidationError):
            self.o.apply_fill(fill("ORD-2", "F1", 1))

    def test_partial_then_cancel_keeps_fills(self):
        self.o.apply_fill(fill("ORD-1", "F1", 4))
        drive(self.o, S.CANCEL_PENDING)
        self.o.apply_fill(fill("ORD-1", "F2", 2))  # fill races the cancel
        self.assertIs(self.o.status, S.CANCEL_PENDING)
        drive(self.o, S.CANCELLED)
        self.assertEqual((self.o.filled_quantity, self.o.remaining_quantity), (6, 4))

    def test_cancel_rejected_returns_to_partially_filled(self):
        self.o.apply_fill(fill("ORD-1", "F1", 4))
        drive(self.o, S.CANCEL_PENDING, S.PARTIALLY_FILLED)
        self.assertIs(self.o.status, S.PARTIALLY_FILLED)

    def test_cannot_reject_after_fill(self):
        self.o.apply_fill(fill("ORD-1", "F1", 4))
        with self.assertRaises(InvalidOrderTransitionError):
            self.o.transition_to(S.REJECTED, at=NOW, reason="x")

    def test_no_fill_after_terminal(self):
        drive(self.o, S.CANCELLED)
        with self.assertRaises(InvalidOrderTransitionError):
            self.o.apply_fill(fill("ORD-1", "F1", 1))

    def test_fill_before_ack(self):
        o = new_order()
        drive(o, S.SUBMITTED)
        o.apply_fill(fill("ORD-1", "F1", 2))
        self.assertIs(o.status, S.PARTIALLY_FILLED)


class UnknownOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.o = new_order(10)
        drive(self.o, S.SUBMITTED, S.UNKNOWN)

    def test_unknown_is_neither_terminal_nor_success(self):
        self.assertTrue(self.o.is_ambiguous)
        self.assertFalse(self.o.is_terminal)
        self.assertEqual(self.o.filled_quantity, 0)

    def test_cannot_leave_unknown_without_reconciliation(self):
        for target in EXPECTED[S.UNKNOWN]:
            with self.assertRaises(ReconciliationRequiredError, msg=target):
                self.o.transition_to(target, at=NOW, reason="assumed")
        self.assertIs(self.o.status, S.UNKNOWN)

    def test_fill_on_unknown_requires_reconciliation(self):
        with self.assertRaises(ReconciliationRequiredError):
            self.o.apply_fill(fill("ORD-1", "F1", 10))

    def test_resolve_via_reconciliation(self):
        self.o.transition_to(S.REJECTED, at=NOW + timedelta(seconds=5), reason="order book: rejected", via_reconciliation=True)
        self.assertIs(self.o.status, S.REJECTED)
        self.assertTrue(self.o.history[-1].via_reconciliation)

    def test_resolve_with_fills_via_reconciliation(self):
        self.o.apply_fill(fill("ORD-1", "F1", 10), via_reconciliation=True)
        self.assertIs(self.o.status, S.FILLED)

    def test_unknown_cannot_go_back_to_submitted_or_created(self):
        for target in (S.CREATED, S.SUBMITTED, S.UNKNOWN):
            with self.assertRaises(InvalidOrderTransitionError):
                self.o.transition_to(target, at=NOW, reason="x", via_reconciliation=True)


class BrokerIdTests(unittest.TestCase):
    def test_broker_id_separate_and_immutable(self):
        o = new_order()
        self.assertEqual(o.order_id, "ORD-1")
        self.assertIsNone(o.broker_order_id)
        o.assign_broker_order_id("2611180001")
        o.assign_broker_order_id("2611180001")  # idempotent
        self.assertEqual(o.order_id, "ORD-1")
        with self.assertRaises(DomainValidationError):
            o.assign_broker_order_id("999")

    def test_fill_carrying_conflicting_broker_id_rejected(self):
        o = new_order()
        drive(o, S.SUBMITTED)
        o.assign_broker_order_id("B1")
        with self.assertRaises(DomainValidationError):
            o.apply_fill(fill("ORD-1", "F1", 1, broker_id="B2"))


if __name__ == "__main__":
    unittest.main()
