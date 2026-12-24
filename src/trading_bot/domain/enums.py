"""Broker-independent enumerations."""

from enum import Enum


class Exchange(Enum):
    NSE = "NSE"
    BSE = "BSE"


class Segment(Enum):
    """Market segment. Only CASH_EQUITY is tradable under default risk limits."""

    CASH_EQUITY = "CASH_EQUITY"
    FUTURES = "FUTURES"
    OPTIONS = "OPTIONS"
    CURRENCY = "CURRENCY"
    COMMODITY = "COMMODITY"


class Side(Enum):
    BUY = "BUY"
    SELL = "SELL"

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1

    @property
    def opposite(self) -> "Side":
        return Side.SELL if self is Side.BUY else Side.BUY


class OrderType(Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP_LIMIT = "STOP_LIMIT"
    STOP_MARKET = "STOP_MARKET"


class ProductType(Enum):
    """Holding intent. Broker codes (e.g. MIS/CNC) are mapped in adapters only."""

    INTRADAY = "INTRADAY"
    DELIVERY = "DELIVERY"
    CARRY_FORWARD = "CARRY_FORWARD"


class SignalIntent(Enum):
    """Whether an order opens/increases exposure or reduces/closes it."""

    ENTRY = "ENTRY"
    EXIT = "EXIT"
