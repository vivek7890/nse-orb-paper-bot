"""Angel One SmartAPI market-data WebSocket (Smart Stream v2).

Protocol (URL, auth headers, subscribe message, binary packet layout) is
ported from the official SDK, angel-one/smartapi-python 1.5.5
``SmartApi/smartWebSocketV2.py``, and cross-checked against that SDK's own
parser in ``tests/unit/test_websocket.py``. We don't use the SDK class
because its ``connect()`` turns off TLS certificate checks
(``ssl.CERT_NONE``) and its message handler logs every raw tick to disk.

Transport is ``websocket-client`` (the SDK's own dependency), imported lazily
so the offline test suite and paper REST mode need no third-party package.

Threading: ``SmartApiTickStream.start()`` runs the socket in one daemon
thread. Parsed ``MarketTick`` objects are handed to ``on_tick`` from that
thread; the consumer (``market_data.feed.StreamingQuoteSource``) only
buffers them under a lock. No trading logic runs on the socket thread.
"""

from __future__ import annotations

import json
import logging
import ssl
import struct
import threading
import time as _time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Optional, Sequence

from ...domain.clock import Clock
from ...domain.errors import DomainValidationError
from ...domain.models import Instrument, MarketTick
from ...domain.validation import IST
from .client import StreamCredentials
from .instruments import ResolvedInstrument

log = logging.getLogger(__name__)

WS_URL = "wss://smartapisocket.angelone.in/smart-stream"
NSE_CM = 1
MODE_LTP, MODE_QUOTE, MODE_SNAP_QUOTE = 1, 2, 3
_PACKET_LEN = {MODE_LTP: 51, MODE_QUOTE: 123, MODE_SNAP_QUOTE: 379}
HEARTBEAT_SECONDS = 25  # Angel asks for a text "ping" at least every 30 s
_PAISE = Decimal(100)


def auth_headers(creds: StreamCredentials) -> dict[str, str]:
    return {
        "Authorization": creds.jwt,
        "x-api-key": creds.api_key,
        "x-client-code": creds.client_code,
        "x-feed-token": creds.feed_token,
    }


def subscribe_message(tokens: Sequence[str], mode: int = MODE_SNAP_QUOTE, correlation_id: str = "nsebot0001") -> str:
    return json.dumps({
        "correlationID": correlation_id,
        "action": 1,
        "params": {"mode": mode, "tokenList": [{"exchangeType": NSE_CM, "tokens": list(tokens)}]},
    })


def _q(b: bytes, start: int) -> int:
    return struct.unpack_from("<q", b, start)[0]


