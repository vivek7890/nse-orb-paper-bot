"""AngelOneAdapter: direct Angel One SmartAPI order adapter (no gateway in between).

    broker = AngelOneAdapter.from_env(env, resolved_instruments)
    with broker:                      # login: client code + PIN + TOTP; logout on exit
        broker.place_order(order_id, request)
        broker.get_order_status(broker_order_id)
        broker.cancel_order(order_id, broker_order_id)
        broker.order_book()           # all of today's orders
        broker.position_book()        # net positions

HTTP is our own stdlib client (``client.py``), not the installed
smartapi-python SDK. Owner decision 2026-12-07, because SDK 1.5.5
``SmartConnect``: contacts api.ipify.org at import and then sends a
hard-coded public IP (106.193.147.98) on every request; writes request
headers, including the JWT, to ./logs/<date>/app.log on network errors; and
its ``placeOrder`` returns None both for a rejection and for a garbled reply,
which would hide the REJECTED / AMBIGUOUS distinction below. The SDK remains
the reference for routes and request fields.

# TODO(ZerodhaAdapter): future adapter for Zerodha Kite Connect, in
#   brokers/zerodha/orders.py, implementing the same OrderExecutor +
#   PositionProvider contract. See brokers/__init__.py for the checklist.
# TODO(UpstoxAdapter): future adapter for Upstox API v2, in
#   brokers/upstox/orders.py, same contract and checklist.

Session management: ``login()`` posts client code, PIN and a fresh 6-digit TOTP
(RFC 6238, generated locally from ``ANGEL_TOTP_SECRET`` by ``totp.py``) to
``loginByPassword`` and keeps the JWT, refresh and feed tokens in memory only.
Read calls (order book, positions) log in again once if the session expired
(at most once a minute); order placement never does (see below). ``logout()``
ends the session; ``with adapter:`` does both. ``ANGEL_PUBLIC_IP`` (optional)
sets the ``X-ClientPublicIP`` header to the static IP registered with Angel.

AngelOneAdapter implements the existing broker interfaces (``brokers/interfaces.py``):
OrderExecutor (submit_order = place order, cancel_order, get_order_report =
order status, list_order_reports = order book) and PositionProvider
(get_positions = position book).

**It declares ``BrokerEnvironment.LIVE`` and therefore cannot be used yet.**
``ExecutionService`` refuses any non-SIMULATED executor, and settings refuse
``mode: "live"``. This adapter exists so that the live path can be built and
tested offline; enabling it is a separate, deliberate step (see
docs/PAPER_TRADING.md, "Before live use").

Rules carried over from ``OrderExecutor``:
* ``submit_order`` sends exactly once. It never re-logs-in and repeats: if
  the session expired the order is REJECTED (the server did not act on it).
* Transport errors, 5xx, unparseable bodies, generic "try again" errors and a
  success reply without an order id are AMBIGUOUS. The service turns that into
  an UNKNOWN order, which blocks trading until reconciled against
  ``list_order_reports`` (our order id is sent as ``ordertag`` for that).

Wire details (routes, verbs, request fields) are from the official SDK,
angel-one/smartapi-python 1.5.5 ``SmartApi/smartConnect.py``. Order-book and
position *response* fields are from Angel's published API docs and have not
been checked against a live account; they are parsed defensively.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Optional, Sequence

from ...domain.enums import Exchange, OrderType, ProductType, Segment
from ...domain.errors import DomainValidationError
from ...domain.models import Instrument, OrderRequest, Position
from ...domain.order import OrderStatus
from ..interfaces import (
    BrokerEnvironment,
    BrokerOrderReport,
    OrderExecutor,
    PositionProvider,
    SubmissionOutcome,
    SubmissionResult,
)
from .client import ROUTES, SmartApiClient, SmartApiCredentials, SmartApiError
from .instruments import ResolvedInstrument

log = logging.getLogger(__name__)

TRADING_ROUTES = {
    **ROUTES,
    "place_order": "/rest/secure/angelbroking/order/v1/placeOrder",
    "cancel_order": "/rest/secure/angelbroking/order/v1/cancelOrder",
    "order_book": "/rest/secure/angelbroking/order/v1/getOrderBook",
    "positions": "/rest/secure/angelbroking/order/v1/getPosition",
}

_PRODUCT = {ProductType.INTRADAY: "INTRADAY", ProductType.DELIVERY: "DELIVERY", ProductType.CARRY_FORWARD: "CARRYFORWARD"}
_PRODUCT_BACK = {v: k for k, v in _PRODUCT.items()}
_ORDER_TYPE = {
    OrderType.MARKET: ("NORMAL", "MARKET"),
    OrderType.LIMIT: ("NORMAL", "LIMIT"),
    OrderType.STOP_LIMIT: ("STOPLOSS", "STOPLOSS_LIMIT"),
    OrderType.STOP_MARKET: ("STOPLOSS", "STOPLOSS_MARKET"),
}
_TAG_RE = re.compile(r"[A-Za-z0-9\-]{1,20}")

#: Angel's raw order ``status`` strings. Anything not listed maps to UNKNOWN:
#: a new or unexpected status is never guessed.
ANGEL_STATUS = {
    "complete": OrderStatus.FILLED,
    "rejected": OrderStatus.REJECTED,
    "cancelled": OrderStatus.CANCELLED,
    "open": OrderStatus.ACKNOWLEDGED,
    "trigger pending": OrderStatus.ACKNOWLEDGED,
    "modified": OrderStatus.ACKNOWLEDGED,
    "validation pending": OrderStatus.SUBMITTED,
    "put order req received": OrderStatus.SUBMITTED,
    "open pending": OrderStatus.SUBMITTED,
    "modify validation pending": OrderStatus.ACKNOWLEDGED,
    "modify pending": OrderStatus.ACKNOWLEDGED,
    "not modified": OrderStatus.ACKNOWLEDGED,
    "after market order req received": OrderStatus.SUBMITTED,
    "cancel pending": OrderStatus.CANCEL_PENDING,
    "not cancelled": OrderStatus.ACKNOWLEDGED,
}


def angel_status(raw: object, filled_quantity: int = 0) -> OrderStatus:
    status = ANGEL_STATUS.get(str(raw or "").strip().lower(), OrderStatus.UNKNOWN)
    if status is OrderStatus.ACKNOWLEDGED and filled_quantity > 0:
        return OrderStatus.PARTIALLY_FILLED
    return status


class SmartApiTradingClient(SmartApiClient):
    """``SmartApiClient`` plus order routes. Order placement is never repeated."""

    _routes = TRADING_ROUTES

    def place_order(self, body: dict[str, Any]) -> Any:
        self._ensure_login()
        return self._call("place_order", body)  # deliberately no re-login + repeat

    def cancel_order(self, variety: str, broker_order_id: str) -> Any:
        self._ensure_login()
        return self._call("cancel_order", {"variety": variety, "orderid": broker_order_id})

    def order_book(self) -> Any:
        return self._call_with_relogin("order_book", None, method="GET")

    def positions(self) -> Any:
        return self._call_with_relogin("positions", None, method="GET")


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


def _price(p: Optional[Decimal]) -> str:
    return "0" if p is None else format(p, "f")


def parse_order_report(item: Any, tag_to_order: dict[str, str]) -> Optional[BrokerOrderReport]:
    if not isinstance(item, dict) or not item.get("orderid"):
        return None
    raw_status = str(item.get("status") or item.get("orderstatus") or "").strip().lower()
    filled = _int(item.get("filledshares")) or 0
    status = angel_status(raw_status, filled)
    avg = _dec(item.get("averageprice"))
    tag = str(item.get("ordertag") or "") or None
    return BrokerOrderReport(
        broker_order_id=str(item["orderid"]),
        status=status,
        filled_quantity=max(0, filled),
        average_price=avg if avg is not None and avg > 0 else None,
        message=str(item.get("text") or raw_status),
        client_reference=tag_to_order.get(tag, tag) if tag else None,
    )


class AngelOneAdapter(OrderExecutor, PositionProvider):
    def __init__(self, client: SmartApiTradingClient, instruments: Sequence[ResolvedInstrument]) -> None:
        self._client = client
        self._by_id = {r.instrument.instrument_id: r for r in instruments}
        self._by_token = {r.token: r.instrument for r in instruments}
        self._variety: dict[str, str] = {}       # broker order id -> variety (needed to cancel)
        self._tags: dict[str, str] = {}          # ordertag -> our order id
        self.unmanaged_positions: list[dict] = []

    @classmethod
    def from_env(cls, env: Mapping[str, str], instruments: Sequence[ResolvedInstrument],
                 **client_kwargs: Any) -> "AngelOneAdapter":
        """Credentials from ANGEL_API_KEY, ANGEL_CLIENT_CODE, ANGEL_PIN, ANGEL_TOTP_SECRET. Does not log in.

        Optional ANGEL_PUBLIC_IP: the static IP registered with Angel, sent as X-ClientPublicIP.
        """
        public_ip = (env.get("ANGEL_PUBLIC_IP") or "").strip()
        if public_ip:
            try:
                ipaddress.ip_address(public_ip)
            except ValueError:
                raise SmartApiError(f"ANGEL_PUBLIC_IP is not an IP address: {public_ip!r}") from None
            client_kwargs.setdefault("public_ip", public_ip)
        return cls(SmartApiTradingClient(SmartApiCredentials.from_env(env), **client_kwargs), instruments)

    name = "angel_one"

    def health_check(self) -> bool:
        """True when logged in and the order book can be read. Never raises."""
        if not self.is_logged_in:
            return False
        try:
            self.list_order_reports()
        except Exception:  # noqa: BLE001
            return False
        return True

    def __repr__(self) -> str:
        return f"AngelOneAdapter(instruments={len(self._by_id)}, logged_in={self.is_logged_in})"

    @property
    def environment(self) -> BrokerEnvironment:
        return BrokerEnvironment.LIVE

    # ----------------------------------------------------------------- session
    @property
    def is_logged_in(self) -> bool:
        return self._client.is_logged_in

    def login(self) -> None:
        """Client code + PIN + current TOTP. Raises SmartApiError (e.g. AB1050 invalid TOTP)."""
        self._client.login()

    def logout(self) -> None:
        """Ends the session. Never raises; a failed logout is logged."""
        self._client.logout()

    def __enter__(self) -> "AngelOneAdapter":
        self.login()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.logout()

    # ------------------------------------------------------------------ orders
    def order_body(self, order_id: str, request: OrderRequest) -> dict[str, Any]:
        """The placeOrder request for ``request``. Raises DomainValidationError if it can't be expressed."""
        inst = request.instrument
        resolved = self._by_id.get(inst.instrument_id)
        if resolved is None:
            raise DomainValidationError(f"{inst.symbol}: no SmartAPI token known")
        if inst.exchange is not Exchange.NSE or inst.segment is not Segment.CASH_EQUITY:
            raise DomainValidationError(f"{inst.symbol}: only NSE cash equity is supported")
        if not _TAG_RE.fullmatch(order_id):
            raise DomainValidationError(f"order id {order_id!r} cannot be used as an Angel ordertag (max 20 [A-Za-z0-9-])")
        if order_id in self._tags:
            raise DomainValidationError(f"ordertag {order_id!r} already used this session")
        variety, ordertype = _ORDER_TYPE[request.order_type]
        return {
            "variety": variety,
            "tradingsymbol": f"{inst.symbol}-EQ",
            "symboltoken": resolved.token,
            "transactiontype": request.side.value,
            "exchange": "NSE",
            "ordertype": ordertype,
            "producttype": _PRODUCT[request.product],
            "duration": "DAY",
            "price": _price(request.limit_price),
            "triggerprice": _price(request.trigger_price),
            "squareoff": "0",
            "stoploss": "0",
            "quantity": str(request.quantity),
            "ordertag": order_id,
        }

    def submit_order(self, order_id: str, request: OrderRequest) -> SubmissionResult:
        try:
            body = self.order_body(order_id, request)
        except DomainValidationError as exc:
            return SubmissionResult(SubmissionOutcome.REJECTED, message=f"not sent: {exc}")
        self._tags[order_id] = order_id
        try:
            data = self._client.place_order(body)
        except SmartApiError as exc:
            outcome = SubmissionOutcome.AMBIGUOUS if exc.outcome_unknown else SubmissionOutcome.REJECTED
            log.warning("placeOrder %s %s: %s", order_id, outcome.value, exc)
            return SubmissionResult(outcome, message=str(exc))
        broker_id = str(data.get("orderid") or "") if isinstance(data, dict) else ""
        if not broker_id:
            return SubmissionResult(SubmissionOutcome.AMBIGUOUS, message="success reply without orderid")
        self._variety[broker_id] = body["variety"]
        return SubmissionResult(SubmissionOutcome.ACCEPTED, broker_order_id=broker_id)

    # Name used in the Phase 1 brief.
    place_order = submit_order

    def cancel_order(self, order_id: str, broker_order_id: str) -> SubmissionResult:
        try:
            self._client.cancel_order(self._variety.get(broker_order_id, "NORMAL"), broker_order_id)
        except SmartApiError as exc:
            outcome = SubmissionOutcome.AMBIGUOUS if exc.outcome_unknown else SubmissionOutcome.REJECTED
            return SubmissionResult(outcome, message=str(exc))
        return SubmissionResult(SubmissionOutcome.ACCEPTED, broker_order_id=broker_order_id,
                                message="cancel request accepted; confirm via order status")

    def list_order_reports(self) -> Sequence[BrokerOrderReport]:
        data = self._client.order_book()
        if data is None:
            return []  # Angel returns data: null when there are no orders today
        if not isinstance(data, list):
            raise SmartApiError("order book: unexpected response shape")
        reports = []
        for item in data:
            r = parse_order_report(item, self._tags)
            if r is None:
                log.warning("dropped unparseable order-book row")
                continue
            reports.append(r)
        return reports

    def get_order_report(self, broker_order_id: str) -> Optional[BrokerOrderReport]:
        return next((r for r in self.list_order_reports() if r.broker_order_id == broker_order_id), None)

    # Names used in the Phase 1 briefs.
    get_order_status = get_order_report
    order_book = list_order_reports

    # --------------------------------------------------------------- positions
    def get_positions(self) -> Sequence[Position]:
        """Net positions for configured instruments. Others are kept in ``unmanaged_positions``.

        Raises SmartApiError on a malformed row: a partial position list must
        never be mistaken for "flat".
        """
        data = self._client.positions()
        if data is None:
            data = []
        if not isinstance(data, list):
            raise SmartApiError("positions: unexpected response shape")
        out: list[Position] = []
        self.unmanaged_positions = []
        for row in data:
            if not isinstance(row, dict):
                raise SmartApiError("positions: malformed row")
            inst = self._by_token.get(str(row.get("symboltoken") or ""))
            qty = _int(row.get("netqty"))
            if qty is None:
                raise SmartApiError(f"positions: bad netqty for token {row.get('symboltoken')!r}")
            if inst is None or row.get("exchange") != "NSE":
                if qty:
                    self.unmanaged_positions.append({"symbol": row.get("tradingsymbol"), "netqty": qty})
                continue
            product = _PRODUCT_BACK.get(str(row.get("producttype") or ""))
            if product is None:
                raise SmartApiError(f"positions: unknown producttype {row.get('producttype')!r}")
            if qty == 0:
                avg = Decimal("0")
            else:
                avg = _dec(row.get("buyavgprice" if qty > 0 else "sellavgprice")) or _dec(row.get("avgnetprice"))
                if avg is None or avg <= 0:
                    raise SmartApiError(f"positions: no average price for {inst.symbol}")
            out.append(Position(inst, qty, avg, product))
        if self.unmanaged_positions:
            log.warning("open positions in instruments this bot does not manage: %s", self.unmanaged_positions)
        return out

    # Name used in the Phase 1 briefs.
    position_book = get_positions


__all__ = ["AngelOneAdapter", "SmartApiTradingClient", "parse_order_report", "angel_status", "ANGEL_STATUS",
           "TRADING_ROUTES"]
