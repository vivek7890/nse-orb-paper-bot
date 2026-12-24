"""Order entity and its explicit lifecycle state machine.

Rules enforced here (see docs/ORDER_LIFECYCLE.md):

* Only transitions listed in ``ALLOWED_TRANSITIONS`` are permitted.
* Terminal states (FILLED, REJECTED, CANCELLED, EXPIRED) never change.
* UNKNOWN is neither success nor failure. Leaving UNKNOWN requires
  ``via_reconciliation=True``, i.e. evidence obtained from the broker's order
  book, never an assumption or a retry.
* PARTIALLY_FILLED / FILLED must agree with the recorded fill quantities.
* The internal ``order_id`` and the broker's ``broker_order_id`` are distinct;
  the broker id may be assigned once and never changed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional

from .errors import DomainValidationError, InvalidOrderTransitionError, ReconciliationRequiredError
from .models import OrderFill, OrderRequest
from .validation import require_aware, require_identifier


class OrderStatus(Enum):
    CREATED = "CREATED"
    SUBMITTED = "SUBMITTED"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    REJECTED = "REJECTED"
    CANCEL_PENDING = "CANCEL_PENDING"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"


S = OrderStatus

TERMINAL_STATUSES: frozenset[OrderStatus] = frozenset({S.FILLED, S.REJECTED, S.CANCELLED, S.EXPIRED})

#: The complete transition table. Anything absent is forbidden.
ALLOWED_TRANSITIONS: Mapping[OrderStatus, frozenset[OrderStatus]] = MappingProxyType(
    {
        # CREATED -> CANCELLED: abandoned locally before anything was sent.
        S.CREATED: frozenset({S.SUBMITTED, S.CANCELLED}),
        # Fills can legitimately arrive before the acknowledgement.
        S.SUBMITTED: frozenset({S.ACKNOWLEDGED, S.REJECTED, S.PARTIALLY_FILLED, S.FILLED, S.UNKNOWN}),
        S.ACKNOWLEDGED: frozenset(
            {S.PARTIALLY_FILLED, S.FILLED, S.CANCEL_PENDING, S.CANCELLED, S.REJECTED, S.EXPIRED, S.UNKNOWN}
        ),
        S.PARTIALLY_FILLED: frozenset({S.FILLED, S.CANCEL_PENDING, S.CANCELLED, S.EXPIRED, S.UNKNOWN}),
        # Cancel rejected -> back to ACKNOWLEDGED / PARTIALLY_FILLED.
        S.CANCEL_PENDING: frozenset(
            {S.CANCELLED, S.FILLED, S.PARTIALLY_FILLED, S.ACKNOWLEDGED, S.EXPIRED, S.UNKNOWN}
        ),
        # Only reachable via reconciliation (enforced in Order.transition_to).
        S.UNKNOWN: frozenset(
            {S.ACKNOWLEDGED, S.PARTIALLY_FILLED, S.FILLED, S.REJECTED, S.CANCELLED, S.EXPIRED, S.CANCEL_PENDING}
        ),
        S.FILLED: frozenset(),
        S.REJECTED: frozenset(),
        S.CANCELLED: frozenset(),
        S.EXPIRED: frozenset(),
    }
)

#: States in which incoming fills are accepted without reconciliation.
_FILLABLE = frozenset({S.SUBMITTED, S.ACKNOWLEDGED, S.PARTIALLY_FILLED, S.CANCEL_PENDING})


def is_transition_allowed(current: OrderStatus, new: OrderStatus) -> bool:
    return new in ALLOWED_TRANSITIONS[current]


@dataclass(frozen=True)
class StatusChange:
    from_status: OrderStatus
    to_status: OrderStatus
    at: datetime
    reason: str
    via_reconciliation: bool = False


class Order:
    """Mutable order entity. Mutate only through the methods below."""

    def __init__(self, order_id: str, request: OrderRequest, created_at: datetime) -> None:
        self._order_id = require_identifier(order_id, "order_id")
        if not isinstance(request, OrderRequest):
            raise DomainValidationError("request must be an OrderRequest")
        self._request = request
        self._created_at = require_aware(created_at, "created_at")
        self._status = S.CREATED
        self._broker_order_id: Optional[str] = None
        self._filled_quantity = 0
        self._fill_notional = Decimal("0")
        self._fills: list[OrderFill] = []
        self._history: list[StatusChange] = []
        self._last_message = ""

    # ------------------------------------------------------------------ views
    @property
    def order_id(self) -> str:
        return self._order_id

    @property
    def request(self) -> OrderRequest:
        return self._request

    @property
    def request_id(self) -> str:
        return self._request.request_id

    @property
    def quantity(self) -> int:
        return self._request.quantity

    @property
    def created_at(self) -> datetime:
        return self._created_at

    @property
    def status(self) -> OrderStatus:
        return self._status

    @property
    def broker_order_id(self) -> Optional[str]:
        return self._broker_order_id

    @property
    def filled_quantity(self) -> int:
        return self._filled_quantity

    @property
    def remaining_quantity(self) -> int:
        return self.quantity - self._filled_quantity

    @property
    def average_fill_price(self) -> Optional[Decimal]:
        if self._filled_quantity == 0:
            return None
        return self._fill_notional / self._filled_quantity

    @property
    def fills(self) -> tuple[OrderFill, ...]:
        return tuple(self._fills)

    @property
    def history(self) -> tuple[StatusChange, ...]:
        return tuple(self._history)

    @property
    def is_terminal(self) -> bool:
        return self._status in TERMINAL_STATUSES

    @property
    def is_ambiguous(self) -> bool:
        return self._status is S.UNKNOWN

    @property
    def last_message(self) -> str:
        return self._last_message

    # -------------------------------------------------------------- mutation
    def assign_broker_order_id(self, broker_order_id: str) -> None:
        require_identifier(broker_order_id, "broker_order_id")
        if self._broker_order_id is not None and self._broker_order_id != broker_order_id:
            raise DomainValidationError(
                f"order {self._order_id} already has broker id {self._broker_order_id}; "
                f"refusing to overwrite with {broker_order_id}"
            )
        self._broker_order_id = broker_order_id

    def transition_to(
        self,
        new_status: OrderStatus,
        *,
        at: datetime,
        reason: str,
        via_reconciliation: bool = False,
    ) -> None:
        if not isinstance(new_status, OrderStatus):
            raise DomainValidationError("new_status must be OrderStatus")
        require_aware(at, "at")
        if not isinstance(reason, str) or not reason:
            raise DomainValidationError("every transition needs a reason")
        current = self._status
        if current is S.UNKNOWN and not via_reconciliation:
            raise ReconciliationRequiredError(
                f"order {self._order_id} is UNKNOWN; only broker reconciliation may resolve it"
            )
        if not is_transition_allowed(current, new_status):
            raise InvalidOrderTransitionError(
                f"order {self._order_id}: {current.value} -> {new_status.value} is not allowed"
            )
        self._check_quantity_consistency(new_status)
        self._history.append(StatusChange(current, new_status, at, reason, via_reconciliation))
        self._status = new_status
        self._last_message = reason

    def apply_fill(self, fill: OrderFill, *, via_reconciliation: bool = False) -> bool:
        """Record an execution. Returns False if this fill id was already applied."""
        if not isinstance(fill, OrderFill):
            raise DomainValidationError("fill must be an OrderFill")
        if fill.order_id != self._order_id:
            raise DomainValidationError(f"fill {fill.fill_id} belongs to order {fill.order_id}")
        if any(f.fill_id == fill.fill_id for f in self._fills):
            existing = next(f for f in self._fills if f.fill_id == fill.fill_id)
            if existing != fill:
                raise DomainValidationError(f"conflicting duplicate fill {fill.fill_id}")
            return False
        if self._status is S.UNKNOWN:
            if not via_reconciliation:
                raise ReconciliationRequiredError(
                    f"order {self._order_id} is UNKNOWN; fills must arrive via reconciliation"
                )
        elif self._status not in _FILLABLE:
            raise InvalidOrderTransitionError(
                f"order {self._order_id}: cannot apply fill in state {self._status.value}"
            )
        if fill.quantity > self.remaining_quantity:
            raise DomainValidationError(
                f"overfill: fill {fill.quantity} exceeds remaining {self.remaining_quantity}"
            )
        if fill.broker_order_id is not None:
            self.assign_broker_order_id(fill.broker_order_id)

        self._fills.append(fill)
        self._filled_quantity += fill.quantity
        self._fill_notional += fill.price * fill.quantity

        if self.remaining_quantity == 0:
            target = S.FILLED
        elif self._status is S.CANCEL_PENDING:
            target = None  # stay CANCEL_PENDING; the cancel is still in flight
        elif self._status is S.PARTIALLY_FILLED:
            target = None
        else:
            target = S.PARTIALLY_FILLED
        if target is not None:
            self.transition_to(
                target,
                at=fill.timestamp,
                reason=f"fill {fill.fill_id}: {fill.quantity} @ {fill.price}",
                via_reconciliation=via_reconciliation,
            )
        return True

    # --------------------------------------------------------------- helpers
    def _check_quantity_consistency(self, new_status: OrderStatus) -> None:
        if new_status is S.FILLED and self.remaining_quantity != 0:
            raise InvalidOrderTransitionError(
                f"order {self._order_id}: FILLED requires all {self.quantity} filled, "
                f"have {self._filled_quantity}"
            )
        if new_status is S.PARTIALLY_FILLED and not (0 < self._filled_quantity < self.quantity):
            raise InvalidOrderTransitionError(
                f"order {self._order_id}: PARTIALLY_FILLED requires 0 < filled < quantity"
            )
        if new_status in (S.REJECTED,) and self._filled_quantity > 0:
            raise InvalidOrderTransitionError(
                f"order {self._order_id}: cannot be REJECTED after {self._filled_quantity} filled"
            )
        if new_status is S.ACKNOWLEDGED and self._filled_quantity > 0:
            raise InvalidOrderTransitionError(
                f"order {self._order_id}: has fills; use PARTIALLY_FILLED instead of ACKNOWLEDGED"
            )

    def __repr__(self) -> str:
        return (
            f"Order(order_id={self._order_id!r}, broker_order_id={self._broker_order_id!r}, "
            f"status={self._status.value}, filled={self._filled_quantity}/{self.quantity})"
        )
