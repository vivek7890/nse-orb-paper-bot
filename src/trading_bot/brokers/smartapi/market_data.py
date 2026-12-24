"""SmartAPI implementation of ``QuoteSource`` (REST polling).

Everything received here is untrusted. Each quote is parsed into a
``MarketTick`` (whose constructor validates it); a quote that cannot be
parsed is dropped and counted, never guessed. Unconfirmed response details:

* quote ``data.fetched[]`` items: ``symbolToken``, ``ltp``, ``exchFeedTime``
  (``"21-Feb-2024 15:29:59"`` expected; ISO-8601 also accepted),
  ``tradeVolume`` (cumulative), ``depth.buy[0].price`` / ``depth.sell[0].price``.
* candle rows: ``[timestamp, open, high, low, close, volume]`` with an
  ISO-8601 timestamp.

If the real format differs, ticks are dropped, the risk engine sees no fresh
data and rejects every order: the failure mode is "no trades", not bad trades.
"""

from __future__ import annotations

import logging
import time as _time
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Optional, Sequence

from ...domain.clock import Clock
from ...domain.errors import DomainValidationError
from ...domain.models import Candle, Instrument, MarketTick
from ...domain.validation import IST
from ...market_data.feed import QuoteSource
from .client import SmartApiClient
from .instruments import ResolvedInstrument

log = logging.getLogger(__name__)

_MAX_TOKENS_PER_QUOTE = 50
_TS_FORMATS = ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M:%S.%f")


def parse_exchange_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    for fmt in _TS_FORMATS:
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=IST)
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=IST)


def _dec(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _best(depth: Any, side: str) -> Optional[Decimal]:
    try:
        price = _dec(depth[side][0]["price"])
    except (KeyError, IndexError, TypeError):
        return None
    return price if price is not None and price > 0 else None


def parse_quote(item: Any, instrument: Instrument, received_at: datetime) -> Optional[MarketTick]:
    if not isinstance(item, dict):
        return None
    ltp = _dec(item.get("ltp"))
    ts = parse_exchange_time(item.get("exchFeedTime")) or parse_exchange_time(item.get("exchTradeTime"))
    if ltp is None or ltp <= 0 or ts is None:
        return None
    vol_d = _dec(item.get("tradeVolume"))
    volume = int(vol_d) if vol_d is not None and vol_d >= 0 and vol_d == vol_d.to_integral_value() else None
    depth = item.get("depth")
    bid, ask = _best(depth, "buy"), _best(depth, "sell")
    if bid is not None and ask is not None and bid > ask:
        bid = ask = None
    try:
        return MarketTick(instrument, ltp, ts, received_at, volume=volume, bid=bid, ask=ask)
    except DomainValidationError:
        return None


def parse_candle_row(row: Any, instrument: Instrument) -> Optional[Candle]:
    if not isinstance(row, (list, tuple)) or len(row) < 6:
        return None
    start = parse_exchange_time(row[0])
    o, h, l, c, v = (_dec(x) for x in row[1:6])
    if start is None or None in (o, h, l, c, v):
        return None
    try:
        return Candle(instrument, start, start + timedelta(minutes=1), o, h, l, c, int(v))
    except (DomainValidationError, ValueError):
        return None


class SmartApiQuoteSource(QuoteSource):
    def __init__(self, client: SmartApiClient, instruments: Sequence[ResolvedInstrument], clock: Clock,
                 *, sleep: Callable[[float], None] = _time.sleep) -> None:
        self._client = client
        self._clock = clock
        self._sleep = sleep
        self._by_token = {r.token: r.instrument for r in instruments}
        self._token_of = {r.instrument.instrument_id: r.token for r in instruments}
        self.dropped_quotes = 0

    def fetch_ticks(self, instruments: Sequence[Instrument]) -> list[MarketTick]:
        tokens = [self._token_of[i.instrument_id] for i in instruments]
        ticks: list[MarketTick] = []
        for k in range(0, len(tokens), _MAX_TOKENS_PER_QUOTE):
            data = self._client.quote("FULL", {"NSE": tokens[k : k + _MAX_TOKENS_PER_QUOTE]})
            received = self._clock.now()
            fetched = data.get("fetched") if isinstance(data, dict) else None
            if not isinstance(fetched, list):
                self.dropped_quotes += 1
                log.warning("quote response has no 'fetched' list")
                continue
            for item in fetched:
                tok = str(item.get("symbolToken")) if isinstance(item, dict) else None
                inst = self._by_token.get(tok or "")
                tick = parse_quote(item, inst, received) if inst is not None else None
                if tick is None:
                    self.dropped_quotes += 1
                    if self.dropped_quotes <= 5 or self.dropped_quotes % 500 == 0:
                        log.warning("dropped unparseable quote for token %s (total dropped %d)", tok, self.dropped_quotes)
                    continue
                ticks.append(tick)
        return ticks

    def fetch_intraday_candles(self, instrument: Instrument, start: datetime, end: datetime) -> list[Candle]:
        token = self._token_of[instrument.instrument_id]
        fmt = "%Y-%m-%d %H:%M"
        rows = self._client.candles("NSE", token, "ONE_MINUTE",
                                    start.astimezone(IST).strftime(fmt), end.astimezone(IST).strftime(fmt))
        self._sleep(0.5)  # stay well under the historical-data rate limit
        out = []
        for row in rows or []:
            c = parse_candle_row(row, instrument)
            if c is None:
                log.warning("dropped unparseable candle row for %s", instrument.symbol)
                continue
            if start <= c.start and c.end <= end:
                out.append(c)
        return sorted(out, key=lambda c: c.start)
