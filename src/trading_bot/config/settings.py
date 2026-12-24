"""Application settings.

* Settings contain NO secrets. SmartAPI credentials are read from
  environment variables by the app (see ``app.cli``), never from this file.
* ``broker`` selects the order adapter ("angel_one" or "fivepaisa"; the ``BROKER``
  environment variable overrides it, see brokers/adapter.py); market data comes
  from ``MARKET_DATA_BROKER`` (unset: follows BROKER). Paper mode sends no orders to any broker.
* ``TradingMode.LIVE`` and ``live_trading_enabled=True`` are refused: there is
  no live order path. ``PAPER`` = live SmartAPI market data + simulated fills.
* Unknown keys in a config file are rejected to catch typos in risk limits.
* Decimals must be written as JSON strings; floats are rejected.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import time, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Optional

from ..domain.enums import Exchange
from ..domain.errors import ConfigurationError, LiveTradingDisabledError
from ..risk.limits import RiskLimits
from ..strategies.orb import OrbParams


class TradingMode(Enum):
    OFFLINE = "offline"   # unit tests / replay with simulated executors only
    PAPER = "paper"       # live market data, simulated execution
    LIVE = "live"         # refused: no live order path exists


_SYMBOL_RE = re.compile(r"[A-Z0-9][A-Z0-9&\-]{0,29}")


@dataclass(frozen=True)
class InstrumentConfig:
    symbol: str
    token: Optional[str] = None        # SmartAPI symbol token; looked up in the master if omitted
    tick_size: Optional[Decimal] = None  # rupees; required together with token

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not _SYMBOL_RE.fullmatch(self.symbol):
            raise ConfigurationError(f"instruments: invalid NSE symbol {self.symbol!r}")
        if (self.token is None) != (self.tick_size is None):
            raise ConfigurationError(f"instruments.{self.symbol}: give both token and tick_size, or neither")
        if self.token is not None and not (isinstance(self.token, str) and self.token.isdigit()):
            raise ConfigurationError(f"instruments.{self.symbol}: token must be a digit string")


@dataclass(frozen=True)
class PaperConfig:
    starting_capital: Decimal = Decimal("100000")
    slippage_bps: Decimal = Decimal("5")

    def __post_init__(self) -> None:
        if self.starting_capital <= 0:
            raise ConfigurationError("paper.starting_capital must be > 0")
        if not (Decimal("0") <= self.slippage_bps <= Decimal("100")):
            raise ConfigurationError("paper.slippage_bps must be within 0..100")


FEED_SOURCES = ("websocket", "rest")
#: Order brokers (see brokers/adapter.py, which must agree). Market data: MARKET_DATA_BROKER.
BROKERS = ("angel_one", "fivepaisa")
BROKER_ALIASES = {"angelone": "angel_one", "angel": "angel_one", "5paisa": "fivepaisa"}


@dataclass(frozen=True)
class FeedConfig:
    """``source``: "websocket" (SmartAPI stream, needs websocket-client) or "rest" (1 quote call per cycle).

    With the WebSocket, ``poll_interval_seconds`` is how often the loop drains
    buffered ticks, not a network call rate.
    """

    poll_interval_seconds: Decimal = Decimal("1")
    candle_minutes: int = 1
    source: str = "websocket"

    def __post_init__(self) -> None:
        if self.source not in FEED_SOURCES:
            raise ConfigurationError(f"feed.source must be one of {FEED_SOURCES}")
        if not (Decimal("0.5") <= self.poll_interval_seconds <= Decimal("10")):
            raise ConfigurationError("feed.poll_interval_seconds must be within 0.5..10")
        if self.candle_minutes not in (1, 3, 5, 15):
            raise ConfigurationError("feed.candle_minutes must be 1, 3, 5 or 15")


@dataclass(frozen=True)
class AppSettings:
    mode: TradingMode = TradingMode.OFFLINE
    live_trading_enabled: bool = False
    broker: str = "angel_one"
    risk: RiskLimits = field(default_factory=RiskLimits)
    entry_cutoff: time = time(14, 45)
    square_off_time: time = time(15, 15)
    instruments: tuple[InstrumentConfig, ...] = ()
    strategy: OrbParams = field(default_factory=OrbParams)
    paper: PaperConfig = field(default_factory=PaperConfig)
    feed: FeedConfig = field(default_factory=FeedConfig)
    journal_dir: str = "runs"

    def __post_init__(self) -> None:
        if not isinstance(self.mode, TradingMode):
            raise ConfigurationError("mode must be TradingMode")
        if self.mode is TradingMode.LIVE or self.live_trading_enabled is not False:
            raise LiveTradingDisabledError("live trading is not implemented; use mode \"paper\"")
        if not (time(9, 15) < self.entry_cutoff <= self.square_off_time < time(15, 30)):
            raise ConfigurationError("require 09:15 < entry_cutoff <= square_off_time < 15:30")
        if isinstance(self.broker, str):
            name = self.broker.strip().lower()
            object.__setattr__(self, "broker", BROKER_ALIASES.get(name, name))
        if self.broker not in BROKERS:
            raise ConfigurationError(f"broker must be one of {BROKERS}, got {self.broker!r}")
        if self.mode is TradingMode.PAPER and not self.instruments:
            raise ConfigurationError("paper mode needs at least one instrument")
        symbols = [i.symbol for i in self.instruments]
        if len(set(symbols)) != len(symbols):
            raise ConfigurationError("instruments: duplicate symbol")
        if len(symbols) > 50:
            raise ConfigurationError("instruments: at most 50 symbols")
        opening_range_end = (self.strategy.range_minutes + 9 * 60 + 15)
        if opening_range_end >= self.entry_cutoff.hour * 60 + self.entry_cutoff.minute:
            raise ConfigurationError("strategy.range_minutes leaves no entry window before entry_cutoff")
        if self.strategy.range_minutes % self.feed.candle_minutes:
            raise ConfigurationError("strategy.range_minutes must be a multiple of feed.candle_minutes")


_RISK_DECIMAL = {
    "max_risk_per_trade_pct",
    "max_daily_loss_pct",
    "market_order_price_buffer_pct",
    "max_limit_price_deviation_pct",
    "max_order_value",
}
_RISK_INT = {"max_open_positions", "max_trades_per_day", "max_order_quantity"}
_RISK_SECONDS = {"max_tick_age_seconds", "max_clock_skew_seconds", "max_account_age_seconds"}
_RISK_BOOL = {"intraday_only", "allow_overnight", "allow_leverage", "allow_derivatives", "allow_short_selling"}
_TOP = {"mode", "live_trading_enabled", "broker", "risk", "session", "instruments", "strategy", "paper", "feed", "journal_dir"}
_SESSION = {"entry_cutoff", "square_off_time"}
_STRATEGY = {"name", "range_minutes", "reward_risk", "max_range_pct", "max_entries_per_day", "exit_retry_seconds",
             "allow_short", "breakout_buffer_pct"}
_STRATEGY_DECIMAL = {"reward_risk", "max_range_pct", "breakout_buffer_pct"}
_PAPER = {"starting_capital", "slippage_bps"}
_FEED = {"poll_interval_seconds", "candle_minutes", "source"}


def _decimal(key: str, v: Any) -> Decimal:
    if isinstance(v, float) or isinstance(v, bool):
        raise ConfigurationError(f"{key}: write decimals as strings, e.g. \"0.005\"")
    try:
        d = Decimal(str(v))
    except InvalidOperation:
        raise ConfigurationError(f"{key}: {v!r} is not a number") from None
    if not d.is_finite():
        raise ConfigurationError(f"{key}: must be finite")
    return d


def _section(data: Mapping[str, Any], name: str, allowed: set[str]) -> dict[str, Any]:
    raw = data.get(name, {})
    if not isinstance(raw, dict):
        raise ConfigurationError(f"{name} must be an object")
    unknown = set(raw) - allowed
    if unknown:
        raise ConfigurationError(f"unknown {name} keys: {sorted(unknown)}")
    return dict(raw)


def _instruments(raw: Any) -> tuple[InstrumentConfig, ...]:
    if not isinstance(raw, list):
        raise ConfigurationError("instruments must be a list")
    out = []
    for item in raw:
        if isinstance(item, str):
            out.append(InstrumentConfig(item))
        elif isinstance(item, dict):
            unknown = set(item) - {"symbol", "token", "tick_size"}
            if unknown:
                raise ConfigurationError(f"unknown instrument keys: {sorted(unknown)}")
            tick = item.get("tick_size")
            out.append(InstrumentConfig(item.get("symbol"), item.get("token"),
                                        _decimal("tick_size", tick) if tick is not None else None))
        else:
            raise ConfigurationError("instruments entries must be symbols or objects")
    return tuple(out)


def settings_from_mapping(data: Mapping[str, Any]) -> AppSettings:
    unknown = set(data) - _TOP
    if unknown:
        raise ConfigurationError(f"unknown settings keys: {sorted(unknown)}")
    risk_raw = _section(data, "risk", _RISK_DECIMAL | _RISK_INT | _RISK_SECONDS | _RISK_BOOL | {"allowed_exchanges"})
    kwargs: dict[str, Any] = {}
    for k, v in risk_raw.items():
        if v is None:
            kwargs[k] = None
        elif k in _RISK_DECIMAL:
            kwargs[k] = _decimal(k, v)
        elif k in _RISK_SECONDS:
            kwargs[k.removesuffix("_seconds")] = timedelta(seconds=int(v))
        elif k == "allowed_exchanges":
            kwargs[k] = frozenset(Exchange(x) for x in v)
        else:
            kwargs[k] = v
    session_raw = _section(data, "session", _SESSION)

    strat_raw = _section(data, "strategy", _STRATEGY)
    name = strat_raw.pop("name", "orb")
    if name != "orb":
        raise ConfigurationError(f"strategy.name: only \"orb\" is implemented, got {name!r}")
    strat = {k: (_decimal(f"strategy.{k}", v) if k in _STRATEGY_DECIMAL else v) for k, v in strat_raw.items()}
    paper = {k: _decimal(f"paper.{k}", v) for k, v in _section(data, "paper", _PAPER).items()}
    feed_raw = _section(data, "feed", _FEED)
    feed = {k: (_decimal(f"feed.{k}", v) if k == "poll_interval_seconds" else v) for k, v in feed_raw.items()}

    try:
        mode = TradingMode(data.get("mode", "offline"))
    except ValueError as exc:
        raise ConfigurationError(str(exc)) from exc
    journal_dir = data.get("journal_dir", "runs")
    if not isinstance(journal_dir, str) or not journal_dir:
        raise ConfigurationError("journal_dir must be a non-empty string")
    try:
        session_times = {k: time.fromisoformat(v) for k, v in session_raw.items()}
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(f"session: {exc}") from None
    return AppSettings(
        mode=mode,
        live_trading_enabled=data.get("live_trading_enabled", False),
        broker=data.get("broker", "angel_one"),
        risk=RiskLimits(**kwargs),
        instruments=_instruments(data.get("instruments", [])),
        strategy=OrbParams(**strat),
        paper=PaperConfig(**paper),
        feed=FeedConfig(**feed),
        journal_dir=journal_dir,
        **session_times,
    )


def load_settings(path: str | Path) -> AppSettings:
    """Load JSON settings. Decimals must be strings; floats are rejected."""
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ConfigurationError("settings file must contain a JSON object")
    return settings_from_mapping(data)
