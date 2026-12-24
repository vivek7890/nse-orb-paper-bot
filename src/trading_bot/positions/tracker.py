"""Internal position book and broker reconciliation.

Our own fills are the primary record; the broker's position report is used
to *verify* it. Any disagreement marks the book MISMATCH, which the risk
engine treats as "reconciliation incomplete" and blocks trading.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Iterable, Mapping, Optional

from ..domain.enums import Side
from ..domain.models import Instrument, OrderFill, Position, TradeRecord


class ReconciliationStatus(Enum):
    UNRECONCILED = "UNRECONCILED"
    RECONCILED = "RECONCILED"
    MISMATCH = "MISMATCH"


@dataclass(frozen=True)
class ReconciliationReport:
    status: ReconciliationStatus
    mismatches: tuple[str, ...]
    checked_at: datetime


@dataclass
class _OpenTrade:
    direction: Side
    entry_time: datetime
    strategy_id: str
    entry_qty: int = 0
    entry_notional: Decimal = Decimal("0")
    exit_qty: int = 0
    exit_notional: Decimal = Decimal("0")
    charges: Decimal = Decimal("0")
    gross_pnl: Decimal = Decimal("0")


@dataclass
class _Book:
    instrument: Instrument
    quantity: int = 0
    average_price: Decimal = Decimal("0")
    realized_pnl: Decimal = Decimal("0")
    trade: Optional[_OpenTrade] = None
    seen_fills: set[str] = field(default_factory=set)


class PositionTracker:
    def __init__(self) -> None:
        self._books: dict[str, _Book] = {}
        self._status = ReconciliationStatus.UNRECONCILED
        self._status_reason = "not yet reconciled with broker"
        self._trade_seq = itertools.count(1)
        self._trades: list[TradeRecord] = []
        self._charges_today = Decimal("0")

    # --------------------------------------------------------------- queries
    @property
    def reconciliation_status(self) -> ReconciliationStatus:
        return self._status

    @property
    def reconciliation_reason(self) -> str:
        return self._status_reason

    @property
    def is_reconciled(self) -> bool:
        return self._status is ReconciliationStatus.RECONCILED

    def position(self, instrument: Instrument) -> Position:
        b = self._books.get(instrument.instrument_id)
        if b is None:
            return Position(instrument, 0, Decimal("0"))
        return Position(b.instrument, b.quantity, b.average_price, realized_pnl=b.realized_pnl)

    def positions(self) -> dict[str, Position]:
        return {k: self.position(b.instrument) for k, b in self._books.items()}

    def realized_pnl(self) -> Decimal:
        """Realized P&L net of charges."""
        return sum((b.realized_pnl for b in self._books.values()), Decimal("0")) - self._charges_today

    def unrealized_pnl(self, marks: Mapping[str, Decimal]) -> Decimal:
        """Mark-to-market P&L. A missing mark for an open position raises KeyError."""
        total = Decimal("0")
        for key, b in self._books.items():
            if b.quantity:
                total += (marks[key] - b.average_price) * b.quantity
        return total

    def trades(self) -> tuple[TradeRecord, ...]:
        return tuple(self._trades)

    # ------------------------------------------------------------- mutation
    def apply_fill(self, instrument: Instrument, side: Side, fill: OrderFill, strategy_id: str) -> Optional[TradeRecord]:
        """Apply one execution; returns a TradeRecord when a position goes flat."""
        b = self._books.setdefault(instrument.instrument_id, _Book(instrument))
        if fill.fill_id in b.seen_fills:
            return None
        b.seen_fills.add(fill.fill_id)
        self._charges_today += fill.charges

        signed = side.sign * fill.quantity
        completed: Optional[TradeRecord] = None
        if b.trade is None:
            b.trade = _OpenTrade(direction=side, entry_time=fill.timestamp, strategy_id=strategy_id)
        b.trade.charges += fill.charges

        if b.quantity == 0 or (b.quantity > 0) == (signed > 0):
            new_qty = b.quantity + signed
            b.average_price = (abs(b.quantity) * b.average_price + fill.quantity * fill.price) / abs(new_qty)
            b.quantity = new_qty
            b.trade.entry_qty += fill.quantity
            b.trade.entry_notional += fill.quantity * fill.price
            return None

        closing = min(fill.quantity, abs(b.quantity))
        direction = 1 if b.quantity > 0 else -1
        pnl = (fill.price - b.average_price) * closing * direction
        b.realized_pnl += pnl
        b.trade.gross_pnl += pnl
        b.trade.exit_qty += closing
        b.trade.exit_notional += closing * fill.price
        b.quantity += direction * -closing
        if b.quantity == 0:
            completed = self._close_trade(b, fill.timestamp)
            b.average_price = Decimal("0")
        leftover = fill.quantity - closing
        if leftover:  # position flipped through zero
            b.quantity = side.sign * leftover
            b.average_price = fill.price
            b.trade = _OpenTrade(direction=side, entry_time=fill.timestamp, strategy_id=strategy_id,
                                 entry_qty=leftover, entry_notional=leftover * fill.price)
        return completed

    def _close_trade(self, b: _Book, at: datetime) -> TradeRecord:
        t = b.trade
        assert t is not None
        record = TradeRecord(
            trade_id=f"TRD-{next(self._trade_seq):06d}",
            strategy_id=t.strategy_id,
            instrument=b.instrument,
            direction=t.direction,
            quantity=t.exit_qty,
            entry_price=t.entry_notional / t.entry_qty,
            exit_price=t.exit_notional / t.exit_qty,
            entry_time=t.entry_time,
            exit_time=at,
            gross_pnl=t.gross_pnl,
            charges=t.charges,
        )
        self._trades.append(record)
        b.trade = None
        return record

    def mark_unreconciled(self, reason: str) -> None:
        """Invalidate reconciliation, e.g. after an ambiguous order outcome."""
        self._status = ReconciliationStatus.UNRECONCILED
        self._status_reason = reason

    def reconcile(self, broker_positions: Iterable[Position], at: datetime) -> ReconciliationReport:
        """Compare the internal book against the broker's report (quantities only)."""
        broker = {}
        for p in broker_positions:
            key = p.instrument.instrument_id
            if key in broker:
                self._status = ReconciliationStatus.MISMATCH
                self._status_reason = f"broker reported {key} twice"
                return ReconciliationReport(self._status, (self._status_reason,), at)
            broker[key] = p.quantity
        internal = {k: b.quantity for k, b in self._books.items()}
        mismatches = []
        for key in sorted(set(internal) | set(broker)):
            ours, theirs = internal.get(key, 0), broker.get(key, 0)
            if ours != theirs:
                mismatches.append(f"{key}: internal {ours} != broker {theirs}")
        if mismatches:
            self._status = ReconciliationStatus.MISMATCH
            self._status_reason = "; ".join(mismatches)
        else:
            self._status = ReconciliationStatus.RECONCILED
            self._status_reason = "internal book matches broker"
        return ReconciliationReport(self._status, tuple(mismatches), at)
