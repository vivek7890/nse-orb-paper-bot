"""Deterministic position sizing.

Sizing is a *proposal*; the risk engine independently re-checks the result.
"""

from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal

from ..domain.errors import DomainValidationError
from ..domain.validation import require_non_negative_decimal, require_positive_decimal, require_positive_int


def size_long_entry(
    *,
    entry_price: Decimal,
    stop_loss_price: Decimal,
    equity: Decimal,
    max_risk_pct: Decimal,
    available_cash: Decimal,
    lot_size: int = 1,
) -> int:
    """Largest lot-multiple quantity within both the risk budget and cash.

    Returns 0 when no tradable quantity fits; callers must then not trade.
    """
    entry = require_positive_decimal(entry_price, "entry_price")
    stop = require_positive_decimal(stop_loss_price, "stop_loss_price")
    equity = require_positive_decimal(equity, "equity")
    pct = require_positive_decimal(max_risk_pct, "max_risk_pct")
    cash = require_non_negative_decimal(available_cash, "available_cash")
    lot = require_positive_int(lot_size, "lot_size")
    if stop >= entry:
        raise DomainValidationError("long stop_loss_price must be below entry_price")

    risk_budget = equity * pct
    per_share_risk = entry - stop
    by_risk = (risk_budget / per_share_risk).to_integral_value(rounding=ROUND_FLOOR)
    by_cash = (cash / entry).to_integral_value(rounding=ROUND_FLOOR)
    qty = int(min(by_risk, by_cash))
    return (qty // lot) * lot


def size_short_entry(
    *,
    entry_price: Decimal,
    stop_loss_price: Decimal,
    equity: Decimal,
    max_risk_pct: Decimal,
    available_cash: Decimal,
    lot_size: int = 1,
) -> int:
    """Mirror of size_long_entry for a short: the stop sits ABOVE the entry.

    Cash is still checked against the full entry value (no leverage), the same rule as longs.
    """
    entry = require_positive_decimal(entry_price, "entry_price")
    stop = require_positive_decimal(stop_loss_price, "stop_loss_price")
    equity = require_positive_decimal(equity, "equity")
    pct = require_positive_decimal(max_risk_pct, "max_risk_pct")
    cash = require_non_negative_decimal(available_cash, "available_cash")
    lot = require_positive_int(lot_size, "lot_size")
    if stop <= entry:
        raise DomainValidationError("short stop_loss_price must be above entry_price")

    risk_budget = equity * pct
    per_share_risk = stop - entry
    by_risk = (risk_budget / per_share_risk).to_integral_value(rounding=ROUND_FLOOR)
    by_cash = (cash / entry).to_integral_value(rounding=ROUND_FLOOR)
    qty = int(min(by_risk, by_cash))
    return (qty // lot) * lot
