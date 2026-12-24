"""Build fixed-interval candles from ticks, aligned to the 09:15 session open.

* Buckets are ``[open + k*interval, open + (k+1)*interval)``.
* A candle is emitted when a tick for a later bucket arrives, or when
  ``flush_due`` is called after the bucket end plus a grace period.
* ``MarketTick.volume`` is treated as the exchange's *cumulative* day volume
  (SmartAPI ``tradeVolume``); candle volume is the increase within the bucket.
* Ticks outside market hours, or older than the current bucket, are ignored.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Optional, Sequence

from ..domain.models import Candle, Instrument, MarketTick, TradingSession


@dataclass
class _Working:
    start: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    first_cum_volume: Optional[int]
    last_cum_volume: Optional[int]
    base_volume: int = 0


class CandleBuilder:
    def __init__(self, instrument: Instrument, session: TradingSession, minutes: int, *,
                 grace: timedelta = timedelta(seconds=3)) -> None:
        if minutes < 1:
            raise ValueError("candle minutes must be >= 1")
        self._instrument = instrument
        self._session = session
        self._interval = timedelta(minutes=minutes)
        self._grace = grace
        self._w: Optional[_Working] = None
        self._prev_cum_volume: Optional[int] = None

    @property
    def interval(self) -> timedelta:
        return self._interval

    def bucket_start(self, ts: datetime) -> datetime:
        k = (ts - self._session.market_open) // self._interval
        return self._session.market_open + k * self._interval

    def add(self, tick: MarketTick) -> list[Candle]:
        if tick.instrument.instrument_id != self._instrument.instrument_id:
            return []
        ts = tick.exchange_timestamp
        if not self._session.is_market_open(ts):
            return []
        start = self.bucket_start(ts)
        out: list[Candle] = []
        w = self._w
        if w is not None and start < w.start:
            return []  # late tick for an already-closed bucket
        if w is not None and start > w.start:
            out.append(self._close())
            w = None
        price = tick.last_price
        if w is None:
            first = self._prev_cum_volume if self._prev_cum_volume is not None else tick.volume
            self._w = _Working(start, price, price, price, price, first, tick.volume)
        else:
            w.high = max(w.high, price)
            w.low = min(w.low, price)
            w.close = price
            if tick.volume is not None:
                w.last_cum_volume = tick.volume
                if w.first_cum_volume is None:
                    w.first_cum_volume = tick.volume
        return out

    def seed(self, minute_candles: Sequence[Candle]) -> None:
        """Start the in-progress bucket from historical one-minute candles (warm-up).

        Ticks from the current, not yet completed minute that arrived before
        the bot started are not recoverable; the candle may miss them.
        """
        if self._w is not None or not minute_candles:
            return
        cs = sorted(minute_candles, key=lambda c: c.start)
        start = self.bucket_start(cs[0].start)
        if any(self.bucket_start(c.start) != start for c in cs):
            raise ValueError("seed candles span more than one bucket")
        self._w = _Working(start, cs[0].open, max(c.high for c in cs), min(c.low for c in cs), cs[-1].close,
                           None, None, sum(c.volume for c in cs))

    def flush_due(self, now: datetime) -> list[Candle]:
        """Emit the working candle if its bucket ended more than ``grace`` ago."""
        w = self._w
        if w is None or now < w.start + self._interval + self._grace:
            return []
        return [self._close()]

    def _close(self) -> Candle:
        w = self._w
        assert w is not None
        vol = w.base_volume
        if w.first_cum_volume is not None and w.last_cum_volume is not None:
            vol += max(0, w.last_cum_volume - w.first_cum_volume)
        self._prev_cum_volume = w.last_cum_volume
        self._w = None
        return Candle(self._instrument, w.start, w.start + self._interval, w.open, w.high, w.low, w.close, vol)


def aggregate(candles: Sequence[Candle], session: TradingSession, minutes: int) -> list[Candle]:
    """Aggregate contiguous one-minute candles into ``minutes`` buckets.

    Only complete buckets (every minute present) are returned, so a gap in
    historical data can never fabricate an opening range.
    """
    interval = timedelta(minutes=minutes)
    groups: dict[datetime, list[Candle]] = {}
    for c in candles:
        if c.interval != timedelta(minutes=1) or not session.is_market_open(c.start):
            continue
        k = (c.start - session.market_open) // interval
        groups.setdefault(session.market_open + k * interval, []).append(c)
    out = []
    for start in sorted(groups):
        g = sorted(groups[start], key=lambda c: c.start)
        expected = [start + timedelta(minutes=i) for i in range(minutes)]
        if [c.start for c in g] != expected:
            continue
        out.append(Candle(
            g[0].instrument, start, start + interval, g[0].open,
            max(c.high for c in g), min(c.low for c in g), g[-1].close, sum(c.volume for c in g),
        ))
    return out
