"""Market-data quality checks and a last-tick cache.

No data source is implemented in M1. These utilities validate data that a
future ``MarketDataProvider`` delivers, before strategies or the risk engine
are allowed to rely on it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from ..domain.models import Instrument, MarketTick
from ..domain.validation import require_aware


@dataclass(frozen=True)
class DataQualityPolicy:
    max_tick_age: timedelta = timedelta(seconds=5)
    max_clock_skew: timedelta = timedelta(seconds=2)


def assess_tick(
    tick: Optional[MarketTick],
    instrument: Instrument,
    now: datetime,
    policy: DataQualityPolicy,
) -> list[str]:
    """Return a list of problems; an empty list means the tick is usable."""
    require_aware(now, "now")
    if tick is None:
        return [f"no market data for {instrument.instrument_id}"]
    problems: list[str] = []
    if tick.instrument.instrument_id != instrument.instrument_id:
        problems.append(
            f"tick is for {tick.instrument.instrument_id}, expected {instrument.instrument_id}"
        )
    age = now - tick.exchange_timestamp
    if age > policy.max_tick_age:
        problems.append(f"stale tick: age {age.total_seconds():.3f}s > {policy.max_tick_age.total_seconds()}s")
    if -age > policy.max_clock_skew:
        problems.append(
            f"tick timestamp {(-age).total_seconds():.3f}s in the future exceeds clock-skew tolerance"
        )
    if tick.received_at - tick.exchange_timestamp > policy.max_tick_age:
        problems.append("tick delivery latency exceeds max_tick_age")
    return problems


class LatestTickCache:
    """Keeps the newest tick per instrument and rejects out-of-order updates."""

    def __init__(self) -> None:
        self._ticks: dict[str, MarketTick] = {}

    def update(self, tick: MarketTick) -> bool:
        key = tick.instrument.instrument_id
        current = self._ticks.get(key)
        if current is not None and tick.exchange_timestamp < current.exchange_timestamp:
            return False
        self._ticks[key] = tick
        return True

    def get(self, instrument: Instrument) -> Optional[MarketTick]:
        return self._ticks.get(instrument.instrument_id)
