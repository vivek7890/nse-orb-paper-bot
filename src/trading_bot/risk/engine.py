"""Deterministic, broker-independent pre-trade risk engine.

Every proposed order is evaluated against every check. The engine never
short-circuits, so a decision always lists the outcome and reason of each
check. An order is approved only if *all* checks pass.

The engine is a pure function of ``(OrderRequest, RiskContext, RiskLimits)``:
it performs no I/O, reads no clock and holds no mutable state.

EXIT orders (risk-reducing: selling an existing long) are allowed through
the daily-loss, trade-count and position-count limits so that a position can
always be closed; they are still subject to the kill switch, session,
account, reconciliation, ambiguity, duplicate and market-data checks, and may
never exceed the held quantity.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Callable, Mapping, Optional

from ..domain.enums import OrderType, ProductType, Side, SignalIntent
from ..domain.models import (
    AccountBalance,
    MarketTick,
    OrderRequest,
    Position,
    RiskCheckResult,
    RiskDecision,
    TradingSession,
)
from ..domain.validation import require_aware
from ..market_data.quality import DataQualityPolicy, assess_tick
from .limits import RiskLimits


@dataclass(frozen=True)
class RiskContext:
    """Everything the engine may consider. Built by the execution service."""

    now: datetime
    session: TradingSession
    account: Optional[AccountBalance]
    positions: Mapping[str, Position]
    positions_reconciled: bool
    latest_tick: Optional[MarketTick]
    realized_pnl_today: Decimal = Decimal("0")
    unrealized_pnl: Decimal = Decimal("0")
    entries_today: int = 0
    seen_request_ids: frozenset[str] = field(default_factory=frozenset)
    active_order_instruments: frozenset[str] = field(default_factory=frozenset)
    has_unknown_orders: bool = False
    kill_switch_engaged: bool = False

    def __post_init__(self) -> None:
        require_aware(self.now, "now")


_Check = Callable[["_Evaluation"], RiskCheckResult]


class _Evaluation:
    """Per-request scratch space shared by checks (derived values)."""

    def __init__(self, request: OrderRequest, ctx: RiskContext, limits: RiskLimits) -> None:
        self.request = request
        self.ctx = ctx
        self.limits = limits
        self.tick_problems = assess_tick(
            ctx.latest_tick,
            request.instrument,
            ctx.now,
            DataQualityPolicy(limits.max_tick_age, limits.max_clock_skew),
        )
        self.account_problems = _account_problems(ctx.account, ctx.now, limits)
        self.is_entry = request.intent is SignalIntent.ENTRY

    @property
    def account_ok(self) -> bool:
        return not self.account_problems

    @property
    def tick_ok(self) -> bool:
        return not self.tick_problems

    def held_quantity(self) -> int:
        pos = self.ctx.positions.get(self.request.instrument.instrument_id)
        return pos.quantity if pos is not None else 0

    def estimated_entry_price(self) -> Optional[Decimal]:
        """Conservative per-share price used for capital and risk checks."""
        r = self.request
        if r.order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT):
            return r.limit_price
        if not self.tick_ok or self.ctx.latest_tick is None:
            return None
        base = self.ctx.latest_tick.last_price
        if r.order_type is OrderType.STOP_MARKET and r.trigger_price is not None:
            base = max(base, r.trigger_price)
        if r.side is Side.SELL:
            return base * (Decimal("1") - self.limits.market_order_price_buffer_pct)
        return base * (Decimal("1") + self.limits.market_order_price_buffer_pct)

    def trade_risk(self) -> Optional[Decimal]:
        price = self.estimated_entry_price()
        stop = self.request.stop_loss_price
        if price is None or stop is None:
            return None
        if self.request.side is Side.SELL:
            return (stop - price) * self.request.quantity
        return (price - stop) * self.request.quantity

    def risk_equity(self) -> Optional[Decimal]:
        acct = self.ctx.account
        if acct is None:
            return None
        return min(acct.total_equity, acct.start_of_day_equity)


def _account_problems(account: Optional[AccountBalance], now: datetime, limits: RiskLimits) -> list[str]:
    if account is None:
        return ["account state unknown"]
    problems = []
    age = now - account.as_of
    if age > limits.max_account_age:
        problems.append(f"account snapshot is {age.total_seconds():.0f}s old")
    if -age > limits.max_clock_skew:
        problems.append("account snapshot timestamp is in the future")
    return problems


def _ok(name: str, msg: str) -> RiskCheckResult:
    return RiskCheckResult(name, True, msg)


def _fail(name: str, msg: str) -> RiskCheckResult:
    return RiskCheckResult(name, False, msg)


def _na_for_exit(name: str) -> RiskCheckResult:
    return _ok(name, "not applicable: EXIT order reduces exposure")


# ---------------------------------------------------------------- the checks


def check_kill_switch(e: _Evaluation) -> RiskCheckResult:
    if not e.is_entry:
        return _ok("kill_switch", "kill switch does not block exits")
    if e.ctx.kill_switch_engaged:
        return _fail("kill_switch", "kill switch is engaged; new entries blocked")
    return _ok("kill_switch", "kill switch not engaged")


def check_session(e: _Evaluation) -> RiskCheckResult:
    s, now = e.ctx.session, e.ctx.now
    if not s.is_trading_day:
        return _fail("session", f"{s.session_date} is not a trading day")
    if now.astimezone(s.market_open.tzinfo).date() != s.session_date:
        return _fail("session", "current time is not within the configured session date")
    if e.is_entry:
        if not s.entries_allowed(now):
            return _fail("session", f"entries allowed only {s.market_open.time()}-{s.entry_cutoff.time()} IST")
        return _ok("session", "within entry window")
    if not s.exits_allowed(now):
        return _fail("session", "market is closed")
    return _ok("session", "market open for exits")


def check_account(e: _Evaluation) -> RiskCheckResult:
    if e.account_problems:
        return _fail("account_state", "; ".join(e.account_problems))
    return _ok("account_state", "account snapshot present and fresh")


def check_reconciliation(e: _Evaluation) -> RiskCheckResult:
    if not e.ctx.positions_reconciled:
        return _fail("reconciliation", "position reconciliation with broker is incomplete or mismatched")
    return _ok("reconciliation", "positions reconciled")


def check_unknown_orders(e: _Evaluation) -> RiskCheckResult:
    if e.ctx.has_unknown_orders:
        return _fail("ambiguous_orders", "an order is in UNKNOWN state; reconcile before trading")
    return _ok("ambiguous_orders", "no unresolved order outcomes")


def check_duplicate(e: _Evaluation) -> RiskCheckResult:
    r = e.request
    if r.request_id in e.ctx.seen_request_ids:
        return _fail("duplicate_order", f"request_id {r.request_id} was already used")
    if r.instrument.instrument_id in e.ctx.active_order_instruments:
        return _fail("duplicate_order", f"an active order already exists for {r.instrument.instrument_id}")
    return _ok("duplicate_order", "no duplicate request or active order for instrument")


def check_instrument(e: _Evaluation) -> RiskCheckResult:
    inst = e.request.instrument
    if not inst.is_cash_equity:
        return _fail("instrument", f"segment {inst.segment.value} not permitted (no derivatives)")
    if inst.exchange not in e.limits.allowed_exchanges:
        return _fail("instrument", f"exchange {inst.exchange.value} not permitted")
    return _ok("instrument", f"{inst.instrument_id} is cash equity on an allowed exchange")


def check_product(e: _Evaluation) -> RiskCheckResult:
    if e.request.product is not ProductType.INTRADAY:
        return _fail("product", f"product {e.request.product.value} not permitted (intraday only)")
    return _ok("product", "intraday product")


def check_direction(e: _Evaluation) -> RiskCheckResult:
    r = e.request
    held = e.held_quantity()
    if r.intent is SignalIntent.ENTRY:
        if r.side is not Side.BUY and not e.limits.allow_short_selling:
            return _fail("direction", "short selling is not permitted (ENTRY must be BUY)")
        return _ok("direction", "long entry" if r.side is Side.BUY else "short entry (allow_short_selling on)")
    if held >= 0 and r.side is not Side.SELL:
        return _fail("direction", "EXIT must be SELL of an existing long")
    if held == 0:
        return _fail("direction", "EXIT with no long position would create a short")
    if held < 0 and r.side is not Side.BUY:
        return _fail("direction", "EXIT must be BUY to cover an existing short")
    if r.quantity > abs(held):
        return _fail("direction", f"EXIT quantity {r.quantity} exceeds held {abs(held)}")
    return _ok("direction", f"EXIT {r.quantity} of held {held}")


def check_market_data(e: _Evaluation) -> RiskCheckResult:
    if e.tick_problems:
        return _fail("market_data", "; ".join(e.tick_problems))
    return _ok("market_data", "fresh, valid tick")


def check_price_sanity(e: _Evaluation) -> RiskCheckResult:
    r = e.request
    if r.limit_price is None:
        return _ok("price_sanity", "no limit price to check")
    if not e.tick_ok or e.ctx.latest_tick is None:
        return _fail("price_sanity", "cannot validate limit price without valid market data")
    last = e.ctx.latest_tick.last_price
    deviation = abs(r.limit_price - last) / last
    if deviation > e.limits.max_limit_price_deviation_pct:
        return _fail("price_sanity", f"limit {r.limit_price} deviates {deviation:.4%} from last {last}")
    return _ok("price_sanity", f"limit within {e.limits.max_limit_price_deviation_pct:.2%} of last price")


def check_stop_loss(e: _Evaluation) -> RiskCheckResult:
    if not e.is_entry:
        return _na_for_exit("stop_loss")
    price = e.estimated_entry_price()
    stop = e.request.stop_loss_price
    if stop is None:
        return _fail("stop_loss", "ENTRY requires a stop loss")
    if price is None:
        return _fail("stop_loss", "cannot validate stop without an entry price estimate")
    if e.request.side is Side.SELL:
        if stop <= price:
            return _fail("stop_loss", f"stop {stop} is not above estimated entry {price}")
        return _ok("stop_loss", f"stop {stop} above estimated short entry {price}")
    if stop >= price:
        return _fail("stop_loss", f"stop {stop} is not below estimated entry {price}")
    return _ok("stop_loss", f"stop {stop} below estimated entry {price}")


def check_risk_per_trade(e: _Evaluation) -> RiskCheckResult:
    if not e.is_entry:
        return _na_for_exit("risk_per_trade")
    equity, risk = e.risk_equity(), e.trade_risk()
    if equity is None or not e.account_ok:
        return _fail("risk_per_trade", "cannot evaluate: account state unknown")
    if risk is None or risk <= 0:
        return _fail("risk_per_trade", "cannot evaluate trade risk")
    budget = equity * e.limits.max_risk_per_trade_pct
    if risk > budget:
        return _fail("risk_per_trade", f"trade risk {risk:.2f} exceeds budget {budget:.2f}")
    return _ok("risk_per_trade", f"trade risk {risk:.2f} within budget {budget:.2f}")


def check_daily_loss(e: _Evaluation) -> RiskCheckResult:
    if not e.is_entry:
        return _na_for_exit("daily_loss")
    acct = e.ctx.account
    if acct is None or not e.account_ok:
        return _fail("daily_loss", "cannot evaluate: account state unknown")
    limit = acct.start_of_day_equity * e.limits.max_daily_loss_pct
    pnl = e.ctx.realized_pnl_today + e.ctx.unrealized_pnl
    loss = max(Decimal("0"), -pnl)
    if loss >= limit:
        return _fail("daily_loss", f"daily loss {loss:.2f} reached limit {limit:.2f}; no new entries today")
    risk = e.trade_risk()
    if risk is None:
        return _fail("daily_loss", "cannot evaluate trade risk against remaining loss budget")
    if loss + risk > limit:
        return _fail(
            "daily_loss",
            f"loss {loss:.2f} + trade risk {risk:.2f} would exceed daily limit {limit:.2f}",
        )
    return _ok("daily_loss", f"loss {loss:.2f} + trade risk {risk:.2f} within {limit:.2f}")


def check_open_positions(e: _Evaluation) -> RiskCheckResult:
    if not e.is_entry:
        return _na_for_exit("open_positions")
    open_ids = {k for k, p in e.ctx.positions.items() if not p.is_flat}
    pending = set(e.ctx.active_order_instruments)
    exposure = open_ids | pending
    if e.request.instrument.instrument_id in exposure:
        return _fail("open_positions", "already exposed to this instrument; no pyramiding")
    if len(exposure) >= e.limits.max_open_positions:
        return _fail(
            "open_positions",
            f"{len(exposure)} open/pending positions >= limit {e.limits.max_open_positions}",
        )
    return _ok("open_positions", f"{len(exposure)} open/pending < limit {e.limits.max_open_positions}")


def check_trades_per_day(e: _Evaluation) -> RiskCheckResult:
    if not e.is_entry:
        return _na_for_exit("trades_per_day")
    if e.ctx.entries_today >= e.limits.max_trades_per_day:
        return _fail("trades_per_day", f"{e.ctx.entries_today} entries today >= limit {e.limits.max_trades_per_day}")
    return _ok("trades_per_day", f"{e.ctx.entries_today} entries today < limit {e.limits.max_trades_per_day}")


def check_capital(e: _Evaluation) -> RiskCheckResult:
    if not e.is_entry:
        return _na_for_exit("capital")
    acct = e.ctx.account
    if acct is None or not e.account_ok:
        return _fail("capital", "cannot evaluate: account state unknown")
    price = e.estimated_entry_price()
    if price is None:
        return _fail("capital", "cannot estimate order value without valid market data")
    value = price * e.request.quantity
    if value > acct.available_cash:
        return _fail("capital", f"order value {value:.2f} exceeds available cash {acct.available_cash:.2f} (no leverage)")
    if e.limits.max_order_value is not None and value > e.limits.max_order_value:
        return _fail("capital", f"order value {value:.2f} exceeds cap {e.limits.max_order_value}")
    if e.limits.max_order_quantity is not None and e.request.quantity > e.limits.max_order_quantity:
        return _fail("capital", f"quantity {e.request.quantity} exceeds cap {e.limits.max_order_quantity}")
    return _ok("capital", f"order value {value:.2f} within available cash {acct.available_cash:.2f}")


ALL_CHECKS: tuple[_Check, ...] = (
    check_kill_switch,
    check_session,
    check_account,
    check_reconciliation,
    check_unknown_orders,
    check_duplicate,
    check_instrument,
    check_product,
    check_direction,
    check_market_data,
    check_price_sanity,
    check_stop_loss,
    check_risk_per_trade,
    check_daily_loss,
    check_open_positions,
    check_trades_per_day,
    check_capital,
)


class RiskEngine:
    """Stateless evaluator. Holds only its immutable limits."""

    def __init__(self, limits: RiskLimits) -> None:
        if not isinstance(limits, RiskLimits):
            raise TypeError("limits must be RiskLimits")
        self._limits = limits

    @property
    def limits(self) -> RiskLimits:
        return self._limits

    def evaluate(self, request: OrderRequest, ctx: RiskContext) -> RiskDecision:
        evaluation = _Evaluation(request, ctx, self._limits)
        results = []
        for check in ALL_CHECKS:
            try:
                results.append(check(evaluation))
            except Exception as exc:  # a crashing check must reject, never approve
                results.append(_fail(check.__name__.removeprefix("check_"), f"check raised {type(exc).__name__}: {exc}"))
        results_t = tuple(results)
        return RiskDecision(
            request_id=request.request_id,
            approved=all(r.passed for r in results_t),
            checks=results_t,
            evaluated_at=ctx.now,
        )
