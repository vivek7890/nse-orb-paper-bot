"""Shared test factories and in-memory fakes. Test-only; never used by src/."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Optional, Sequence

from trading_bot.brokers.interfaces import (
    BrokerEnvironment,
    BrokerOrderReport,
    OrderExecutor,
    SubmissionOutcome,
    SubmissionResult,
)
from trading_bot.domain import (
    IST,
    AccountBalance,
    Exchange,
    Instrument,
    MarketTick,
    OrderFill,
    OrderRequest,
    OrderType,
    ProductType,
    Segment,
    Side,
    SignalIntent,
    TradingSession,
)
from trading_bot.domain.models import Position

D = Decimal
SESSION_DATE = date(2026, 11, 18)
NOW = datetime(2026, 11, 18, 10, 30, tzinfo=IST)

RELIANCE = Instrument("RELIANCE", Exchange.NSE, Segment.CASH_EQUITY)
TCS = Instrument("TCS", Exchange.NSE, Segment.CASH_EQUITY)
NIFTY_FUT = Instrument("NIFTY", Exchange.NSE, Segment.FUTURES, lot_size=75)


def session() -> TradingSession:
    return TradingSession.nse_equity(SESSION_DATE)


def tick(instrument: Instrument = RELIANCE, price: str = "1000", at: datetime = NOW, age: timedelta = timedelta(seconds=1)) -> MarketTick:
    ts = at - age
    return MarketTick(instrument, D(price), ts, ts)


def account(cash: str = "100000", equity: str = "100000", sod: str = "100000", at: datetime = NOW) -> AccountBalance:
    return AccountBalance(D(cash), D(equity), D(sod), at - timedelta(seconds=5))


def entry_request(
    request_id: str = "REQ-1",
    *,
    instrument: Instrument = RELIANCE,
    side: Side = Side.BUY,
    quantity: int = 10,
    stop: Optional[str] = "990",
    order_type: OrderType = OrderType.MARKET,
    limit: Optional[str] = None,
    product: ProductType = ProductType.INTRADAY,
    intent: SignalIntent = SignalIntent.ENTRY,
) -> OrderRequest:
    return OrderRequest(
        request_id=request_id,
        strategy_id="test",
        instrument=instrument,
        side=side,
        intent=intent,
        quantity=quantity,
        order_type=order_type,
        product=product,
        created_at=NOW,
        limit_price=D(limit) if limit else None,
        stop_loss_price=D(stop) if stop else None,
    )


def exit_request(request_id: str = "REQ-X", quantity: int = 10, side: Side = Side.SELL) -> OrderRequest:
    return entry_request(request_id, side=side, quantity=quantity, stop=None, intent=SignalIntent.EXIT)


def fill(order_id: str, fill_id: str, qty: int, price: str = "1000", at: datetime = NOW, broker_id: Optional[str] = None) -> OrderFill:
    return OrderFill(fill_id, order_id, qty, D(price), at, broker_order_id=broker_id)


def long_position(qty: int = 10, avg: str = "1000", instrument: Instrument = RELIANCE) -> Position:
    return Position(instrument, qty, D(avg))


class FakeExecutor(OrderExecutor):
    """Simulated executor. Records every call; never touches a network."""

    def __init__(self, behaviour: str = "accept", environment: BrokerEnvironment = BrokerEnvironment.SIMULATED) -> None:
        self.behaviour = behaviour
        self._env = environment
        self.submissions: list[tuple[str, OrderRequest]] = []
        self.cancels: list[tuple[str, str]] = []

    @property
    def environment(self) -> BrokerEnvironment:
        return self._env

    def submit_order(self, order_id: str, request: OrderRequest) -> SubmissionResult:
        self.submissions.append((order_id, request))
        if self.behaviour == "accept":
            return SubmissionResult(SubmissionOutcome.ACCEPTED, f"B{len(self.submissions):04d}")
        if self.behaviour == "reject":
            return SubmissionResult(SubmissionOutcome.REJECTED, None, "insufficient funds")
        if self.behaviour == "ambiguous":
            return SubmissionResult(SubmissionOutcome.AMBIGUOUS, None, "gateway 504")
        if self.behaviour == "raise":
            raise TimeoutError("simulated timeout")
        if self.behaviour == "garbage":
            return {"status": "ok"}  # type: ignore[return-value]
        raise AssertionError(self.behaviour)

    def cancel_order(self, order_id: str, broker_order_id: str) -> SubmissionResult:
        self.cancels.append((order_id, broker_order_id))
        return SubmissionResult(SubmissionOutcome.ACCEPTED, broker_order_id)

    def get_order_report(self, broker_order_id: str) -> Optional[BrokerOrderReport]:
        return None

    def list_order_reports(self) -> Sequence[BrokerOrderReport]:
        return ()
