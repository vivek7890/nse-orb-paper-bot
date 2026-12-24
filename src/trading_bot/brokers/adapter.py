"""BrokerAdapter: the single entry point for broker operations.

    broker = BrokerAdapter(broker_name_from(env, settings), env, resolved_instruments)
    broker.broker_name            # "angel_one" | "fivepaisa"
    with broker:                  # login / logout
        broker.place_order(order_id, request)
        broker.cancel_order(order_id, broker_order_id)
        broker.order_book(); broker.position_book(); broker.health_check()

Nothing outside this module imports ``AngelOneAdapter`` or ``FivePaisaAdapter``
(a test enforces it). Names: ``BROKER`` in the environment, else ``"broker"``
in the config, else ``angel_one``. ``angelone`` is accepted for ``angel_one``.

**Safety.** ``BrokerAdapter`` reports the wrapped adapter's ``environment``
(LIVE for every real broker), so ``ExecutionService`` still refuses it: paper
mode keeps filling orders in ``PaperExecutor`` and sends nothing to any broker.
Market data comes from ``MARKET_DATA_BROKER`` (angel_one | fivepaisa); unset, it
follows BROKER (fivepaisa -> 5paisa feed, otherwise Angel One SmartAPI).

TODO(ZerodhaAdapter): implement brokers/zerodha/ (checklist in brokers/__init__.py),
  then build it in ``_build`` below.
TODO(UpstoxAdapter): same, for "upstox".
"""

from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

from ..domain.models import OrderRequest, Position
from .interfaces import BrokerEnvironment, BrokerOrderReport, OrderExecutor, PositionProvider, SubmissionResult
from .smartapi.instruments import ResolvedInstrument

#: Implemented brokers (canonical names).
BROKERS = ("angel_one", "fivepaisa")
#: Planned, not implemented: BrokerAdapter raises NotImplementedError.
PLANNED_BROKERS = ("zerodha", "upstox")
ALIASES = {"angelone": "angel_one", "angel": "angel_one", "5paisa": "fivepaisa"}
DISPLAY_NAMES = {"angel_one": "Angel One", "fivepaisa": "5paisa", "zerodha": "Zerodha", "upstox": "Upstox"}
DEFAULT_BROKER = "angel_one"


