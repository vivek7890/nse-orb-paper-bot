"""Abstract broker-facing interfaces. NO implementations exist in M1.

Trust boundary: everything returned by an implementation of these interfaces
is untrusted input. It must be validated into domain objects (whose
constructors reject malformed data) before use, and it never decides whether
an order is allowed — only our risk engine does.

Only ``ExecutionService`` may hold an ``OrderExecutor``. Strategies receive
no reference to any object defined here.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Optional, Sequence

from ..domain.errors import DomainValidationError
from ..domain.models import AccountBalance, Candle, Instrument, MarketTick, OrderRequest, Position
from ..domain.order import OrderStatus


class BrokerEnvironment(Enum):
    """Declared by every executor. ExecutionService refuses LIVE in M1."""

    SIMULATED = "SIMULATED"
    LIVE = "LIVE"


class SubmissionOutcome(Enum):
    ACCEPTED = "ACCEPTED"     # broker returned an order id
    REJECTED = "REJECTED"     # broker definitively refused
    AMBIGUOUS = "AMBIGUOUS"   # cannot tell; becomes UNKNOWN, never retried


@dataclass(frozen=True)
class SubmissionResult:
    outcome: SubmissionOutcome
    broker_order_id: Optional[str] = None
    message: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.outcome, SubmissionOutcome):
            raise DomainValidationError("outcome must be SubmissionOutcome")
        if self.outcome is SubmissionOutcome.ACCEPTED and not self.broker_order_id:
            raise DomainValidationError("ACCEPTED requires broker_order_id")


@dataclass(frozen=True)
class BrokerOrderReport:
    """Broker's view of one order, used for reconciliation."""

    broker_order_id: str
    status: OrderStatus
    filled_quantity: int
    average_price: Optional[Decimal]
    message: str = ""
    client_reference: Optional[str] = None  # our order_id, if the broker echoes it


class OrderExecutor(ABC):
    @property
    @abstractmethod
    def environment(self) -> BrokerEnvironment: ...

    @abstractmethod
    def submit_order(self, order_id: str, request: OrderRequest) -> SubmissionResult:
        """Send exactly once. Must not retry internally. Timeouts → AMBIGUOUS."""

    @abstractmethod
    def cancel_order(self, order_id: str, broker_order_id: str) -> SubmissionResult: ...

    @abstractmethod
    def get_order_report(self, broker_order_id: str) -> Optional[BrokerOrderReport]: ...

    @abstractmethod
    def list_order_reports(self) -> Sequence[BrokerOrderReport]:
        """All of today's orders, for reconciliation of UNKNOWN submissions."""


class MarketDataProvider(ABC):
    @abstractmethod
    def get_last_tick(self, instrument: Instrument) -> Optional[MarketTick]: ...

    @abstractmethod
    def get_candles(self, instrument: Instrument, start: datetime, end: datetime, interval_minutes: int) -> Sequence[Candle]: ...


class PositionProvider(ABC):
    @abstractmethod
    def get_positions(self) -> Sequence[Position]: ...


class AccountProvider(ABC):
    @abstractmethod
    def get_account_balance(self) -> AccountBalance: ...


class FullBrokerInterface(OrderExecutor, MarketDataProvider, PositionProvider, AccountProvider, ABC):
    """Orders, market data, positions and account in one adapter. Not implemented by any broker yet.

    (Named ``BrokerAdapter`` until 2026-12-07; that name now belongs to the
    wrapper in ``brokers/adapter.py``.)"""

    @property
    @abstractmethod
    def name(self) -> str: ...

    @abstractmethod
    def health_check(self) -> bool: ...
