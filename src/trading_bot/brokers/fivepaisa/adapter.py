"""FivePaisaAdapter: direct 5paisa adapter for NSE cash-equity intraday (MIS) orders.

    broker = FivePaisaAdapter.from_env(env, resolved_instruments)
    with broker:                      # login: client code + TOTP + PIN -> access token
        broker.place_order(order_id, request)
        broker.get_order_status(broker_order_id)
        broker.cancel_order(order_id, broker_order_id)
        broker.order_book()           # all of today's orders
        broker.position_book()        # net positions

Implements the same broker interfaces as AngelOneAdapter (``brokers/interfaces.py``):
OrderExecutor and PositionProvider. Select it with ``"broker": "fivepaisa"``.

**It declares ``BrokerEnvironment.LIVE`` and therefore cannot be used yet.**
``ExecutionService`` refuses any non-SIMULATED executor and settings refuse
``mode: "live"``. Paper mode (the default) never sends orders to any broker.

Scope: NSE (``Exchange "N"``), cash segment (``ExchangeType "C"``), intraday
only (``IsIntraday: true``, i.e. MIS). MARKET, LIMIT and STOP_LIMIT orders.
Anything else is refused locally, before any network call.

Rules (same as AngelOneAdapter):
* ``submit_order`` sends exactly once, never re-logs-in and repeats.
* Transport errors, 5xx, unreadable replies, a success reply without a
  broker order id, and failure replies that read like a timeout are
  AMBIGUOUS -> the order becomes UNKNOWN, which blocks trading until an
  operator resolves it. Nothing here resolves UNKNOWN orders.
* Our order id is sent as ``RemoteOrderID`` and read back from the order
  book, so an UNKNOWN order can be matched by hand.
* Unknown order-status strings map to UNKNOWN; malformed position rows raise
  (a partial list must never look like "flat").

Unverified until seen on a live account (run ``python -m trading_bot check``):
* ScripCode: we send the NSE token from the instrument master (the py5paisa
  README uses ITC = 1660, which is ITC's NSE token).
* Response fields: place-order ``Status``/``BrokerOrderID``/``ExchOrderID``;
  order book ``BrokerOrderId``/``ExchOrderID``/``OrderStatus``/``TradedQty``/
  ``AveragePrice``/``RemoteOrderID``; positions ``NetQty``/``BuyAvgRate``/
  ``SellAvgRate``/``OrderFor``/``ScripCode``.
* ``OrderStatus`` strings in ``FIVEPAISA_STATUS``.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Optional, Sequence

from ...domain.enums import Exchange, OrderType, ProductType, Segment, Side
from ...domain.errors import DomainValidationError
from ...domain.models import OrderRequest, Position
from ...domain.order import OrderStatus
from ..interfaces import (
    BrokerEnvironment,
    BrokerOrderReport,
    OrderExecutor,
    PositionProvider,
    SubmissionOutcome,
    SubmissionResult,
)
from ..smartapi.instruments import ResolvedInstrument
from .client import FivePaisaClient, FivePaisaCredentials, FivePaisaError

log = logging.getLogger(__name__)

_TAG_RE = re.compile(r"[A-Za-z0-9\-]{1,20}")
_MAYBE_ACTED = re.compile(r"time ?out|timed out|try again|technical|unable to process|server error", re.I)

#: 5paisa ``OrderStatus`` strings (lower-cased). Anything else -> UNKNOWN.
FIVEPAISA_STATUS = {
    "fully executed": OrderStatus.FILLED,
    "executed": OrderStatus.FILLED,
    "partially executed": OrderStatus.PARTIALLY_FILLED,
    "pending": OrderStatus.ACKNOWLEDGED,
    "modified": OrderStatus.ACKNOWLEDGED,
    "placed": OrderStatus.SUBMITTED,
    "xmitted": OrderStatus.SUBMITTED,
    "cancelled": OrderStatus.CANCELLED,
    "rejected": OrderStatus.REJECTED,
    "rejected by 5p": OrderStatus.REJECTED,
    "rejected by exch": OrderStatus.REJECTED,
    "rejected by exchange": OrderStatus.REJECTED,
}
_SIDE = {Side.BUY: "B", Side.SELL: "S"}
_ORDER_FOR = {"I": ProductType.INTRADAY, "D": ProductType.DELIVERY}


def fivepaisa_status(raw: object, traded_quantity: int = 0) -> OrderStatus:
    status = FIVEPAISA_STATUS.get(str(raw or "").strip().lower(), OrderStatus.UNKNOWN)
    if status is OrderStatus.ACKNOWLEDGED and traded_quantity > 0:
        return OrderStatus.PARTIALLY_FILLED
    return status


def _dec(v: Any) -> Optional[Decimal]:
    if v is None or isinstance(v, bool) or v == "":
        return None
    try:
        d = Decimal(str(v))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _int(v: Any) -> Optional[int]:
    d = _dec(v)
    return int(d) if d is not None and d == d.to_integral_value() else None


def _wire_price(p: Optional[Decimal]) -> float:
    """5paisa takes JSON numbers. Refuse any price a float can't carry exactly."""
    if p is None:
        return 0
    f = float(p)
    if Decimal(repr(f)) != p:
        raise DomainValidationError(f"price {p} cannot be sent exactly")
    return f


