"""Catalogue of planned strategies. OPENING_RANGE_BREAKOUT is implemented in orb.py.

Listed so the interface can be reviewed against their needs:

* OPENING_RANGE_BREAKOUT – needs the first N minutes' candles (``recent_candles``)
  and the session open time (``session.market_open``).
* VWAP_TREND – needs cumulative price*volume since open (candles with volume).
* EMA_MOMENTUM – needs a rolling close series (``recent_candles``).

All three emit long ENTRY signals with a stop loss and EXIT signals; they will
never submit orders.
"""

from enum import Enum


class PlannedStrategy(Enum):
    OPENING_RANGE_BREAKOUT = "orb"
    VWAP_TREND = "vwap_trend"
    EMA_MOMENTUM = "ema_momentum"
