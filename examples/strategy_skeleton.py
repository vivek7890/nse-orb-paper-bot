"""Illustrative strategy skeleton. NOT a trading strategy.

Shows the only thing a strategy may do: read an immutable context and return
``TradingSignal`` proposals. It never sees the broker, the order manager or
the risk engine. This file is documentation; nothing imports or runs it.
"""

from __future__ import annotations

from typing import Sequence

from trading_bot.domain import TradingSignal
from trading_bot.strategies import Strategy, StrategyContext


class DoNothingStrategy(Strategy):
    """Placeholder that never proposes a trade."""

    def __init__(self) -> None:
        super().__init__("do_nothing")

    def on_tick(self, ctx: StrategyContext) -> Sequence[TradingSignal]:
        # A real strategy (ORB / VWAP trend / EMA momentum, future milestones)
        # would inspect ctx.recent_candles / ctx.latest_tick here and, at most,
        # return TradingSignal(..., intent=SignalIntent.ENTRY, stop_loss_price=...).
        return ()