def _id(v: Any) -> str:
    """Broker/exchange ids arrive as numbers or strings; "0" means "not assigned yet"."""
    s = str(v).strip() if v is not None and not isinstance(v, bool) else ""
    return "" if s in ("", "0") else s


class FivePaisaAdapter(OrderExecutor, PositionProvider):
    name = "fivepaisa"

    def __init__(self, client: FivePaisaClient, instruments: Sequence[ResolvedInstrument]) -> None:
        self._client = client
        self._by_id = {r.instrument.instrument_id: r for r in instruments}
        self._by_code = {r.token: r.instrument for r in instruments}
        self._tags: set[str] = set()
        self._exch_ids: dict[str, str] = {}      # broker order id -> exchange order id (needed to cancel)
        self.unmanaged_positions: list[dict] = []

    @classmethod
    def from_env(cls, env: Mapping[str, str], instruments: Sequence[ResolvedInstrument],
                 **client_kwargs: Any) -> "FivePaisaAdapter":
        """FIVEPAISA_USER_KEY, _ENCRYPTION_KEY, _USER_ID, _CLIENT_CODE, _PIN, _TOTP_SECRET. Does not log in."""
        return cls(FivePaisaClient(FivePaisaCredentials.from_env(env), **client_kwargs), instruments)

    def __repr__(self) -> str:
        return f"FivePaisaAdapter(instruments={len(self._by_id)}, logged_in={self.is_logged_in})"

    @property
    def environment(self) -> BrokerEnvironment:
        return BrokerEnvironment.LIVE

    # ----------------------------------------------------------------- session
    @property
    def is_logged_in(self) -> bool:
        return self._client.is_logged_in

    def login(self) -> None:
        """Client code + current TOTP + PIN, then access token. Raises FivePaisaError."""
        self._client.login()

    def logout(self) -> None:
        self._client.logout()

    def __enter__(self) -> "FivePaisaAdapter":
        self.login()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.logout()

    def health_check(self) -> bool:
        """True when logged in and the order book can be read. Never raises."""
        if not self.is_logged_in:
            return False
        try:
            self.list_order_reports()
        except Exception:  # noqa: BLE001
            return False
        return True

    # ------------------------------------------------------------------ orders
    def order_body(self, order_id: str, request: OrderRequest) -> dict[str, Any]:
        """PlaceOrderRequest fields for ``request``. Raises DomainValidationError if it can't be expressed."""
        inst = request.instrument
        resolved = self._by_id.get(inst.instrument_id)
        if resolved is None or not resolved.token.isdigit():
            raise DomainValidationError(f"{inst.symbol}: no 5paisa scrip code known")
        if inst.exchange is not Exchange.NSE or inst.segment is not Segment.CASH_EQUITY:
            raise DomainValidationError(f"{inst.symbol}: only NSE cash equity is supported")
        if request.product is not ProductType.INTRADAY:
            raise DomainValidationError(f"{request.product.value}: only intraday (MIS) orders are supported")
        if not _TAG_RE.fullmatch(order_id):
            raise DomainValidationError(f"order id {order_id!r} cannot be used as RemoteOrderID (max 20 [A-Za-z0-9-])")
        if order_id in self._tags:
            raise DomainValidationError(f"RemoteOrderID {order_id!r} already used this session")
        if request.order_type is OrderType.MARKET:
            price, trigger = 0, 0
        elif request.order_type is OrderType.LIMIT:
            price, trigger = _wire_price(request.limit_price), 0
        elif request.order_type is OrderType.STOP_LIMIT:
            price, trigger = _wire_price(request.limit_price), _wire_price(request.trigger_price)
        else:
            raise DomainValidationError(f"{request.order_type.value} orders are not supported for 5paisa")
        return {
            "Exchange": "N",
            "ExchangeType": "C",
            "ScripCode": int(resolved.token),
            "OrderType": _SIDE[request.side],
            "Qty": request.quantity,
            "Price": price,
            "StopLossPrice": trigger,
            "DisQty": 0,
            "IsIntraday": True,
            "iOrderValidity": 0,
            "AHPlaced": "N",
            "RemoteOrderID": order_id,
        }

    def submit_order(self, order_id: str, request: OrderRequest) -> SubmissionResult:
        try:
            body = self.order_body(order_id, request)
        except DomainValidationError as exc:
            return SubmissionResult(SubmissionOutcome.REJECTED, message=f"not sent: {exc}")
        self._tags.add(order_id)
        try:
            reply = self._client.place_order(body)
        except FivePaisaError as exc:
            outcome = SubmissionOutcome.AMBIGUOUS if exc.outcome_unknown else SubmissionOutcome.REJECTED
            log.warning("5paisa place %s %s: %s", order_id, outcome.value, exc)
            return SubmissionResult(outcome, message=str(exc))
        message = str(reply.get("Message") or "")
        broker_id = _id(reply.get("BrokerOrderID"))
        status = reply.get("Status")
        if status == 0 and broker_id:
            exch = _id(reply.get("ExchOrderID"))
            if exch:
                self._exch_ids[broker_id] = exch
            return SubmissionResult(SubmissionOutcome.ACCEPTED, broker_order_id=broker_id, message=message)
        if status == 0 or status is None or _MAYBE_ACTED.search(message):
            log.warning("5paisa place %s AMBIGUOUS: status=%r %s", order_id, status, message[:200])
            return SubmissionResult(SubmissionOutcome.AMBIGUOUS, message=f"unclear reply: {message or status!r}")
        return SubmissionResult(SubmissionOutcome.REJECTED, message=f"5paisa: {message or f'status {status}'}"
                                f" (RMS {reply.get('RMSResponseCode')})")

    # Names used in the briefs.
    place_order = submit_order

    def cancel_order(self, order_id: str, broker_order_id: str) -> SubmissionResult:
        exch = self._exch_ids.get(broker_order_id)
        if not exch:
            try:
                self.list_order_reports()  # refreshes the exchange-id map
            except FivePaisaError as exc:
                return SubmissionResult(SubmissionOutcome.REJECTED, message=f"not sent: order book unreadable: {exc}")
            exch = self._exch_ids.get(broker_order_id)
        if not exch:
            return SubmissionResult(SubmissionOutcome.REJECTED,
                                    message="not sent: no exchange order id yet (5paisa cancels by ExchOrderID)")
        try:
            reply = self._client.cancel_order(exch)
        except FivePaisaError as exc:
            outcome = SubmissionOutcome.AMBIGUOUS if exc.outcome_unknown else SubmissionOutcome.REJECTED
            return SubmissionResult(outcome, message=str(exc))
        message = str(reply.get("Message") or "")
        if reply.get("Status") == 0:
            return SubmissionResult(SubmissionOutcome.ACCEPTED, broker_order_id=broker_order_id,
                                    message="cancel request accepted; confirm via order status")
        outcome = SubmissionOutcome.AMBIGUOUS if _MAYBE_ACTED.search(message) else SubmissionOutcome.REJECTED
        return SubmissionResult(outcome, message=f"5paisa: {message or reply.get('Status')!r}")

    def list_order_reports(self) -> Sequence[BrokerOrderReport]:
        reports = []
        for row in self._client.order_book():
            r = self._parse_order(row)
            if r is None:
                log.warning("dropped unparseable 5paisa order-book row")
                continue
            reports.append(r)
        return reports

    def _parse_order(self, row: Any) -> Optional[BrokerOrderReport]:
        if not isinstance(row, dict):
            return None
        broker_id = _id(row.get("BrokerOrderId") or row.get("BrokerOrderID"))
        if not broker_id:
            return None
        exch = _id(row.get("ExchOrderID"))
        if exch:
            self._exch_ids[broker_id] = exch
        traded = _int(row.get("TradedQty")) or 0
        avg = _dec(row.get("AveragePrice"))
        tag = str(row.get("RemoteOrderID") or "").strip() or None
        return BrokerOrderReport(
            broker_order_id=broker_id,
            status=fivepaisa_status(row.get("OrderStatus"), traded),
            filled_quantity=max(0, traded),
            average_price=avg if avg is not None and avg > 0 else None,
            message=str(row.get("Reason") or row.get("OrderStatus") or ""),
            client_reference=tag,
        )

    def get_order_report(self, broker_order_id: str) -> Optional[BrokerOrderReport]:
        return next((r for r in self.list_order_reports() if r.broker_order_id == broker_order_id), None)

    # Names used in the briefs.
    get_order_status = get_order_report
    order_book = list_order_reports

    # --------------------------------------------------------------- positions
    def get_positions(self) -> Sequence[Position]:
        """Net positions for configured instruments; others go to ``unmanaged_positions``. Raises on bad rows."""
        out: list[Position] = []
        unmanaged: list[dict] = []
        for row in self._client.positions():
            if not isinstance(row, dict):
                raise FivePaisaError("positions: malformed row")
            qty = _int(row.get("NetQty"))
            if qty is None:
                raise FivePaisaError(f"positions: bad NetQty for scrip {row.get('ScripCode')!r}")
            inst = self._by_code.get(str(row.get("ScripCode") or ""))
            if inst is None or row.get("Exch") != "N" or row.get("ExchType") != "C":
                if qty:
                    unmanaged.append({"symbol": row.get("ScripName"), "netqty": qty})
                continue
            product = _ORDER_FOR.get(str(row.get("OrderFor") or ""))
            if product is None:
                raise FivePaisaError(f"positions: unknown OrderFor {row.get('OrderFor')!r}")
            if qty == 0:
                avg = Decimal("0")
            else:
                avg = _dec(row.get("BuyAvgRate" if qty > 0 else "SellAvgRate")) or _dec(row.get("AvgRate"))
                if avg is None or avg <= 0:
                    raise FivePaisaError(f"positions: no average price for {inst.symbol}")
            out.append(Position(inst, qty, avg, product))
        self.unmanaged_positions = unmanaged
        if unmanaged:
            log.warning("open 5paisa positions in instruments this bot does not manage: %s", unmanaged)
        return out

    # Name used in the briefs.
    position_book = get_positions


__all__ = ["FivePaisaAdapter", "FIVEPAISA_STATUS", "fivepaisa_status"]
