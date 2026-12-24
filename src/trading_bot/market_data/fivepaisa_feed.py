"""5paisa market data: live ticks over the market-feed WebSocket, 1-minute history over REST.

Same contract as the Angel One feed, so nothing downstream changes:

* ``FivePaisaFeed`` (the push stream) parses each tick into a validated
  ``MarketTick`` and hands it to ``StreamingQuoteSource.push`` from its
  socket thread, exactly like ``brokers.smartapi.websocket.SmartApiTickStream``.
* The runner's loop reads those ticks via ``fetch_ticks`` and the existing
  ``CandleBuilder`` turns them into 1-minute OHLCV candles (cumulative day
  volume -> per-candle volume), which the ORB strategy consumes unchanged.
* ``FivePaisaHistory`` serves warm-up candles (``fetch_intraday_candles``).

Protocol, from the py5paisa 0.7.21.2 source (``connect``, ``Request_Feed``,
``get_feed_url``); the SDK itself is not used (owner decision: own clients,
TLS verification on; py5paisa's websocket runs without a reconnect loop and
logs through its exception-swallowing wrapper):

* URL ``wss://{a|b|}openfeed.5paisa.com/feeds/api/chat?Value1=<access token>|<client code>``
  (``FivePaisaClient.feed_url``).
* Subscribe: ``{"Method": "MarketFeedV3", "Operation": "Subscribe", "ClientCode": ..,
  "MarketFeedData": [{"Exch": "N", "ExchType": "C", "ScripCode": 2885}, ..]}``.
* Ticks arrive as JSON text: a list of objects.

Tick fields follow 5paisa's published MarketFeedV3 format but are **not yet
confirmed on a live account**: ``Exch``, ``ExchType``, ``Token``,
``LastRate``, ``TotalQty`` (cumulative day volume), ``BidRate``,
``OffRate`` and ``TickDt`` (``"/Date(<ms since epoch>)/"``, read as UTC per
the .NET convention). Anything that does not parse is dropped and counted,
never guessed. If ``TickDt`` turned out to be IST wall-clock time instead,
every tick would look 5.5 h off and the data-quality gate (5 s stale /
2 s future) would block every order: the failure mode is "no trades", and
``python -m trading_bot check`` prints each tick's age so it shows at once.

Scrip codes are the NSE exchange tokens from the instrument master (the same
codes the 5paisa order adapter sends as ``ScripCode``).
"""

from __future__ import annotations

import json
import logging
import re
import ssl
import threading
import time as _time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Optional, Sequence

from ..brokers.smartapi.instruments import ResolvedInstrument
from ..domain.clock import Clock
from ..domain.errors import DomainValidationError
from ..domain.models import Candle, Instrument, MarketTick
from ..domain.validation import IST
from .feed import QuoteSource, StreamingQuoteSource

log = logging.getLogger(__name__)

FEED_METHOD = "MarketFeedV3"
EXCH_NSE, EXCH_TYPE_CASH = "N", "C"
MAX_SCRIPS = 1000
_DOTNET_DATE = re.compile(r"/Date\((-?\d+)([+-]\d{4})?\)/")


# ---------------------------------------------------------------- parsing
def subscribe_message(client_code: str, scrip_codes: Sequence[str], operation: str = "Subscribe") -> str:
    if operation not in ("Subscribe", "Unsubscribe"):
        raise ValueError("operation must be Subscribe or Unsubscribe")
    return json.dumps({
        "Method": FEED_METHOD,
        "Operation": operation,
        "ClientCode": client_code,
        "MarketFeedData": [{"Exch": EXCH_NSE, "ExchType": EXCH_TYPE_CASH, "ScripCode": int(c)} for c in scrip_codes],
    })


def parse_tick_time(value: Any) -> Optional[datetime]:
    """``"/Date(1700000000000)/"`` or ``"/Date(1700000000000+0530)/"``: milliseconds since the epoch (UTC)."""
    if not isinstance(value, str):
        return None
    m = _DOTNET_DATE.fullmatch(value.strip())
    if m is None:
        return None
    try:
        return datetime.fromtimestamp(int(m.group(1)) / 1000, tz=timezone.utc).astimezone(IST)
    except (OverflowError, OSError, ValueError):
        return None


