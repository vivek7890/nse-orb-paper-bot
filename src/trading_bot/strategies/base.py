"""Strategy interface.

A strategy is a pure signal generator:

* It receives an immutable ``StrategyContext`` containing only data.
* It returns zero or more ``TradingSignal`` proposals.
* It has no access to the order manager, the broker, the risk engine or the
  kill switch, and this package must never import them (enforced by
  ``tests/unit/test_strategy_isolation.py``).

Whether a signal becomes an order is decided exclusively by the execution
service and the risk engine.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Sequence

from ..domain.models import Candle, Instrument, MarketTick, TradingSession, TradingSignal
from ..domain.validation import require_identifier


@dataclass(frozen=True)
class StrategyContext:
    now: datetime
    session: TradingSession
    instrument: Instrument
    latest_tick: Optional[MarketTick]
    recent_candles: tuple[Candle, ...]
    position_quantity: int


class Strategy(ABC):
    def __init__(self, strategy_id: str) -> None:
        self._strategy_id = require_identifier(strategy_id, "strategy_id")

    @property
    def strategy_id(self) -> str:
        return self._strategy_id

    @abstractmethod
    def on_tick(self, ctx: StrategyContext) -> Sequence[TradingSignal]:
        """Return proposed signals (possibly empty). Must not perform I/O."""

    def on_candle(self, candle: Candle, ctx: StrategyContext) -> Sequence[TradingSignal]:
        return ()
