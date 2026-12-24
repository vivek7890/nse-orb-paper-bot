"""Immutable, validated domain value objects.

All objects here are frozen dataclasses validated in ``__post_init__``. They
contain no broker-specific fields (no Angel One symbol tokens, no SmartAPI
codes); adapters translate at the trust boundary.

The mutable ``Order`` entity lives in :mod:`trading_bot.domain.order` because
it owns the lifecycle state machine.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Optional

from .enums import Exchange, OrderType, ProductType, Segment, Side, SignalIntent
from .errors import DomainValidationError
from .validation import (
    IST,
    require_aware,
    require_enum,
    require_identifier,
    require_int,
    require_non_negative_decimal,
    require_non_negative_int,
    require_positive_decimal,
    require_positive_int,
    require_tick_multiple,
    to_decimal,
)

# NSE trading symbols: upper-case alphanumerics plus & - (e.g. "M&M", "BAJAJ-AUTO").
_SYMBOL_RE = re.compile(r"[A-Z0-9][A-Z0-9&\-]{0,29}")


def _set(obj: object, name: str, value: object) -> None:
    object.__setattr__(obj, name, value)


# --------------------------------------------------------------------------- #
# Instruments and market data
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Instrument:
    symbol: str
    exchange: Exchange
    segment: Segment
    tick_size: Decimal = Decimal("0.05")
    lot_size: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not _SYMBOL_RE.fullmatch(self.symbol):
            raise DomainValidationError(f"symbol: invalid NSE symbol {self.symbol!r}")
        require_enum(self.exchange, Exchange, "exchange")
        require_enum(self.segment, Segment, "segment")
        _set(self, "tick_size", require_positive_decimal(self.tick_size, "tick_size"))
        require_positive_int(self.lot_size, "lot_size")

    @property
    def instrument_id(self) -> str:
        """Stable broker-independent identifier, e.g. ``NSE:RELIANCE``."""
        return f"{self.exchange.value}:{self.symbol}"

    @property
    def is_cash_equity(self) -> bool:
        return self.segment is Segment.CASH_EQUITY


@dataclass(frozen=True)
class MarketTick:
    instrument: Instrument
    last_price: Decimal
    exchange_timestamp: datetime
    received_at: datetime
    volume: Optional[int] = None
    bid: Optional[Decimal] = None
    ask: Optional[Decimal] = None
    day_high: Optional[Decimal] = None
    day_low: Optional[Decimal] = None

    def __post_init__(self) -> None:
        require_enum_like(self.instrument, Instrument, "instrument")
        _set(self, "last_price", require_positive_decimal(self.last_price, "last_price"))
        require_aware(self.exchange_timestamp, "exchange_timestamp")
        require_aware(self.received_at, "received_at")
        if self.volume is not None:
            require_non_negative_int(self.volume, "volume")
        if self.bid is not None:
            _set(self, "bid", require_positive_decimal(self.bid, "bid"))
        if self.ask is not None:
            _set(self, "ask", require_positive_decimal(self.ask, "ask"))
        if self.day_high is not None:
            _set(self, "day_high", require_positive_decimal(self.day_high, "day_high"))
        if self.day_low is not None:
            _set(self, "day_low", require_positive_decimal(self.day_low, "day_low"))
        if self.bid is not None and self.ask is not None and self.bid > self.ask:
            raise DomainValidationError(f"crossed quote: bid {self.bid} > ask {self.ask}")


@dataclass(frozen=True)
class Candle:
    instrument: Instrument
    start: datetime
    end: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int

    def __post_init__(self) -> None:
        require_enum_like(self.instrument, Instrument, "instrument")
        require_aware(self.start, "start")
        require_aware(self.end, "end")
        if self.end <= self.start:
            raise DomainValidationError("candle end must be after start")
        for name in ("open", "high", "low", "close"):
            _set(self, name, require_positive_decimal(getattr(self, name), name))
        require_non_negative_int(self.volume, "volume")
        if self.high < max(self.open, self.close, self.low):
            raise DomainValidationError("candle high is below open/close/low")
        if self.low > min(self.open, self.close, self.high):
            raise DomainValidationError("candle low is above open/close/high")

    @property
    def interval(self) -> timedelta:
        return self.end - self.start


# --------------------------------------------------------------------------- #
# Signals and orders
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TradingSignal:
    """A strategy's *proposal*. It carries no authority to trade."""

    signal_id: str
    strategy_id: str
    instrument: Instrument
    side: Side
    intent: SignalIntent
    generated_at: datetime
    reference_price: Decimal
    stop_loss_price: Optional[Decimal] = None
    rationale: str = ""

    def __post_init__(self) -> None:
        require_identifier(self.signal_id, "signal_id")
        require_identifier(self.strategy_id, "strategy_id")
        require_enum_like(self.instrument, Instrument, "instrument")
        require_enum(self.side, Side, "side")
        require_enum(self.intent, SignalIntent, "intent")
        require_aware(self.generated_at, "generated_at")
        _set(self, "reference_price", require_positive_decimal(self.reference_price, "reference_price"))
        if self.stop_loss_price is not None:
            _set(self, "stop_loss_price", require_positive_decimal(self.stop_loss_price, "stop_loss_price"))
        if self.intent is SignalIntent.ENTRY:
            if self.stop_loss_price is None:
                raise DomainValidationError("ENTRY signal requires stop_loss_price")
            _check_stop_side(self.side, self.reference_price, self.stop_loss_price)
        if not isinstance(self.rationale, str):
            raise DomainValidationError("rationale must be str")


