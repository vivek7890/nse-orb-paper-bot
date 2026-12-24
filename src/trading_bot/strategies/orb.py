"""Opening Range Breakout (long only).

Rules
1. Opening range = high/low of the candles covering ``[09:15, 09:15 + range_minutes)``.
   The range is valid only if those candles are contiguous from the open; a
   gap (missed data, late start without warm-up) means no trade that day.
2. Skip the day if the range is wider than ``max_range_pct`` of its high.
3. ENTRY (BUY) when a completed candle *closes* above the range high and the
   current price is still above it, inside the entry window, while flat, at
   most ``max_entries_per_day`` times. Entry reference = current price.
   Stop = range low. Target = entry + ``reward_risk`` x (entry - stop).
4. EXIT on a tick at/below the stop, at/above the target, or at the
   session's square-off time. Exit signals repeat at most every
   ``exit_retry`` while the position stays open (e.g. if risk rejected one).

Like every strategy it only *proposes*; sizing, approval and execution are
done elsewhere. It must only import ``domain`` (see test_strategy_isolation).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Optional, Sequence

from ..domain.enums import Side, SignalIntent
from ..domain.errors import ConfigurationError
from ..domain.models import Candle, TradingSignal
from ..domain.validation import IST
from .base import Strategy, StrategyContext


@dataclass(frozen=True)
class OrbParams:
    range_minutes: int = 15
    reward_risk: Decimal = Decimal("2")
    max_range_pct: Decimal = Decimal("0.02")
    max_entries_per_day: int = 1
    exit_retry_seconds: int = 5
    allow_short: bool = False
    breakout_buffer_pct: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        for name in ("range_minutes", "max_entries_per_day", "exit_retry_seconds"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise ConfigurationError(f"strategy.{name} must be an int >= 1")
        for name in ("reward_risk", "max_range_pct"):
            v = getattr(self, name)
            if not isinstance(v, Decimal) or not v.is_finite() or v <= 0:
                raise ConfigurationError(f"strategy.{name} must be a positive decimal string")
        b = self.breakout_buffer_pct
        if not isinstance(b, Decimal) or not b.is_finite() or b < 0 or b >= Decimal("0.05"):
            raise ConfigurationError("strategy.breakout_buffer_pct must be a decimal in [0, 0.05)")
        if not isinstance(self.allow_short, bool):
            raise ConfigurationError("strategy.allow_short must be a bool")


@dataclass
class _Day:
    day: date
    covered_until: datetime
    range_high: Optional[Decimal] = None
    range_low: Optional[Decimal] = None
    range_ready: bool = False
    range_invalid: str = ""
    entries: int = 0
    stop: Optional[Decimal] = None
    target: Optional[Decimal] = None
    entry: Optional[Decimal] = None
    breakeven_moved: bool = False
    last_exit_signal: Optional[datetime] = None


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.:\-]", "_", s)


class OpeningRangeBreakout(Strategy):
    def __init__(self, params: OrbParams = OrbParams(), strategy_id: str = "orb") -> None:
        super().__init__(strategy_id)
        self.params = params
        self._d: Optional[_Day] = None
        self._seq = 0

    # ---------------------------------------------------------------- state
    def _day(self, ctx: StrategyContext) -> _Day:
        today = ctx.session.session_date
        if self._d is None or self._d.day != today:
            self._d = _Day(today, ctx.session.market_open)
        return self._d

    @property
    def status(self) -> str:
        d = self._d
        if d is None:
            return "no data yet"
        if d.range_invalid:
            return f"no trading today: {d.range_invalid}"
        if not d.range_ready:
            return f"building range (covered until {d.covered_until.time()})"
        return f"range {d.range_low}-{d.range_high}, entries {d.entries}/{self.params.max_entries_per_day}"

    @property
    def opening_range(self) -> dict:
        """Read-only view of today's range for monitoring: low, high, ready, invalid reason, entries."""
        d = self._d
        if d is None:
            return {"low": None, "high": None, "ready": False, "invalid": "", "entries": 0}
        return {"low": d.range_low, "high": d.range_high, "ready": d.range_ready, "invalid": d.range_invalid,
                "entries": d.entries}

    @property
    def exit_levels(self) -> tuple[Optional[Decimal], Optional[Decimal]]:
        """(stop, target) of today's entry, or (None, None) before one."""
        d = self._d
        return (d.stop, d.target) if d is not None else (None, None)

    def _signal(self, ctx: StrategyContext, side: Side, intent: SignalIntent, ref: Decimal,
                stop: Optional[Decimal], why: str) -> TradingSignal:
        self._seq += 1
        stamp = ctx.now.astimezone(IST).strftime("%Y%m%d%H%M%S")
        sid = _safe(f"{self.strategy_id}-{ctx.instrument.symbol}-{stamp}-{self._seq}")[:58]
        return TradingSignal(sid, self.strategy_id, ctx.instrument, side, intent, ctx.now, ref, stop, why)

    # -------------------------------------------------------------- candles
    def on_candle(self, candle: Candle, ctx: StrategyContext) -> Sequence[TradingSignal]:
        d = self._day(ctx)
        p = self.params
        range_end = ctx.session.market_open + timedelta(minutes=p.range_minutes)

        if not d.range_ready and not d.range_invalid:
            if candle.start < range_end:
                if candle.start != d.covered_until:
                    d.range_invalid = f"opening-range data gap at {d.covered_until.time()}"
                    return ()
                d.range_high = candle.high if d.range_high is None else max(d.range_high, candle.high)
                d.range_low = candle.low if d.range_low is None else min(d.range_low, candle.low)
                d.covered_until = candle.end
                if candle.end >= range_end:
                    d.range_ready = True
                    assert d.range_high is not None and d.range_low is not None
                    width = (d.range_high - d.range_low) / d.range_high
                    if width > p.max_range_pct:
                        d.range_invalid = f"range width {width:.2%} > {p.max_range_pct:.2%}"
                return ()
            d.range_invalid = f"opening range incomplete (covered until {d.covered_until.time()})"
            return ()

        if d.range_invalid or not d.range_ready:
            return ()
        assert d.range_high is not None and d.range_low is not None
        if ctx.position_quantity != 0 or d.entries >= p.max_entries_per_day:
            return ()
        if not ctx.session.entries_allowed(ctx.now):
            return ()
        buf = p.breakout_buffer_pct
        up_level = d.range_high * (Decimal("1") + buf)
        dn_level = d.range_low * (Decimal("1") - buf)
        if p.allow_short and candle.close < dn_level:
            entry = ctx.latest_tick.last_price if ctx.latest_tick is not None else candle.close
            if entry >= dn_level:
                return ()
            stop = d.range_high
            d.stop = stop
            d.target = entry - p.reward_risk * (stop - entry)
            d.entry = entry
            d.breakeven_moved = False
            return (self._signal(ctx, Side.SELL, SignalIntent.ENTRY, entry, stop,
                                 f"close {entry} < range low {d.range_low}; stop {stop}, target {d.target}"),)
        if candle.close <= up_level:
            return ()
        # Size and target from the price we can actually trade at now (the tick
        # that closed this candle), not the candle close, and only if the
        # breakout still holds.
        entry = ctx.latest_tick.last_price if ctx.latest_tick is not None else candle.close
        if entry <= up_level:
            return ()
        stop = d.range_low
        # entries incremented in on_fill, after risk approves the order
        d.stop = stop
        d.target = entry + p.reward_risk * (entry - stop)
        d.entry = entry
        d.breakeven_moved = False
        return (self._signal(ctx, Side.BUY, SignalIntent.ENTRY, entry, stop,
                             f"close {entry} > range high {d.range_high}; stop {stop}, target {d.target}"),)

    def update_target_from_fill(self, fill_price: object) -> None:
        """Recompute target using actual fill price so R:R stays honest (B4 fix)."""
        from decimal import Decimal
        d = self._d
        if d is None or d.stop is None:
            return
        price = Decimal(str(fill_price))
        d.target = price + self.params.reward_risk * (price - d.stop)

    def on_entry_fill(self) -> None:
        """Called by ExecutionService after an entry fill is confirmed."""
        if self._d is not None:
            self._d.entries += 1

    # ---------------------------------------------------------------- ticks
    def on_tick(self, ctx: StrategyContext) -> Sequence[TradingSignal]:
        d = self._day(ctx)
        if ctx.position_quantity == 0 or ctx.latest_tick is None:
            return ()
        ltp = ctx.latest_tick.last_price
        short = ctx.position_quantity < 0
        why = ""
        # Breakeven trail: once price reaches 1R profit, move stop to entry
        if (d.entry is not None and d.stop is not None and not d.breakeven_moved):
            one_r = abs(d.entry - d.stop)  # risk per share
            if (ltp <= d.entry - one_r) if short else (ltp >= d.entry + one_r):
                d.stop = d.entry
                d.breakeven_moved = True
        if ctx.now >= ctx.session.square_off_time:
            why = "square-off time"
        elif d.stop is not None and ((ltp >= d.stop) if short else (ltp <= d.stop)):
            why = f"stop hit: {ltp} {'>=' if short else '<='} {d.stop}"
        elif d.target is not None and ((ltp <= d.target) if short else (ltp >= d.target)):
            why = f"target hit: {ltp} {'<=' if short else '>='} {d.target}"
        if not why:
            return ()
        if d.last_exit_signal is not None and ctx.now - d.last_exit_signal < timedelta(seconds=self.params.exit_retry_seconds):
            return ()
        d.last_exit_signal = ctx.now
        return (self._signal(ctx, Side.BUY if short else Side.SELL, SignalIntent.EXIT, ltp, None, why),)