def parse_packet(data: bytes) -> Optional[dict[str, Any]]:
    """Decode one binary tick packet (modes 1-3). Returns None if it is not one."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < _PACKET_LEN[MODE_LTP]:
        return None
    mode = data[0]
    if mode not in _PACKET_LEN or len(data) < _PACKET_LEN[mode]:
        return None
    token = bytes(data[2:27]).split(b"\x00", 1)[0].decode("ascii", "replace")
    pkt: dict[str, Any] = {
        "subscription_mode": mode,
        "exchange_type": data[1],
        "token": token,
        "sequence_number": _q(data, 27),
        "exchange_timestamp": _q(data, 35),
        "last_traded_price": _q(data, 43),
    }
    if mode in (MODE_QUOTE, MODE_SNAP_QUOTE):
        pkt["volume_trade_for_the_day"] = _q(data, 67)
        pkt["high_price_of_the_day"] = _q(data, 99)
        pkt["low_price_of_the_day"] = _q(data, 107)
    if mode == MODE_SNAP_QUOTE:
        # 10 x 20-byte entries: flag(H) qty(q) price(q) orders(H). The SDK labels
        # flag==0 entries as *sell* and the rest as *buy*; we follow it, and the
        # crossed-book check below drops the quote if that is ever wrong.
        buys, sells = [], []
        for i in range(10):
            off = 147 + 20 * i
            flag = struct.unpack_from("<H", data, off)[0]
            entry = (_q(data, off + 10), _q(data, off + 2))  # (price paise, qty)
            (sells if flag == 0 else buys).append(entry)
        pkt["best_buy"] = buys
        pkt["best_sell"] = sells
    return pkt


def _best(levels: Sequence[tuple[int, int]]) -> Optional[Decimal]:
    for price, qty in levels:
        if price > 0 and qty > 0:
            return Decimal(price) / _PAISE
    return None


def _paise_or_none(value: Any) -> Optional[Decimal]:
    if isinstance(value, int) and value > 0:
        return Decimal(value) / _PAISE
    return None


def tick_from_packet(pkt: dict[str, Any], instrument: Instrument, received_at: datetime) -> Optional[MarketTick]:
    ltp_paise = pkt.get("last_traded_price")
    ts_ms = pkt.get("exchange_timestamp")
    if not isinstance(ltp_paise, int) or ltp_paise <= 0 or not isinstance(ts_ms, int) or ts_ms <= 0:
        return None
    try:
        ts = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).astimezone(IST)
    except (OverflowError, OSError, ValueError):
        return None
    vol = pkt.get("volume_trade_for_the_day")
    volume = vol if isinstance(vol, int) and vol >= 0 else None
    bid = _best(pkt.get("best_buy", ()))
    ask = _best(pkt.get("best_sell", ()))
    if bid is not None and ask is not None and bid > ask:
        bid = ask = None
    ltp = Decimal(ltp_paise) / _PAISE
    day_high = _paise_or_none(pkt.get("high_price_of_the_day"))
    day_low = _paise_or_none(pkt.get("low_price_of_the_day"))
    # sanity check: the day's range must contain the last price, else drop it (dashboard shows "-")
    if day_high is None or day_low is None or not (day_low <= ltp <= day_high):
        day_high = day_low = None
    try:
        return MarketTick(instrument, ltp, ts, received_at, volume=volume, bid=bid, ask=ask,
                          day_high=day_high, day_low=day_low)
    except DomainValidationError:
        return None


class SmartApiTickStream:
    """Maintains one subscribed WebSocket connection; reconnects with backoff."""

    def __init__(
        self,
        credentials: Callable[[], StreamCredentials],
        instruments: Sequence[ResolvedInstrument],
        clock: Clock,
        on_tick: Callable[[MarketTick], None],
        *,
        on_status: Callable[[bool, str], None] = lambda connected, why: None,
        mode: int = MODE_SNAP_QUOTE,
        url: str = WS_URL,
        app_factory: Optional[Callable[..., Any]] = None,
        max_backoff: float = 30.0,
        sleep: Callable[[float], None] = _time.sleep,
    ) -> None:
        if not instruments:
            raise ValueError("no instruments to stream")
        if len(instruments) > 1000:
            raise ValueError("Smart Stream allows at most 1000 tokens per session")
        self._credentials = credentials
        self._by_token = {r.token: r.instrument for r in instruments}
        self._clock = clock
        self._on_tick = on_tick
        self._on_status = on_status
        self._mode = mode
        self._url = url
        self._app_factory = app_factory
        self._max_backoff = max_backoff
        self._sleep = sleep
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._app: Any = None
        self.connected = False
        self.connects = 0
        self.dropped_packets = 0
        self.last_error = ""

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("stream already started")
        self._thread = threading.Thread(target=self._run, name="smartapi-ws", daemon=True)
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
        headers = auth_headers(self._credentials())
        kwargs = dict(header=headers, on_open=self._handle_open, on_data=self._handle_data,
                      on_error=self._handle_error, on_close=self._handle_close)
        if self._app_factory is not None:
            return self._app_factory(self._url, **kwargs)
        import websocket  # websocket-client; lazy so the offline suite doesn't need it

        # Its own logger dumps whole HTTP error pages; _handle_error logs a concise line instead.
        logging.getLogger("websocket").setLevel(logging.CRITICAL)
        return websocket.WebSocketApp(self._url, **kwargs)

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            started = _time.monotonic()
            try:
                self._app = self._make_app()
                ctx = ssl.create_default_context()
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                # Certificate and hostname verification stay ON (unlike the SDK).
                self._app.run_forever(sslopt={"context": ctx}, ping_interval=10, ping_timeout=8, reconnect=0)
            except Exception as exc:  # noqa: BLE001 - keep the stream thread alive
                self.last_error = f"{type(exc).__name__}: {str(exc)[:300]}"
                log.error("market-data stream crashed: %s", self.last_error)
            self._set_connected(False, self.last_error or "connection closed")
            if self._stop.is_set():
                break
            if _time.monotonic() - started > 60:
                backoff = 1.0  # it had been up for a while: reconnect quickly
            log.warning("market-data stream down; reconnecting in %.0fs", backoff)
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
        app.send(subscribe_message(list(self._by_token), self._mode))
        self._set_connected(True, f"subscribed {len(self._by_token)} tokens")
        threading.Thread(target=self._heartbeat, args=(app,), name="smartapi-ws-ping", daemon=True).start()

    def _heartbeat(self, app: Any) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            if app is not self._app or not self.connected:
                return
            try:
                app.send("ping")
            except Exception:  # noqa: BLE001 - closed socket; the run loop reconnects
                return

    def _handle_data(self, app: Any, data: Any, data_type: int, _cont: Any = None) -> None:
        if data_type != 2:  # 1 = text ("pong" or a JSON error message)
            if isinstance(data, (bytes, bytearray)):
                data = data.decode("utf-8", "replace")
            if data != "pong":
                log.warning("stream text message: %s", str(data)[:300])
            return
        received = self._clock.now()
        pkt = parse_packet(data)
        inst = self._by_token.get(pkt["token"]) if pkt is not None else None
        tick = tick_from_packet(pkt, inst, received) if pkt is not None and inst is not None else None
        if tick is None:
            self.dropped_packets += 1
            if self.dropped_packets <= 5 or self.dropped_packets % 1000 == 0:
                log.warning("dropped unparseable stream packet (total %d)", self.dropped_packets)
            return
        self._on_tick(tick)

    def _handle_error(self, app: Any, error: Any) -> None:
        text = str(error)
        status = getattr(error, "status_code", None)
        if status is not None:  # handshake rejected: keep the status and Angel's x-error-message only
            headers = getattr(error, "resp_headers", None) or {}
            text = f"HTTP {status} {headers.get('x-error-message', '')}".strip()
        self.last_error = f"{type(error).__name__}: {text[:300]}"
        log.error("market-data stream error: %s", self.last_error)

    def _handle_close(self, app: Any, *args: Any) -> None:
        self._set_connected(False, "connection closed")
