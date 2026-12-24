"""Broker abstraction layer.

Adapters:
* ``smartapi.orders.AngelOneAdapter``: direct Angel One SmartAPI (built,
  declares LIVE, so ExecutionService refuses it; paper mode uses
  ``execution.paper.PaperExecutor``).
* ``fivepaisa.adapter.FivePaisaAdapter``: direct 5paisa, NSE cash MIS only
  (same: declares LIVE, refused).

Callers never use these classes directly: ``adapter.BrokerAdapter`` picks one
(``BROKER`` env var, else ``"broker"`` in the config) and delegates to it.

TODO(ZerodhaAdapter): future Zerodha Kite Connect adapter
  (``brokers/zerodha/orders.py``).
TODO(UpstoxAdapter): future Upstox API v2 adapter (``brokers/upstox/orders.py``).

Checklist for each future adapter, same as AngelOneAdapter:
  - implement OrderExecutor + PositionProvider from ``interfaces.py``;
  - declare ``BrokerEnvironment.LIVE`` (refused until live trading is enabled);
  - login with the broker's 2FA/TOTP flow; secrets from the environment only;
  - ``submit_order`` sends once, never re-logs-in and repeats; transport
    errors / 5xx / unparseable replies -> AMBIGUOUS (UNKNOWN, never
    auto-resolved); send our order id as the broker's order tag;
  - unknown broker status strings -> UNKNOWN; malformed position rows raise;
  - verified TLS; add the module to the network allow-list in
    ``tests/unit/test_strategy_isolation.py``; offline tests with a fake transport.
"""

from .interfaces import (
    AccountProvider,
    FullBrokerInterface,
    BrokerEnvironment,
    BrokerOrderReport,
    MarketDataProvider,
    OrderExecutor,
    PositionProvider,
    SubmissionOutcome,
    SubmissionResult,
)

__all__ = [
    "AccountProvider",
    "FullBrokerInterface",
    "BrokerEnvironment",
    "BrokerOrderReport",
    "MarketDataProvider",
    "OrderExecutor",
    "PositionProvider",
    "SubmissionOutcome",
    "SubmissionResult",
]
