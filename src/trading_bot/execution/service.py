"""Controlled execution pipeline.

    Market data -> Strategy -> Risk engine -> Order manager -> Order executor

``ExecutionService`` is the only component that holds an ``OrderExecutor``.
It stores it in a private attribute and exposes no accessor. Strategies get
an immutable ``StrategyContext`` and can only *return* signals.

Failure policy
* Strategy raises / returns garbage  -> no order, outcome STRATEGY_ERROR.
* Risk engine rejects               -> no order, outcome RISK_REJECTED.
* Executor raises or is AMBIGUOUS    -> order UNKNOWN, positions marked
  unreconciled, NO retry; the risk engine blocks all further orders until
  ``resolve_unknown`` is called with broker evidence.
* Executor declares LIVE environment -> refused at construction (paper only).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import logging
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Optional

from ..config.settings import AppSettings
from ..brokers.interfaces import BrokerEnvironment, OrderExecutor, SubmissionOutcome, SubmissionResult
from ..domain.clock import Clock
from ..domain.enums import OrderType, ProductType, Side, SignalIntent
from ..domain.errors import DomainValidationError, LiveTradingDisabledError
from ..domain.models import (
    AccountBalance,
    Candle,
    Instrument,
    MarketTick,
    OrderFill,
    OrderRequest,
    RiskDecision,
    TradeRecord,
    TradingSession,
    TradingSignal,
)
from ..domain.order import Order
from ..domain.validation import IST
from ..market_data.quality import LatestTickCache
from ..orders.manager import OrderManager, ReconciliationResolution
from ..positions.tracker import PositionTracker
from ..risk.engine import RiskContext, RiskEngine
from ..risk.sizing import size_long_entry, size_short_entry
from ..storage.trade_log import TradeLog, TradeLogError, exit_reason_from
from ..strategies.base import Strategy, StrategyContext
from .kill_switch import KillSwitch

log = logging.getLogger(__name__)


class OutcomeStatus(Enum):
    STRATEGY_ERROR = "STRATEGY_ERROR"
    SKIPPED = "SKIPPED"
    RISK_REJECTED = "RISK_REJECTED"
    ACCEPTED = "ACCEPTED"
    BROKER_REJECTED = "BROKER_REJECTED"
    AMBIGUOUS = "AMBIGUOUS"


@dataclass(frozen=True)
class ExecutionOutcome:
    status: OutcomeStatus
    message: str
    signal_id: Optional[str] = None
    request: Optional[OrderRequest] = None
    decision: Optional[RiskDecision] = None
    order_id: Optional[str] = None
    rationale: str = ""  # the signal's reason (e.g. "stop hit: ..."), for alerts and journal


class ExecutionService:
    def __init__(
        self,
        *,
        settings: AppSettings,
        session: TradingSession,
        instrument: Instrument,
        strategy: Strategy,
        risk_engine: RiskEngine,
        order_manager: OrderManager,
        position_tracker: PositionTracker,
        executor: OrderExecutor,
        kill_switch: KillSwitch,
        clock: Clock,
        candle_window: int = 100,
        tick_cache: Optional[LatestTickCache] = None,
        trade_log: Optional[TradeLog] = None,
    ) -> None:
        if settings.live_trading_enabled:
            raise LiveTradingDisabledError("live trading is not authorised in M1")
        if not isinstance(executor, OrderExecutor):
            raise TypeError("executor must implement OrderExecutor")
        if executor.environment is not BrokerEnvironment.SIMULATED:
            raise LiveTradingDisabledError("only SIMULATED executors (offline/paper) are permitted")
        self._settings = settings
        self._session = session
        self._instrument = instrument
        self._strategy = strategy
        self._risk = risk_engine
        self._orders = order_manager
        self._positions = position_tracker
        self.__executor = executor  # name-mangled: not part of any public surface
        self._kill = kill_switch
        self._clock = clock
        # A cache shared between services lets the risk check mark every open
        # position (daily-loss P&L), not only this service's instrument.
        self._ticks = tick_cache if tick_cache is not None else LatestTickCache()
        self._candles: deque[Candle] = deque(maxlen=candle_window)
        self._account: Optional[AccountBalance] = None
        self._outcomes: list[ExecutionOutcome] = []
        self._sqoff_seq = 0
        # Trade recording (storage.trade_log). Reporting only: a failure is counted and logged,
        # never raised into the trading path (an exit must not be blocked by a full disk).
        self._trade_log = trade_log
        self._signal_of: dict[str, tuple[str, datetime]] = {}  # order id -> (rationale, signal time)
        self._open_trade_id: Optional[str] = None
        self.trade_log_errors = 0
        self.trade_log_last_error = ""

    # ---------------------------------------------------------------- inputs
    def update_account(self, account: Optional[AccountBalance]) -> None:
        self._account = account

    def on_candle(self, candle: Candle) -> list[ExecutionOutcome]:
        if candle.instrument.instrument_id != self._instrument.instrument_id:
            return []
        self._candles.append(candle)
        return self._run_strategy(lambda ctx: self._strategy.on_candle(candle, ctx))

    def on_tick(self, tick: MarketTick) -> list[ExecutionOutcome]:
        if tick.instrument.instrument_id != self._instrument.instrument_id:
            return []
        if not self._ticks.update(tick):
            return [self._record(ExecutionOutcome(OutcomeStatus.SKIPPED, "out-of-order tick ignored"))]
        return self._run_strategy(self._strategy.on_tick)

    def on_fill(self, fill: OrderFill) -> bool:
        order = self._orders.get(fill.order_id)
        applied = self._orders.record_fill(fill)
        if applied:
            completed = self._positions.apply_fill(order.request.instrument, order.request.side, fill,
                                                   order.request.strategy_id)
            self._record_trade(order, fill, completed)
        return applied

    def resolve_unknown(self, order_id: str, resolution: ReconciliationResolution) -> Order:
        order = self._orders.get(order_id)
        known = {f.fill_id for f in order.fills}
        self._orders.resolve_unknown(order_id, resolution)
        for fill in resolution.fills:
            if fill.fill_id not in known:
                completed = self._positions.apply_fill(order.request.instrument, order.request.side, fill,
                                                       order.request.strategy_id)
                self._record_trade(order, fill, completed)
        return order

    # ------------------------------------------------------------ trade log
    def _note_strategy_fill(self, order: Order, fill: OrderFill, completed: Optional[TradeRecord]) -> None:
        """Tell the strategy about entry fills, independent of the trade log, so a missing or failing log
        can never leave an entry uncounted (which would allow re-entry beyond max_entries_per_day)."""
        try:
            if order.request.intent is SignalIntent.ENTRY:
                if not getattr(self, "_strategy_entry_open", False):
                    self._strategy_entry_open = True
                    if hasattr(self._strategy, "on_entry_fill"):
                        self._strategy.on_entry_fill()
                    if hasattr(self._strategy, "update_target_from_fill"):
                        self._strategy.update_target_from_fill(fill.price)
            elif completed is not None:
                self._strategy_entry_open = False
        except Exception:  # noqa: BLE001 - bookkeeping must never break trading
            log.exception("strategy fill notification failed for %s", order.order_id)

    def _record_trade(self, order: Order, fill: OrderFill, completed: Optional[TradeRecord]) -> None:
        self._note_strategy_fill(order, fill, completed)
        if self._trade_log is None:
            return
        try:
            if order.request.intent is SignalIntent.ENTRY:
                pos = self._positions.position(self._instrument)
                if self._open_trade_id is None:
                    self._open_trade_id = self._open_trade_record(order, fill)
                else:  # a further entry fill: total quantity and average price so far
                    self._trade_log.update_entry(self._open_trade_id, abs(pos.quantity), pos.average_price)
            elif completed is not None:  # position back to flat
                trade_id, self._open_trade_id = self._open_trade_id, None
                if trade_id is None:
                    raise TradeLogError(f"{self._instrument.symbol}: exit filled but no open trade was recorded")
                rationale = self._signal_of.get(order.order_id, ("", None))[0]
                self._trade_log.close_trade(
                    trade_id, completed.exit_price, exit_reason_from(rationale), completed.exit_time,
                    quantity=completed.quantity, entry_price=completed.entry_price, charges=completed.charges,
                    order_id_exit=order.order_id)
        except Exception as exc:  # noqa: BLE001 - reporting must never break trading
            self.trade_log_errors += 1
            self.trade_log_last_error = f"{type(exc).__name__}: {exc}"
            log.exception("trade log: could not record fill %s of %s", fill.fill_id, order.order_id)

    def _open_trade_record(self, order: Order, fill: OrderFill) -> str:
        at = fill.timestamp.astimezone(IST)
        sym = "".join(ch if ch.isalnum() else "_" for ch in self._instrument.symbol)
        trade_id = f"{at:%Y%m%d-%H%M%S}-{sym}-{order.order_id}"
        stop, target = getattr(self._strategy, "exit_levels", (None, None))
        rng = getattr(self._strategy, "opening_range", None) or {}
        _, signal_time = self._signal_of.get(order.order_id, ("", None))
        self._trade_log.open_trade({
            "trade_id": trade_id, "symbol": self._instrument.symbol, "entry_time": fill.timestamp,
            "entry_price": fill.price, "quantity": fill.quantity,
            "stop_loss": stop if stop is not None else order.request.stop_loss_price, "target": target,
            "broker": self._settings.broker, "mode": self._settings.mode.value.upper(),
            "order_id_entry": order.order_id, "strategy": self._strategy.strategy_id,
            "opening_range_high": rng.get("high"), "opening_range_low": rng.get("low"),
            "breakout_time": signal_time,
        })
        return trade_id

    def warm_up(self, candles: list[Candle]) -> int:
        """Replay historical candles into the strategy WITHOUT acting on them.

        Used when the bot starts after the open. Any signal produced during
        warm-up is stale (the price has moved on) and is recorded as SKIPPED;
        it never reaches the risk engine. Returns the number of discarded signals.
        """
        discarded = 0
        for candle in candles:
            if candle.instrument.instrument_id != self._instrument.instrument_id:
                continue
            self._candles.append(candle)
            try:
                signals = list(self._strategy.on_candle(candle, self._strategy_context()) or ())
            except Exception as exc:
                self._record(ExecutionOutcome(OutcomeStatus.STRATEGY_ERROR, f"warm-up: strategy raised {type(exc).__name__}: {exc}"))
                continue
            for sig in signals:
                discarded += 1
                sid = sig.signal_id if isinstance(sig, TradingSignal) else None
                self._record(ExecutionOutcome(OutcomeStatus.SKIPPED, "warm-up: historical signal discarded", sid))
                if getattr(sig, "intent", None) is SignalIntent.ENTRY and hasattr(self._strategy, "on_entry_fill"):
                    # this stale breakout spends the day's entry: later replayed candles must not signal again,
                    # and the bot must not chase it after warm-up
                    self._strategy.on_entry_fill()
        return discarded

    def square_off(self, reason: str) -> list[ExecutionOutcome]:
        """Close any long in this service's instrument with a MARKET EXIT.

        Goes through the normal pipeline: the risk engine still applies the
        EXIT checks (kill switch, session, fresh data, reconciliation, held
        quantity). Safe to call repeatedly; does nothing when flat or when an
        order for the instrument is still working.
        """
        held = self._positions.position(self._instrument).quantity
        if held == 0:
            return []
        if self._instrument.instrument_id in self._orders.active_order_instruments():
            return [self._record(ExecutionOutcome(OutcomeStatus.SKIPPED, "square-off waiting: order still working"))]
        now = self._clock.now()
        self._sqoff_seq += 1
        tick = self._ticks.get(self._instrument)
        ref = tick.last_price if tick is not None else self._positions.position(self._instrument).average_price
        sym = "".join(ch if ch.isalnum() else "_" for ch in self._instrument.symbol)
        sig = TradingSignal(
            signal_id=f"SQOFF-{sym}-{now.astimezone(IST):%Y%m%d%H%M%S}-{self._sqoff_seq}"[:58],
            strategy_id=self._strategy.strategy_id,
            instrument=self._instrument,
            side=Side.SELL if held > 0 else Side.BUY,
            intent=SignalIntent.EXIT,
            generated_at=now,
            reference_price=ref,
            rationale=reason,
        )
        return [self._record(replace(self._process_signal(sig), rationale=sig.rationale))]

    def engage_kill_switch(self, reason: str) -> None:
        self._kill.engage(reason, self._clock.now())

    @property
    def instrument(self) -> Instrument:
        return self._instrument

    @property
    def strategy(self) -> Strategy:
        return self._strategy

    @property
    def outcomes(self) -> tuple[ExecutionOutcome, ...]:
        return tuple(self._outcomes)

    # -------------------------------------------------------------- pipeline
    def _strategy_context(self) -> StrategyContext:
        return StrategyContext(
            now=self._clock.now(),
            session=self._session,
            instrument=self._instrument,
            latest_tick=self._ticks.get(self._instrument),
            recent_candles=tuple(self._candles),
            position_quantity=self._positions.position(self._instrument).quantity,
        )

    def _run_strategy(self, call) -> list[ExecutionOutcome]:
        try:
            signals = list(call(self._strategy_context()) or ())
        except Exception as exc:
            return [self._record(ExecutionOutcome(OutcomeStatus.STRATEGY_ERROR, f"strategy raised {type(exc).__name__}: {exc}"))]
        outcomes = []
        for sig in signals:
            if not isinstance(sig, TradingSignal):
                outcomes.append(self._record(ExecutionOutcome(OutcomeStatus.STRATEGY_ERROR, f"strategy returned {type(sig).__name__}, not TradingSignal")))
                continue
            if sig.strategy_id != self._strategy.strategy_id or sig.instrument != self._instrument:
                outcomes.append(self._record(ExecutionOutcome(OutcomeStatus.STRATEGY_ERROR, "signal strategy/instrument mismatch", sig.signal_id)))
                continue
            outcomes.append(self._record(replace(self._process_signal(sig), rationale=sig.rationale)))
        return outcomes

    def _process_signal(self, sig: TradingSignal) -> ExecutionOutcome:
        try:
            request = self._build_request(sig)
        except DomainValidationError as exc:
            return ExecutionOutcome(OutcomeStatus.SKIPPED, f"could not build order: {exc}", sig.signal_id)
        if request is None:
            return ExecutionOutcome(OutcomeStatus.SKIPPED, "computed quantity is zero", sig.signal_id)

        try:
            ctx = self._risk_context(request)
        except KeyError as exc:
            return ExecutionOutcome(OutcomeStatus.SKIPPED, f"missing mark price for open position {exc}; P&L unknown", sig.signal_id, request)
        decision = self._risk.evaluate(request, ctx)
        if not decision.approved:
            return ExecutionOutcome(OutcomeStatus.RISK_REJECTED, " | ".join(decision.reasons), sig.signal_id, request, decision)

        order = self._orders.create_order(request, decision)
        return self._submit(order, sig, decision)

    def _submit(self, order: Order, sig: TradingSignal, decision: RiskDecision) -> ExecutionOutcome:
        self._signal_of[order.order_id] = (sig.rationale, sig.generated_at)  # for the trade log
        self._orders.mark_submitted(order.order_id)
        try:
            result = self.__executor.submit_order(order.order_id, order.request)
            if not isinstance(result, SubmissionResult):
                raise TypeError(f"executor returned {type(result).__name__}")
        except Exception as exc:  # timeout, transport error, bad reply: outcome is unknown
            return self._ambiguous(order, sig, decision, f"{type(exc).__name__}: {exc}")

        if result.outcome is SubmissionOutcome.ACCEPTED:
            assert result.broker_order_id is not None
            self._orders.record_acknowledged(order.order_id, result.broker_order_id)
            return ExecutionOutcome(OutcomeStatus.ACCEPTED, f"broker id {result.broker_order_id}", sig.signal_id, order.request, decision, order.order_id)
        if result.outcome is SubmissionOutcome.REJECTED:
            self._orders.record_rejected(order.order_id, result.message or "no reason given", result.broker_order_id)
            return ExecutionOutcome(OutcomeStatus.BROKER_REJECTED, result.message, sig.signal_id, order.request, decision, order.order_id)
        return self._ambiguous(order, sig, decision, result.message or "broker response ambiguous")

    def _ambiguous(self, order: Order, sig: TradingSignal, decision: RiskDecision, why: str) -> ExecutionOutcome:
        self._orders.record_ambiguous(order.order_id, why)
        self._positions.mark_unreconciled(f"order {order.order_id} outcome unknown")
        return ExecutionOutcome(OutcomeStatus.AMBIGUOUS, f"outcome unknown, not retried: {why}", sig.signal_id, order.request, decision, order.order_id)

    def _build_request(self, sig: TradingSignal) -> Optional[OrderRequest]:
        held = self._positions.position(sig.instrument).quantity
        if sig.intent is SignalIntent.ENTRY:
            assert sig.stop_loss_price is not None
            if self._account is None:
                qty = sig.instrument.lot_size  # placeholder; risk engine will reject (account unknown)
            elif sig.side is Side.SELL and self._risk.limits.allow_short_selling:
                acct = self._account
                tick = self._ticks.get(sig.instrument)
                base = sig.reference_price if tick is None else min(sig.reference_price, tick.last_price)
                qty = size_short_entry(
                    entry_price=base * (Decimal("1") - self._risk.limits.market_order_price_buffer_pct),
                    stop_loss_price=sig.stop_loss_price,
                    equity=min(acct.total_equity, acct.start_of_day_equity),
                    max_risk_pct=self._risk.limits.max_risk_per_trade_pct,
                    available_cash=acct.available_cash,
                    lot_size=sig.instrument.lot_size,
                )
            elif sig.side is not Side.BUY:
                qty = sig.instrument.lot_size  # placeholder; risk engine will reject (no shorting)
            else:
                acct = self._account
                # Size from the SAME conservative price the risk engine checks (latest tick x (1 + market
                # order buffer)), so a sized order cannot fail risk_per_trade by construction.
                tick = self._ticks.get(sig.instrument)
                base = sig.reference_price if tick is None else max(sig.reference_price, tick.last_price)
                qty = size_long_entry(
                    entry_price=base * (Decimal("1") + self._risk.limits.market_order_price_buffer_pct),
                    stop_loss_price=sig.stop_loss_price,
                    equity=min(acct.total_equity, acct.start_of_day_equity),
                    max_risk_pct=self._risk.limits.max_risk_per_trade_pct,
                    available_cash=acct.available_cash,
                    lot_size=sig.instrument.lot_size,
                )
            stop = sig.stop_loss_price
        else:
            qty = abs(held) if held else 0
            stop = None
        if qty <= 0:
            return None
        return OrderRequest(
            request_id=f"REQ-{sig.signal_id}"[:64],
            strategy_id=sig.strategy_id,
            signal_id=sig.signal_id,
            instrument=sig.instrument,
            side=sig.side,
            intent=sig.intent,
            quantity=qty,
            order_type=OrderType.MARKET,
            product=ProductType.INTRADAY,
            created_at=self._clock.now(),
            stop_loss_price=stop,
        )

    def _risk_context(self, request: OrderRequest) -> RiskContext:
        now = self._clock.now()
        positions = self._positions.positions()
        marks = {}
        for key, pos in positions.items():
            if pos.quantity:
                tick = self._ticks.get(pos.instrument)
                if tick is not None:
                    marks[key] = tick.last_price
        if request.intent is SignalIntent.ENTRY:
            unrealized = self._positions.unrealized_pnl(marks)  # KeyError if a mark is missing
        else:
            unrealized = Decimal("0")  # not used for EXIT checks
        return RiskContext(
            now=now,
            session=self._session,
            account=self._account,
            positions=positions,
            positions_reconciled=self._positions.is_reconciled,
            latest_tick=self._ticks.get(request.instrument),
            realized_pnl_today=self._positions.realized_pnl(),
            unrealized_pnl=unrealized,
            entries_today=self._orders.entries_submitted_on(now.astimezone(IST).date()),
            seen_request_ids=self._orders.seen_request_ids(),
            active_order_instruments=self._orders.active_order_instruments(),
            has_unknown_orders=self._orders.has_unresolved_ambiguity(),
            kill_switch_engaged=self._kill.is_engaged(),
        )

    def _record(self, outcome: ExecutionOutcome) -> ExecutionOutcome:
        self._outcomes.append(outcome)
        return outcome