@dataclass(frozen=True)
class OrderRequest:
    """A fully specified order proposal that must pass the risk engine.

    ``request_id`` is the internal idempotency key. It may be used for at most
    one order, ever; a request that ended UNKNOWN can never be resubmitted
    under the same or a new key without reconciliation.
    """

    request_id: str
    strategy_id: str
    instrument: Instrument
    side: Side
    intent: SignalIntent
    quantity: int
    order_type: OrderType
    product: ProductType
    created_at: datetime
    limit_price: Optional[Decimal] = None
    trigger_price: Optional[Decimal] = None
    stop_loss_price: Optional[Decimal] = None
    signal_id: Optional[str] = None

    def __post_init__(self) -> None:
        require_identifier(self.request_id, "request_id")
        require_identifier(self.strategy_id, "strategy_id")
        if self.signal_id is not None:
            require_identifier(self.signal_id, "signal_id")
        require_enum_like(self.instrument, Instrument, "instrument")
        require_enum(self.side, Side, "side")
        require_enum(self.intent, SignalIntent, "intent")
        require_enum(self.order_type, OrderType, "order_type")
        require_enum(self.product, ProductType, "product")
        require_aware(self.created_at, "created_at")
        require_positive_int(self.quantity, "quantity")
        if self.quantity % self.instrument.lot_size != 0:
            raise DomainValidationError(
                f"quantity {self.quantity} is not a multiple of lot size {self.instrument.lot_size}"
            )
        tick = self.instrument.tick_size
        for name in ("limit_price", "trigger_price", "stop_loss_price"):
            value = getattr(self, name)
            if value is not None:
                value = require_positive_decimal(value, name)
                require_tick_multiple(value, tick, name)
                _set(self, name, value)

        needs_limit = self.order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT)
        needs_trigger = self.order_type in (OrderType.STOP_LIMIT, OrderType.STOP_MARKET)
        if needs_limit and self.limit_price is None:
            raise DomainValidationError(f"{self.order_type.value} order requires limit_price")
        if not needs_limit and self.limit_price is not None:
            raise DomainValidationError(f"{self.order_type.value} order must not set limit_price")
        if needs_trigger and self.trigger_price is None:
            raise DomainValidationError(f"{self.order_type.value} order requires trigger_price")
        if not needs_trigger and self.trigger_price is not None:
            raise DomainValidationError(f"{self.order_type.value} order must not set trigger_price")
        if self.intent is SignalIntent.ENTRY and self.stop_loss_price is None:
            raise DomainValidationError("ENTRY order requires stop_loss_price for risk sizing")


