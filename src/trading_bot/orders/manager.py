"""Order manager: the single owner of all ``Order`` entities.

Responsibilities
* Create orders only from an *approved* ``RiskDecision`` for the same request.
* Enforce one-time use of every ``request_id`` (idempotency key), forever,
  including after rejection or an UNKNOWN outcome. There is no retry API.
* Map internal ids to broker ids, apply broker events, and expose the views
  the risk engine needs (active orders, ambiguity, entries today).
* Resolve UNKNOWN orders only through ``resolve_unknown`` with reconciliation
  evidence.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from ..domain.clock import Clock
from ..domain.enums import SignalIntent
from ..domain.errors import (
    DomainValidationError,
    DuplicateOrderError,
    InvalidOrderTransitionError,
    ReconciliationRequiredError,
    RiskApprovalRequiredError,
)
from ..domain.models import OrderFill, OrderRequest, RiskDecision
from ..domain.order import Order, OrderStatus
from ..domain.validation import require_aware


@dataclass(frozen=True)
class ReconciliationResolution:
    """Broker evidence used to resolve an UNKNOWN order.

    ``fills`` must contain every execution the broker reports for the order
    that we have not yet recorded. ``status`` is the broker-reported state.
    """

    status: OrderStatus
    evidence: str
    observed_at: datetime
    broker_order_id: Optional[str] = None
    fills: tuple[OrderFill, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.status, OrderStatus) or self.status in (OrderStatus.UNKNOWN, OrderStatus.CREATED, OrderStatus.SUBMITTED):
            raise DomainValidationError("resolution status must be a broker-observable, non-UNKNOWN state")
        if not isinstance(self.evidence, str) or not self.evidence.strip():
            raise DomainValidationError("reconciliation evidence is mandatory")
        require_aware(self.observed_at, "observed_at")


class OrderManager:
    def __init__(self, clock: Clock, *, id_prefix: str = "ORD") -> None:
        self._clock = clock
        self._prefix = id_prefix
        self._seq = itertools.count(1)
        self._orders: dict[str, Order] = {}
        self._by_request: dict[str, str] = {}
        self._by_broker: dict[str, str] = {}

    # ----------------------------------------------------------------- create
    def create_order(self, request: OrderRequest, decision: RiskDecision) -> Order:
        if not isinstance(decision, RiskDecision) or not decision.approved:
            raise RiskApprovalRequiredError("orders can only be created from an approved risk decision")
        if decision.request_id != request.request_id:
            raise RiskApprovalRequiredError("risk decision does not belong to this request")
        if request.request_id in self._by_request:
            raise DuplicateOrderError(
                f"request_id {request.request_id} already used by order {self._by_request[request.request_id]}"
            )
        order_id = f"{self._prefix}-{next(self._seq):06d}"
        order = Order(order_id, request, self._clock.now())
        self._orders[order_id] = order
        self._by_request[request.request_id] = order_id
        return order

    # ------------------------------------------------------------------ query
    def get(self, order_id: str) -> Order:
        try:
            return self._orders[order_id]
        except KeyError:
            raise KeyError(f"unknown internal order id {order_id}") from None

    def get_by_broker_id(self, broker_order_id: str) -> Optional[Order]:
        oid = self._by_broker.get(broker_order_id)
        return self._orders.get(oid) if oid else None

    def all_orders(self) -> tuple[Order, ...]:
        return tuple(self._orders.values())

    def active_orders(self) -> tuple[Order, ...]:
        return tuple(o for o in self._orders.values() if not o.is_terminal)

    def unknown_orders(self) -> tuple[Order, ...]:
        return tuple(o for o in self._orders.values() if o.is_ambiguous)

    def has_unresolved_ambiguity(self) -> bool:
        return any(o.is_ambiguous for o in self._orders.values())

    def seen_request_ids(self) -> frozenset[str]:
        return frozenset(self._by_request)

    def active_order_instruments(self) -> frozenset[str]:
        return frozenset(o.request.instrument.instrument_id for o in self.active_orders())

    def entries_submitted_on(self, day) -> int:
        """ENTRY orders that reached SUBMITTED (incl. later rejected/unknown) on ``day``."""
        count = 0
        for o in self._orders.values():
            if o.request.intent is not SignalIntent.ENTRY:
                continue
            if any(h.to_status is OrderStatus.SUBMITTED and h.at.date() == day for h in o.history):
                count += 1
        return count

    # ------------------------------------------------------- lifecycle events
    def mark_submitted(self, order_id: str) -> Order:
        order = self.get(order_id)
        order.transition_to(OrderStatus.SUBMITTED, at=self._clock.now(), reason="sent to broker")
        return order

    def record_acknowledged(self, order_id: str, broker_order_id: str) -> Order:
        order = self.get(order_id)
        if order.is_ambiguous:
            # A late acknowledgement is useful evidence, but resolving UNKNOWN
            # is reserved for resolve_unknown() with an order-book check.
            raise ReconciliationRequiredError(
                f"order {order_id} is UNKNOWN; late ack for {broker_order_id} must go through reconciliation"
            )
        if order.status is OrderStatus.SUBMITTED:
            self._bind_broker_id(order, broker_order_id)
            order.transition_to(OrderStatus.ACKNOWLEDGED, at=self._clock.now(), reason="broker acknowledged")
        elif order.broker_order_id == broker_order_id:
            pass  # duplicate acknowledgement: idempotent
        else:
            raise InvalidOrderTransitionError(
                f"order {order_id}: acknowledgement not valid in state {order.status.value}"
            )
        return order

    def record_rejected(self, order_id: str, reason: str, broker_order_id: Optional[str] = None) -> Order:
        order = self.get(order_id)
        if broker_order_id:
            self._bind_broker_id(order, broker_order_id)
        order.transition_to(OrderStatus.REJECTED, at=self._clock.now(), reason=f"broker rejected: {reason}")
        return order

    def record_ambiguous(self, order_id: str, reason: str) -> Order:
        """Submission outcome is unknown (timeout, dropped connection, garbled reply).

        The order is NOT retried. Trading is blocked by the risk engine until
        ``resolve_unknown`` is called with broker evidence.
        """
        order = self.get(order_id)
        order.transition_to(OrderStatus.UNKNOWN, at=self._clock.now(), reason=f"ambiguous: {reason}")
        return order

    def record_fill(self, fill: OrderFill) -> bool:
        order = self.get(fill.order_id)
        applied = order.apply_fill(fill)
        if order.broker_order_id:
            self._by_broker.setdefault(order.broker_order_id, order.order_id)
        return applied

    def request_cancel(self, order_id: str) -> Order:
        order = self.get(order_id)
        order.transition_to(OrderStatus.CANCEL_PENDING, at=self._clock.now(), reason="cancel requested")
        return order

    def record_cancelled(self, order_id: str, reason: str = "broker confirmed cancel") -> Order:
        order = self.get(order_id)
        order.transition_to(OrderStatus.CANCELLED, at=self._clock.now(), reason=reason)
        return order

    def record_expired(self, order_id: str, reason: str = "order expired at session end") -> Order:
        order = self.get(order_id)
        order.transition_to(OrderStatus.EXPIRED, at=self._clock.now(), reason=reason)
        return order

    def resolve_unknown(self, order_id: str, resolution: ReconciliationResolution) -> Order:
        order = self.get(order_id)
        if not order.is_ambiguous:
            raise ReconciliationRequiredError(f"order {order_id} is {order.status.value}, not UNKNOWN")
        if resolution.broker_order_id:
            self._bind_broker_id(order, resolution.broker_order_id)
        for fill in resolution.fills:
            order.apply_fill(fill, via_reconciliation=True)
        if order.status is not resolution.status:
            order.transition_to(
                resolution.status,
                at=resolution.observed_at,
                reason=f"reconciled: {resolution.evidence}",
                via_reconciliation=order.is_ambiguous,
            )
        return order

    # ---------------------------------------------------------------- helpers
    def _bind_broker_id(self, order: Order, broker_order_id: str) -> None:
        other = self._by_broker.get(broker_order_id)
        if other is not None and other != order.order_id:
            raise DomainValidationError(f"broker id {broker_order_id} already bound to order {other}")
        order.assign_broker_order_id(broker_order_id)
        self._by_broker[broker_order_id] = order.order_id
