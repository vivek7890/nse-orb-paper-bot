"""Injectable clocks so that every time-dependent decision is deterministic in tests."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timedelta

from .validation import IST, require_aware


class Clock(ABC):
    @abstractmethod
    def now(self) -> datetime:
        """Return the current timezone-aware time."""


class SystemClock(Clock):
    def now(self) -> datetime:
        return datetime.now(IST)


class ManualClock(Clock):
    """A clock that only moves when told to. Intended for tests and replay."""

    def __init__(self, start: datetime) -> None:
        self._now = require_aware(start, "start")

    def now(self) -> datetime:
        return self._now

    def set(self, value: datetime) -> None:
        self._now = require_aware(value, "value")

    def advance(self, delta: timedelta) -> datetime:
        if delta < timedelta(0):
            raise ValueError("ManualClock cannot move backwards")
        self._now = self._now + delta
        return self._now