@dataclass(frozen=True)
class OrderFill:
    """One execution report. ``order_id`` is the INTERNAL order identifier."""

    fill_id: str
    order_id: str
    quantity: int
    price: Decimal
    timestamp: datetime
    broker_order_id: Optional[str] = None
    charges: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        require_identifier(self.fill_id, "fill_id")
        require_identifier(self.order_id, "order_id")
        if self.broker_order_id is not None:
            require_identifier(self.broker_order_id, "broker_order_id")
        require_positive_int(self.quantity, "quantity")
        _set(self, "price", require_positive_decimal(self.price, "price"))
        require_aware(self.timestamp, "timestamp")
        _set(self, "charges", require_non_negative_decimal(self.charges, "charges"))


# --------------------------------------------------------------------------- #
# Positions, account, risk and records
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Position:
    """Snapshot of net exposure. Positive quantity = long, negative = short."""

    instrument: Instrument
    quantity: int
    average_price: Decimal
    product: ProductType = ProductType.INTRADAY
    realized_pnl: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        require_enum_like(self.instrument, Instrument, "instrument")
        require_int(self.quantity, "quantity")
        require_enum(self.product, ProductType, "product")
        _set(self, "average_price", require_non_negative_decimal(self.average_price, "average_price"))
        _set(self, "realized_pnl", to_decimal(self.realized_pnl, "realized_pnl"))
        if self.quantity != 0 and self.average_price == 0:
            raise DomainValidationError("open position requires a positive average_price")
        if self.quantity == 0 and self.average_price != 0:
            raise DomainValidationError("flat position must have average_price 0")

    @property
    def is_flat(self) -> bool:
        return self.quantity == 0

    def unrealized_pnl(self, mark_price: Decimal) -> Decimal:
        mark = require_positive_decimal(mark_price, "mark_price")
        return (mark - self.average_price) * self.quantity


@dataclass(frozen=True)
class AccountBalance:
    available_cash: Decimal
    total_equity: Decimal
    start_of_day_equity: Decimal
    as_of: datetime

    def __post_init__(self) -> None:
        _set(self, "available_cash", require_non_negative_decimal(self.available_cash, "available_cash"))
        _set(self, "total_equity", require_positive_decimal(self.total_equity, "total_equity"))
        _set(
            self,
            "start_of_day_equity",
            require_positive_decimal(self.start_of_day_equity, "start_of_day_equity"),
        )
        require_aware(self.as_of, "as_of")


@dataclass(frozen=True)
class RiskCheckResult:
    name: str
    passed: bool
    message: str

    def __post_init__(self) -> None:
        require_identifier(self.name, "name")
        if not isinstance(self.passed, bool):
            raise DomainValidationError("passed must be bool")
        if not isinstance(self.message, str) or not self.message:
            raise DomainValidationError("every risk check needs an explicit message")


@dataclass(frozen=True)
class RiskDecision:
    request_id: str
    approved: bool
    checks: tuple[RiskCheckResult, ...]
    evaluated_at: datetime

    def __post_init__(self) -> None:
        require_identifier(self.request_id, "request_id")
        require_aware(self.evaluated_at, "evaluated_at")
        if not self.checks:
            raise DomainValidationError("a risk decision must record at least one check")
        if self.approved != all(c.passed for c in self.checks):
            raise DomainValidationError("approved flag is inconsistent with check results")

    @property
    def failed_checks(self) -> tuple[RiskCheckResult, ...]:
        return tuple(c for c in self.checks if not c.passed)

    @property
    def reasons(self) -> tuple[str, ...]:
        """Failure reasons when rejected; every check's message when approved."""
        source = self.failed_checks if not self.approved else self.checks
        return tuple(f"{c.name}: {c.message}" for c in source)


