"""Paper-trading executor: simulated fills against the live quote.

``PaperExecutor`` declares ``BrokerEnvironment.SIMULATED`` and never contacts
a broker. It behaves like a broker from the pipeline's point of view: it
accepts or rejects a submission, assigns a broker order id, produces fills
(collected with ``pop_fills``) and keeps its own position book, which the
runner reconciles against our ``PositionTracker`` every cycle.

Fill model (MARKET orders only, which is all ``ExecutionService`` creates):
* BUY at best ask (or LTP if no depth) + ``slippage_bps``, rounded UP to tick.
* SELL at best bid (or LTP) - ``slippage_bps``, rounded DOWN to tick.
* Rejected if there is no tick for the instrument or it is older than
  ``max_quote_age``. Fills are whole-quantity and immediate.

``ChargeModel`` approximates Indian intraday equity charges. The default
rates are approximations (verify against Angel One's current tariff) and are
configurable.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Callable, Optional, Sequence

from ..brokers.interfaces import (
    BrokerEnvironment,
    BrokerOrderReport,
    OrderExecutor,
    SubmissionOutcome,
    SubmissionResult,
)
from ..domain.clock import Clock
from ..domain.enums import OrderType, Side
from ..domain.models import Instrument, MarketTick, OrderFill, OrderRequest, Position
from ..domain.order import OrderStatus

_PAISE = Decimal("0.01")


@dataclass(frozen=True)
class ChargeModel:
    """Per-order charges for NSE intraday equity. Fractions of turnover unless noted."""

    brokerage_flat: Decimal = Decimal("20")          # Rs per executed order, cap
    brokerage_pct: Decimal = Decimal("0.001")        # whichever is lower
    stt_sell_pct: Decimal = Decimal("0.00025")       # intraday STT, sell side
    exchange_txn_pct: Decimal = Decimal("0.0000297")  # NSE transaction charge
    sebi_pct: Decimal = Decimal("0.000001")          # Rs 10 per crore
    stamp_buy_pct: Decimal = Decimal("0.00003")      # buy side
    gst_pct: Decimal = Decimal("0.18")               # on brokerage + txn + SEBI

    def charges(self, side: Side, quantity: int, price: Decimal) -> Decimal:
        turnover = price * quantity
        brokerage = min(self.brokerage_flat, turnover * self.brokerage_pct)
        txn = turnover * self.exchange_txn_pct
        sebi = turnover * self.sebi_pct
        stt = turnover * self.stt_sell_pct if side is Side.SELL else Decimal("0")
        stamp = turnover * self.stamp_buy_pct if side is Side.BUY else Decimal("0")
        gst = (brokerage + txn + sebi) * self.gst_pct
        return (brokerage + txn + sebi + stt + stamp + gst).quantize(_PAISE, ROUND_HALF_UP)


def round_to_tick(price: Decimal, tick: Decimal, *, up: bool) -> Decimal:
    steps = (price / tick).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)
    return (steps * tick).quantize(tick)


@dataclass
class _PaperOrder:
    broker_order_id: str
    order_id: str
    request: OrderRequest
    status: OrderStatus
    filled: int = 0
    avg_price: Optional[Decimal] = None
    message: str = ""


class PaperExecutor(OrderExecutor):
    def __init__(
        self,
        *,
        clock: Clock,
        latest_tick: Callable[[Instrument], Optional[MarketTick]],
        charges: ChargeModel = ChargeModel(),
        slippage_bps: Decimal = Decimal("5"),
        max_quote_age: timedelta = timedelta(seconds=5),
    ) -> None:
        self._clock = clock
        self._latest = latest_tick
        self._charges = charges
        self._slip = slippage_bps / Decimal("10000")
        self._max_age = max_quote_age
        self._ids = itertools.count(1)
        self._orders: dict[str, _PaperOrder] = {}
        self._pending: list[OrderFill] = []
        self._book: dict[str, tuple[Instrument, int, Decimal]] = {}
        self._allow_short = False

    def allow_short(self, on: bool = True) -> None:
        """Let the paper book go short. Off by default; the risk engine is the real gate."""
        self._allow_short = bool(on)

    @property
    def environment(self) -> BrokerEnvironment:
        return BrokerEnvironment.SIMULATED

    # --------------------------------------------------------------- orders
    def submit_order(self, order_id: str, request: OrderRequest) -> SubmissionResult:
        n = next(self._ids)
        bid = f"PAPER-{n:06d}"
        reject = self._reject_reason(request)
        if reject:
            self._orders[bid] = _PaperOrder(bid, order_id, request, OrderStatus.REJECTED, message=reject)
            return SubmissionResult(SubmissionOutcome.REJECTED, bid, reject)

        tick = self._latest(request.instrument)
        assert tick is not None
        inst = request.instrument
        if request.side is Side.BUY:
            base = tick.ask or tick.last_price
            price = round_to_tick(base * (1 + self._slip), inst.tick_size, up=True)
        else:
            base = tick.bid or tick.last_price
            price = round_to_tick(base * (1 - self._slip), inst.tick_size, up=False)
        now = self._clock.now()
        fill = OrderFill(
            fill_id=f"PF-{n:06d}", order_id=order_id, quantity=request.quantity, price=price,
            timestamp=now, broker_order_id=bid,
            charges=self._charges.charges(request.side, request.quantity, price),
        )
        self._orders[bid] = _PaperOrder(bid, order_id, request, OrderStatus.FILLED, request.quantity, price, "paper fill")
        self._pending.append(fill)
        self._apply_to_book(inst, request.side, request.quantity, price)
        return SubmissionResult(SubmissionOutcome.ACCEPTED, bid, "paper order accepted")

    def _reject_reason(self, request: OrderRequest) -> str:
        if request.order_type is not OrderType.MARKET:
            return f"paper executor supports MARKET orders only, got {request.order_type.value}"
        tick = self._latest(request.instrument)
        if tick is None:
            return "no quote available for paper fill"
        age = self._clock.now() - tick.exchange_timestamp
        if age > self._max_age:
            return f"quote is {age.total_seconds():.1f}s old; cannot simulate fill"
        if request.side is Side.SELL:
            held = self._book.get(request.instrument.instrument_id, (request.instrument, 0, Decimal(0)))[1]
            if request.quantity > held and not (self._allow_short and held <= 0):
                return f"paper book holds {held}, cannot sell {request.quantity} (no shorting)"
        elif self._allow_short:
            held = self._book.get(request.instrument.instrument_id, (request.instrument, 0, Decimal(0)))[1]
            if held < 0 and request.quantity > -held:
                return f"paper book is short {-held}, cannot buy {request.quantity} (would flip)"
        return ""

    def _apply_to_book(self, inst: Instrument, side: Side, qty: int, price: Decimal) -> None:
        _, held, avg = self._book.get(inst.instrument_id, (inst, 0, Decimal("0")))
        new = held + (qty if side is Side.BUY else -qty)
        if new == 0:
            avg = Decimal("0")
        elif held == 0 or (held > 0) == (new > held):
            avg = (abs(held) * avg + qty * price) / abs(new)
        self._book[inst.instrument_id] = (inst, new, avg)

    def cancel_order(self, order_id: str, broker_order_id: str) -> SubmissionResult:
        o = self._orders.get(broker_order_id)
        msg = "unknown paper order" if o is None else f"paper order already {o.status.value}"
        return SubmissionResult(SubmissionOutcome.REJECTED, broker_order_id, msg)

    def get_order_report(self, broker_order_id: str) -> Optional[BrokerOrderReport]:
        o = self._orders.get(broker_order_id)
        if o is None:
            return None
        return BrokerOrderReport(o.broker_order_id, o.status, o.filled, o.avg_price, o.message, o.order_id)

    def list_order_reports(self) -> Sequence[BrokerOrderReport]:
        return tuple(r for b in self._orders if (r := self.get_order_report(b)) is not None)

    # ------------------------------------------------------- runner helpers
    def pop_fills(self) -> list[OrderFill]:
        fills, self._pending = self._pending, []
        return fills

    def positions(self) -> list[Position]:
        return [Position(inst, q, avg) for inst, q, avg in self._book.values()]
