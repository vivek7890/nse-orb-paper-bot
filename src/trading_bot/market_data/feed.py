"""Live-feed abstractions used by the trading runner.

A ``QuoteSource`` returns validated ``MarketTick`` objects for a batch of
instruments. Implementations live at the broker boundary (e.g.
``brokers.smartapi.market_data``); everything they return has already been
parsed into domain objects, and anything malformed has been dropped.
"""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from collections import deque
from datetime import datetime
from typing import Sequence

from ..domain.models import Candle, Instrument, MarketTick


class QuoteSource(ABC):
    @abstractmethod
    def fetch_ticks(self, instruments: Sequence[Instrument]) -> list[MarketTick]:
        """One snapshot per instrument where available. May raise on transport errors."""

    @abstractmethod
    def fetch_intraday_candles(self, instrument: Instrument, start: datetime, end: datetime) -> list[Candle]:
        """Completed one-minute candles in ``[start, end)``, oldest first (used for warm-up)."""


class FeedDisconnected(ConnectionError):
    """The push feed is not connected; no ticks can be trusted to be current."""


class StreamingQuoteSource(QuoteSource):
    """Adapts a push feed (e.g. the SmartAPI WebSocket) to the polled ``QuoteSource``.

    The feed thread calls ``push`` for every tick; the runner's loop calls
    ``fetch_ticks`` each cycle and receives *every* tick since the previous
    call, in arrival order, so the candle builder sees the full price path
    (highs/lows between polls are not lost). Trading logic therefore stays
    single-threaded.

    * Disconnected and nothing buffered -> ``FeedDisconnected`` (counted as a
      feed error by the runner; stale data blocks orders in the risk engine).
    * Buffer bounded at ``max_buffer`` ticks; overflow drops the oldest and
      is counted in ``overflowed``.
    * History (warm-up candles) is delegated to ``history`` (REST).
    """

    def __init__(self, history: QuoteSource, *, max_buffer: int = 100_000) -> None:
        self._history = history
        self._lock = threading.Lock()
        self._buf: deque[MarketTick] = deque()
        self._max = max_buffer
        self._connected = False
        self.status_message = "not connected yet"
        self.overflowed = 0
        self.received = 0

    # ---- feed-thread side
    def push(self, tick: MarketTick) -> None:
        with self._lock:
            if len(self._buf) >= self._max:
                self._buf.popleft()
                self.overflowed += 1
            self._buf.append(tick)
            self.received += 1

    def set_connected(self, connected: bool, message: str = "") -> None:
        with self._lock:
            self._connected = connected
            self.status_message = message

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._connected

    # ---- runner side
    def fetch_ticks(self, instruments: Sequence[Instrument]) -> list[MarketTick]:
        wanted = {i.instrument_id for i in instruments}
        with self._lock:
            ticks, self._buf = list(self._buf), deque()
            connected = self._connected
        if not ticks and not connected:
            raise FeedDisconnected(f"market-data stream disconnected: {self.status_message}")
        return [t for t in ticks if t.instrument.instrument_id in wanted]

    def fetch_intraday_candles(self, instrument: Instrument, start: datetime, end: datetime) -> list[Candle]:
        return self._history.fetch_intraday_candles(instrument, start, end)