@dataclass(frozen=True)
class TradeRecord:
    """A completed round trip (position opened and returned to flat)."""

    trade_id: str
    strategy_id: str
    instrument: Instrument
    direction: Side
    quantity: int
    entry_price: Decimal
    exit_price: Decimal
    entry_time: datetime
    exit_time: datetime
    gross_pnl: Decimal
    charges: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        require_identifier(self.trade_id, "trade_id")
        require_identifier(self.strategy_id, "strategy_id")
        require_enum_like(self.instrument, Instrument, "instrument")
        require_enum(self.direction, Side, "direction")
        require_positive_int(self.quantity, "quantity")
        _set(self, "entry_price", require_positive_decimal(self.entry_price, "entry_price"))
        _set(self, "exit_price", require_positive_decimal(self.exit_price, "exit_price"))
        require_aware(self.entry_time, "entry_time")
        require_aware(self.exit_time, "exit_time")
        if self.exit_time < self.entry_time:
            raise DomainValidationError("exit_time precedes entry_time")
        _set(self, "gross_pnl", to_decimal(self.gross_pnl, "gross_pnl"))
        _set(self, "charges", require_non_negative_decimal(self.charges, "charges"))

    @property
    def net_pnl(self) -> Decimal:
        return self.gross_pnl - self.charges


@dataclass(frozen=True)
class TradingSession:
    """One exchange trading day with our own (stricter) intraday windows.

    ``is_trading_day`` must come from an exchange holiday calendar; M1 has no
    calendar, so the caller supplies it explicitly.
    """

    session_date: date
    market_open: datetime
    entry_cutoff: datetime
    square_off_time: datetime
    market_close: datetime
    is_trading_day: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.session_date, date) or isinstance(self.session_date, datetime):
            raise DomainValidationError("session_date must be a date")
        for name in ("market_open", "entry_cutoff", "square_off_time", "market_close"):
            ts = require_aware(getattr(self, name), name)
            if ts.astimezone(IST).date() != self.session_date:
                raise DomainValidationError(f"{name} is not on session_date {self.session_date}")
        if not (self.market_open < self.entry_cutoff <= self.square_off_time < self.market_close):
            raise DomainValidationError(
                "require market_open < entry_cutoff <= square_off_time < market_close"
            )
        if not isinstance(self.is_trading_day, bool):
            raise DomainValidationError("is_trading_day must be bool")

    @classmethod
    def nse_equity(
        cls,
        session_date: date,
        *,
        entry_cutoff: time = time(14, 45),
        square_off: time = time(15, 10),
        is_trading_day: bool = True,
    ) -> "TradingSession":
        """NSE cash market hours 09:15-15:30 IST with configurable cutoffs."""

        def at(t: time) -> datetime:
            return datetime.combine(session_date, t, tzinfo=IST)

        return cls(
            session_date=session_date,
            market_open=at(time(9, 15)),
            entry_cutoff=at(entry_cutoff),
            square_off_time=at(square_off),
            market_close=at(time(15, 30)),
            is_trading_day=is_trading_day,
        )

    def is_market_open(self, at: datetime) -> bool:
        require_aware(at, "at")
        return self.is_trading_day and self.market_open <= at < self.market_close

    def entries_allowed(self, at: datetime) -> bool:
        require_aware(at, "at")
        return self.is_trading_day and self.market_open <= at < self.entry_cutoff

    def exits_allowed(self, at: datetime) -> bool:
        return self.is_market_open(at)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def require_enum_like(value: object, expected: type, field_name: str) -> None:
    if not isinstance(value, expected):
        raise DomainValidationError(
            f"{field_name}: must be {expected.__name__}, got {type(value).__name__}"
        )


def _check_stop_side(side: Side, reference: Decimal, stop: Decimal) -> None:
    if side is Side.BUY and stop >= reference:
        raise DomainValidationError("BUY stop_loss_price must be below reference_price")
    if side is Side.SELL and stop <= reference:
        raise DomainValidationError("SELL stop_loss_price must be above reference_price")


__all__ = [
    "AccountBalance",
    "Candle",
    "Instrument",
    "MarketTick",
    "OrderFill",
    "OrderRequest",
    "Position",
    "RiskCheckResult",
    "RiskDecision",
    "TradeRecord",
    "TradingSession",
    "TradingSignal",
]