def _dec(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _positive(value: Any) -> Optional[Decimal]:
    d = _dec(value)
    return d if d is not None and d > 0 else None


def parse_feed_message(text: Any) -> Optional[list]:
    """The JSON items of one text message, or None if it is not a tick message."""
    if isinstance(text, (bytes, bytearray)):
        text = text.decode("utf-8", "replace")
    if not isinstance(text, str):
        return None
    try:
        data = json.loads(text, parse_float=Decimal)
    except json.JSONDecodeError:
        return None
    if isinstance(data, dict):
        data = [data]
    return data if isinstance(data, list) else None


def tick_from_feed(item: Any, instrument: Instrument, received_at: datetime) -> Optional[MarketTick]:
    if not isinstance(item, dict) or item.get("Exch") != EXCH_NSE or item.get("ExchType") != EXCH_TYPE_CASH:
        return None
    ltp = _positive(item.get("LastRate"))
    ts = parse_tick_time(item.get("TickDt"))
    if ltp is None or ts is None:
        return None
    vol = _dec(item.get("TotalQty"))
    volume = int(vol) if vol is not None and vol >= 0 and vol == vol.to_integral_value() else None
    bid, ask = _positive(item.get("BidRate")), _positive(item.get("OffRate"))
    if bid is not None and ask is not None and bid > ask:
        bid = ask = None
    try:
        return MarketTick(instrument, ltp, ts, received_at, volume=volume, bid=bid, ask=ask)
    except DomainValidationError:
        return None


def token_of(item: Any) -> Optional[str]:
    tok = item.get("Token") if isinstance(item, dict) else None
    if isinstance(tok, bool) or tok is None:
        return None
    s = str(tok)
    return s if s.isdigit() else None


def parse_history_time(value: Any) -> Optional[datetime]:
    """Historical candle time: ISO-8601 (``2026-12-07T09:15:00``); naive times are IST."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=IST)


def parse_history_row(row: Any, instrument: Instrument) -> Optional[Candle]:
    if not isinstance(row, (list, tuple)) or len(row) < 6:
        return None
    start = parse_history_time(row[0])
    o, h, l, c, v = (_dec(x) for x in row[1:6])
    if start is None or None in (o, h, l, c, v) or v != v.to_integral_value():
        return None
    try:
        return Candle(instrument, start, start + timedelta(minutes=1), o, h, l, c, int(v))
    except (DomainValidationError, ValueError):
        return None


# ---------------------------------------------------------------- history (REST)
class FivePaisaHistory(QuoteSource):
    """Warm-up candles from 5paisa's historical API. Snapshot quotes are not offered: use the stream."""

    def __init__(self, client: Any, instruments: Sequence[ResolvedInstrument], *,
                 sleep: Callable[[float], None] = _time.sleep) -> None:
        self._client = client
        self._token_of = {r.instrument.instrument_id: r.token for r in instruments}
        self._sleep = sleep
        self.dropped_rows = 0

    def fetch_ticks(self, instruments: Sequence[Instrument]) -> list[MarketTick]:
        raise NotImplementedError("5paisa market data is streamed only (feed.source must be websocket)")

    def fetch_intraday_candles(self, instrument: Instrument, start: datetime, end: datetime) -> list[Candle]:
        token = self._token_of[instrument.instrument_id]
        first: date = start.astimezone(IST).date()
        last: date = end.astimezone(IST).date()
        rows = self._client.historical_candles(token, "1m", first.isoformat(), last.isoformat())
        self._sleep(0.5)  # stay well under the API rate limit
        out = []
        for row in rows or []:
            c = parse_history_row(row, instrument)
            if c is None:
                self.dropped_rows += 1
                log.warning("dropped unparseable 5paisa candle row for %s", instrument.symbol)
                continue
            if start <= c.start and c.end <= end:
                out.append(c)
        return sorted(out, key=lambda c: c.start)


# ---------------------------------------------------------------- live stream
class FivePaisaFeed:
    """Maintains one subscribed 5paisa market-feed WebSocket; reconnects with backoff.

    ``connect_info`` is called on every (re)connect and returns ``(url, client_code)``
    (``lambda: (client.feed_url(), client.client_code)``).
    """

    def __init__(
        self,
        connect_info: Callable[[], tuple[str, str]],
        instruments: Sequence[ResolvedInstrument],
        clock: Clock,
        on_tick: Callable[[MarketTick], None],
        *,
        on_status: Callable[[bool, str], None] = lambda connected, why: None,
        app_factory: Optional[Callable[..., Any]] = None,
        max_backoff: float = 30.0,
        sleep: Callable[[float], None] = _time.sleep,
    ) -> None:
        if not instruments:
            raise ValueError("no instruments to stream")
        if len(instruments) > MAX_SCRIPS:
            raise ValueError(f"at most {MAX_SCRIPS} scrips per feed connection")
        self._connect_info = connect_info
        self._by_token = {r.token: r.instrument for r in instruments}
        self._clock = clock
        self._on_tick = on_tick
        self._on_status = on_status
        self._app_factory = app_factory
        self._max_backoff = max_backoff
        self._sleep = sleep
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._app: Any = None
        self._client_code = ""
        self.connected = False
        self.connects = 0
        self.dropped_packets = 0
        self.last_error = ""

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("stream already started")
        self._thread = threading.Thread(target=self._run, name="fivepaisa-ws", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        app = self._app
        if app is not None:
            try:
                app.close()
            except Exception:  # noqa: BLE001 - best effort on shutdown
                pass
        if self._thread is not None:
            self._thread.join(timeout)

    def _make_app(self) -> Any:
        url, self._client_code = self._connect_info()  # url carries the access token: never logged
        kwargs = dict(on_open=self._handle_open, on_message=self._handle_message,
                      on_error=self._handle_error, on_close=self._handle_close)
        if self._app_factory is not None:
            return self._app_factory(url, **kwargs)
        import websocket  # websocket-client; lazy so the offline suite doesn't need it

        logging.getLogger("websocket").setLevel(logging.CRITICAL)  # its errors can echo the URL (token)
        return websocket.WebSocketApp(url, **kwargs)

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            started = _time.monotonic()
            try:
                self._app = self._make_app()
                ctx = ssl.create_default_context()
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                # Certificate and hostname verification stay ON.
                self._app.run_forever(sslopt={"context": ctx}, ping_interval=10, ping_timeout=8, reconnect=0)
            except Exception as exc:  # noqa: BLE001 - keep the stream thread alive
                self.last_error = f"{type(exc).__name__}"
                log.error("5paisa market-data stream crashed: %s", self.last_error)
            self._set_connected(False, self.last_error or "connection closed")
            if self._stop.is_set():
                break
            if _time.monotonic() - started > 60:
                backoff = 1.0
            log.warning("5paisa market-data stream down; reconnecting in %.0fs", backoff)
            self._sleep(backoff)
            backoff = min(backoff * 2, self._max_backoff)

    def _set_connected(self, value: bool, why: str) -> None:
        if value != self.connected:
            self.connected = value
            try:
                self._on_status(value, why)
            except Exception:  # noqa: BLE001
                log.exception("stream status callback failed")

    # -------------------------------------------------------------- callbacks
    def _handle_open(self, app: Any) -> None:
        self.connects += 1
        self.last_error = ""
        app.send(subscribe_message(self._client_code, list(self._by_token)))
        self._set_connected(True, f"subscribed {len(self._by_token)} scrips")

    def _handle_message(self, app: Any, message: Any) -> None:
        received = self._clock.now()
        items = parse_feed_message(message)
        if items is None:
            self._drop(f"non-JSON message: {str(message)[:120]!r}")
            return
        for item in items:
            tok = token_of(item)
            inst = self._by_token.get(tok) if tok is not None else None
            tick = tick_from_feed(item, inst, received) if inst is not None else None
            if tick is None:
                self._drop("unparseable tick")
                continue
            self._on_tick(tick)

    def _drop(self, why: str) -> None:
        self.dropped_packets += 1
        if self.dropped_packets <= 5 or self.dropped_packets % 1000 == 0:
            log.warning("dropped 5paisa feed message: %s (total %d)", why, self.dropped_packets)

    def _handle_error(self, app: Any, error: Any) -> None:
        status = getattr(error, "status_code", None)
        # Only the type and HTTP status: the error text can contain the URL, which carries the token.
        self.last_error = f"{type(error).__name__}" + (f": HTTP {status}" if status is not None else "")
        log.error("5paisa market-data stream error: %s", self.last_error)

    def _handle_close(self, app: Any, *args: Any) -> None:
        self._set_connected(False, "connection closed")


def start_fivepaisa_feed(client: Any, resolved: Sequence[ResolvedInstrument], clock: Clock, *,
                         on_status: Optional[Callable[[bool, str], None]] = None,
                         app_factory: Optional[Callable[..., Any]] = None) -> tuple[StreamingQuoteSource, FivePaisaFeed]:
    """The ``QuoteSource`` the runner polls, fed by a started ``FivePaisaFeed`` (history via REST)."""
    source = StreamingQuoteSource(FivePaisaHistory(client, resolved))

    def status(connected: bool, why: str) -> None:
        source.set_connected(connected, why)
        if on_status is not None:
            on_status(connected, why)

    feed = FivePaisaFeed(lambda: (client.feed_url(), client.client_code), resolved, clock, source.push,
                         on_status=status, app_factory=app_factory)
    feed.start()
    return source, feed


__all__ = ["FivePaisaFeed", "FivePaisaHistory", "start_fivepaisa_feed", "subscribe_message", "tick_from_feed",
           "parse_feed_message", "parse_tick_time", "parse_history_row", "token_of"]