def normalize_broker_name(name: Any) -> str:
    """Canonical broker name. ValueError for unknown names, NotImplementedError for planned ones."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"Unknown broker: {name!r} (choose one of {', '.join(BROKERS)})")
    key = name.strip().lower()
    key = ALIASES.get(key, key)
    if key in PLANNED_BROKERS:
        raise NotImplementedError(f"{DISPLAY_NAMES[key]}Adapter: TODO (implemented: {', '.join(BROKERS)})")
    if key not in BROKERS:
        raise ValueError(f"Unknown broker: {name!r} (choose one of {', '.join(BROKERS)})")
    return key


def broker_name_from(env: Mapping[str, str], settings: Any = None) -> str:
    """``BROKER`` from the environment if set, else ``settings.broker``, else angel_one. Normalized."""
    raw = (env.get("BROKER") or "").strip() or getattr(settings, "broker", None) or DEFAULT_BROKER
    return normalize_broker_name(raw)


#: Brokers that can supply market data (``MARKET_DATA_BROKER``).
MARKET_DATA_BROKERS = ("angel_one", "fivepaisa")


def market_data_broker_from(env: Mapping[str, str], broker_name: str) -> str:
    """``MARKET_DATA_BROKER`` if set; else 5paisa when the order broker is 5paisa; else Angel One."""
    raw = (env.get("MARKET_DATA_BROKER") or "").strip()
    if not raw:
        return "fivepaisa" if normalize_broker_name(broker_name) == "fivepaisa" else "angel_one"
    try:
        name = normalize_broker_name(raw)
    except (ValueError, NotImplementedError):
        name = ""
    if name not in MARKET_DATA_BROKERS:
        raise ValueError(f"MARKET_DATA_BROKER={raw!r}: choose one of {', '.join(MARKET_DATA_BROKERS)}")
    return name


def _build(name: str, env: Mapping[str, str], instruments: Sequence[ResolvedInstrument]) -> Any:
    if name == "angel_one":
        from .smartapi.orders import AngelOneAdapter

        return AngelOneAdapter.from_env(env, instruments)
    if name == "fivepaisa":
        from .fivepaisa.adapter import FivePaisaAdapter

        return FivePaisaAdapter.from_env(env, instruments)
    raise AssertionError(name)  # normalize_broker_name already refused it


class BrokerAdapter(OrderExecutor, PositionProvider):
    """Single entry point for all broker operations; delegates to the selected adapter.

    Credentials come from ``env`` (ANGEL_* or FIVEPAISA_*); construction does
    not log in. Raises ValueError (unknown broker), NotImplementedError
    (planned broker), or the broker's own error for missing credentials.
    """

    def __init__(self, broker_name: str, env: Mapping[str, str], instruments: Sequence[ResolvedInstrument]) -> None:
        self._name = normalize_broker_name(broker_name)
        self._broker = _build(self._name, env, instruments)

    @classmethod
    def wrapping(cls, broker_name: str, broker: Any) -> "BrokerAdapter":
        """Wrap an already-built adapter (tests, or a custom client configuration)."""
        self = cls.__new__(cls)
        self._name = normalize_broker_name(broker_name)
        self._broker = broker
        return self

    # --------------------------------------------------------------- identity
    @property
    def broker_name(self) -> str:
        return self._name

    @property
    def display_name(self) -> str:
        return DISPLAY_NAMES[self._name]

    @property
    def environment(self) -> BrokerEnvironment:
        return self._broker.environment  # LIVE for real brokers: ExecutionService refuses it

    def __repr__(self) -> str:
        return f"BrokerAdapter({self._name!r}, {self._broker!r})"

    # ---------------------------------------------------------------- session
    @property
    def is_logged_in(self) -> bool:
        return self._broker.is_logged_in

    def login(self) -> None:
        self._broker.login()

    def logout(self) -> None:
        self._broker.logout()

    def health_check(self) -> bool:
        return self._broker.health_check()

    def __enter__(self) -> "BrokerAdapter":
        self.login()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.logout()

    # ----------------------------------------------------------------- orders
    def submit_order(self, order_id: str, request: OrderRequest) -> SubmissionResult:
        return self._broker.submit_order(order_id, request)

    def place_order(self, order_id: str, request: OrderRequest) -> SubmissionResult:
        return self._broker.submit_order(order_id, request)

    def cancel_order(self, order_id: str, broker_order_id: str) -> SubmissionResult:
        return self._broker.cancel_order(order_id, broker_order_id)

    def get_order_report(self, broker_order_id: str) -> Optional[BrokerOrderReport]:
        return self._broker.get_order_report(broker_order_id)

    def get_order_status(self, broker_order_id: str) -> Optional[BrokerOrderReport]:
        return self._broker.get_order_report(broker_order_id)

    def list_order_reports(self) -> Sequence[BrokerOrderReport]:
        return self._broker.list_order_reports()

    def order_book(self) -> Sequence[BrokerOrderReport]:
        return self._broker.list_order_reports()

    # -------------------------------------------------------------- positions
    def get_positions(self) -> Sequence[Position]:
        return self._broker.get_positions()

    def position_book(self) -> Sequence[Position]:
        return self._broker.get_positions()

    @property
    def unmanaged_positions(self) -> list:
        return list(getattr(self._broker, "unmanaged_positions", []))


__all__ = ["BrokerAdapter", "BROKERS", "PLANNED_BROKERS", "DISPLAY_NAMES", "DEFAULT_BROKER", "broker_name_from",
           "normalize_broker_name"]
