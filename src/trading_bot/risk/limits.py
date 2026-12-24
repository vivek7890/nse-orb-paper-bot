"""Configurable risk limits.

The defaults are TEST DEFAULTS proposed in the M1 brief. They are NOT
owner-approved live-trading settings.

Capability flags (leverage, derivatives, short selling, overnight) exist so
that the policy is explicit and configurable, but the M1 engine only
implements the conservative behaviour; enabling any of them raises
``ConfigurationError`` rather than silently doing something unreviewed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Optional

from ..domain.enums import Exchange
from ..domain.errors import ConfigurationError
from ..domain.validation import to_decimal


def _pct(value: object, name: str) -> Decimal:
    try:
        d = to_decimal(value, name)
    except ValueError as exc:
        raise ConfigurationError(str(exc)) from exc
    if not (Decimal("0") < d <= Decimal("1")):
        raise ConfigurationError(f"{name}: must be a fraction in (0, 1], got {d}")
    return d


@dataclass(frozen=True)
class RiskLimits:
    # Fractions of equity: 0.005 == 0.5 %.
    max_risk_per_trade_pct: Decimal = Decimal("0.005")
    max_daily_loss_pct: Decimal = Decimal("0.01")
    max_open_positions: int = 1
    max_trades_per_day: int = 3

    # Data / state freshness.
    max_tick_age: timedelta = timedelta(seconds=5)
    max_clock_skew: timedelta = timedelta(seconds=2)
    max_account_age: timedelta = timedelta(seconds=60)

    # Price sanity.
    market_order_price_buffer_pct: Decimal = Decimal("0.005")
    max_limit_price_deviation_pct: Decimal = Decimal("0.02")

    # Optional absolute caps.
    max_order_value: Optional[Decimal] = None
    max_order_quantity: Optional[int] = None

    allowed_exchanges: frozenset[Exchange] = field(default_factory=lambda: frozenset({Exchange.NSE}))

    # Policy flags. Only the conservative value is supported in M1.
    intraday_only: bool = True
    allow_overnight: bool = False
    allow_leverage: bool = False
    allow_derivatives: bool = False
    allow_short_selling: bool = False

    def __post_init__(self) -> None:
        set_ = lambda n, v: object.__setattr__(self, n, v)  # noqa: E731
        for name in (
            "max_risk_per_trade_pct",
            "max_daily_loss_pct",
            "market_order_price_buffer_pct",
            "max_limit_price_deviation_pct",
        ):
            set_(name, _pct(getattr(self, name), name))
        for name in ("max_open_positions", "max_trades_per_day"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise ConfigurationError(f"{name}: must be an int >= 1, got {v!r}")
        for name in ("max_tick_age", "max_clock_skew", "max_account_age"):
            v = getattr(self, name)
            if not isinstance(v, timedelta) or v <= timedelta(0):
                raise ConfigurationError(f"{name}: must be a positive timedelta")
        if self.max_order_value is not None:
            v = to_decimal(self.max_order_value, "max_order_value")
            if v <= 0:
                raise ConfigurationError("max_order_value must be > 0")
            set_("max_order_value", v)
        if self.max_order_quantity is not None:
            v = self.max_order_quantity
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise ConfigurationError("max_order_quantity must be an int >= 1")
        if not self.allowed_exchanges or not all(isinstance(e, Exchange) for e in self.allowed_exchanges):
            raise ConfigurationError("allowed_exchanges must be a non-empty set of Exchange")
        set_("allowed_exchanges", frozenset(self.allowed_exchanges))

        unsupported = {
            "intraday_only": self.intraday_only is not True,
            "allow_overnight": self.allow_overnight is not False,
            "allow_leverage": self.allow_leverage is not False,
            "allow_derivatives": self.allow_derivatives is not False,
            "allow_short_selling": not isinstance(self.allow_short_selling, bool),
        }
        bad = [k for k, v in unsupported.items() if v]
        if bad:
            raise ConfigurationError(
                f"unsupported in M1 (requires owner approval and implementation): {', '.join(bad)}"
            )
