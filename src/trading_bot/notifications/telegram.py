"""Operator alerts (entry, exit, errors) via a Telegram bot.

Alerts must never affect trading: ``notify`` only enqueues and returns; a
daemon thread sends. Failures are logged (without the bot token) and dropped.
The queue is bounded; when full, new alerts are dropped and counted.

Credentials come from the environment: ``TELEGRAM_BOT_TOKEN`` and
``TELEGRAM_CHAT_ID``. If either is missing, alerts are disabled.
"""

from __future__ import annotations

import json
import logging
import queue
import ssl
import threading
import time as _time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from typing import Callable, Mapping, Optional

log = logging.getLogger(__name__)

API_ROOT = "https://api.telegram.org"
_MAX_LEN = 4000  # Telegram limit is 4096 characters


class Notifier(ABC):
    """Alerts with the same ``dedupe_key`` are sent at most once per ``min_repeat_seconds``."""

    def __init__(self, *, min_repeat_seconds: float = 300.0,
                 monotonic: Callable[[], float] = _time.monotonic) -> None:
        self._min_repeat = min_repeat_seconds
        self._monotonic = monotonic
        self._last_sent: dict[str, float] = {}
        self.suppressed = 0

    def notify(self, kind: str, text: str, *, dedupe_key: Optional[str] = None) -> None:
        """Queue an alert. ``kind`` is entry | exit | error | info. Never raises."""
        try:
            if dedupe_key is not None:
                now = self._monotonic()
                last = self._last_sent.get(dedupe_key)
                if last is not None and now - last < self._min_repeat:
                    self.suppressed += 1
                    return
                self._last_sent[dedupe_key] = now
            self._deliver(kind, text)
        except Exception:  # noqa: BLE001 - alerts must never break trading
            log.exception("could not queue alert")

    @abstractmethod
    def _deliver(self, kind: str, text: str) -> None: ...

    def close(self, timeout: float = 10.0) -> None:
        """Flush pending alerts (best effort)."""


class NullNotifier(Notifier):
    def _deliver(self, kind: str, text: str) -> None:
        pass


class RecordingNotifier(Notifier):
    """Keeps alerts in memory (tests, dry runs). Uses the runner's clock-free dedupe by default."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.messages: list[tuple[str, str]] = []

    def _deliver(self, kind: str, text: str) -> None:
        self.messages.append((kind, text))

    def kinds(self) -> list[str]:
        return [k for k, _ in self.messages]


_ICON = {"entry": "🟢", "exit": "🔴", "error": "⚠️", "info": "ℹ️"}


class TelegramNotifier(Notifier):
    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        *,
        prefix: str = "",
        min_repeat_seconds: float = 300.0,
        timeout: float = 10.0,
        max_queue: int = 200,
        urlopen: Callable[..., object] = urllib.request.urlopen,
        monotonic: Callable[[], float] = _time.monotonic,
        sleep: Callable[[float], None] = _time.sleep,
        start: bool = True,
    ) -> None:
        super().__init__(min_repeat_seconds=min_repeat_seconds, monotonic=monotonic)
        if not bot_token or not chat_id:
            raise ValueError("bot token and chat id are required")
        self.__url = f"{API_ROOT}/bot{bot_token}/sendMessage"
        self._chat_id = str(chat_id)
        self._prefix = prefix
        self._timeout = timeout
        self._urlopen = urlopen
        self._sleep = sleep
        self._q: queue.Queue[Optional[str]] = queue.Queue(maxsize=max_queue)
        self._ssl = ssl.create_default_context()
        self.sent = 0
        self.failed = 0
        self.dropped = 0
        self._thread: Optional[threading.Thread] = None
        if start:
            self._thread = threading.Thread(target=self._worker, name="telegram", daemon=True)
            self._thread.start()

    def __repr__(self) -> str:
        return f"TelegramNotifier(chat_id=***{self._chat_id[-3:]})"

    def _deliver(self, kind: str, text: str) -> None:
        msg = f"{_ICON.get(kind, '')} {self._prefix}{text}".strip()[:_MAX_LEN]
        try:
            self._q.put_nowait(msg)
        except queue.Full:
            self.dropped += 1

    def close(self, timeout: float = 10.0) -> None:
        if self._thread is None:
            return
        try:
            self._q.put(None, timeout=1.0)
        except queue.Full:
            pass
        self._thread.join(timeout)
        self._thread = None

    def _worker(self) -> None:
        while True:
            msg = self._q.get()
            if msg is None:
                return
            self.send_now(msg)

    def send_now(self, text: str) -> bool:
        """Send one message synchronously (also used by ``check``). Returns success."""
        body = json.dumps({"chat_id": self._chat_id, "text": text, "disable_web_page_preview": True}).encode()
        for attempt in range(3):
            req = urllib.request.Request(self.__url, data=body, method="POST",
                                         headers={"Content-Type": "application/json"})
            try:
                with self._urlopen(req, timeout=self._timeout, context=self._ssl) as resp:  # type: ignore[attr-defined]
                    resp.read()
                self.sent += 1
                return True
            except urllib.error.HTTPError as exc:
                retry_after = 0.0
                if exc.code == 429:
                    try:
                        retry_after = float(json.loads(exc.read() or b"{}").get("parameters", {}).get("retry_after", 1))
                    except (ValueError, AttributeError):
                        retry_after = 1.0
                    if attempt < 2:
                        self._sleep(min(retry_after, 30.0))
                        continue
                # str(HTTPError) does not include the URL (which contains the token).
                log.warning("telegram alert failed: HTTP %s", exc.code)
                break
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                reason = getattr(exc, "reason", exc)
                log.warning("telegram alert failed: %s", type(reason).__name__)
                if attempt < 2:
                    self._sleep(2.0 * (attempt + 1))
                    continue
                break
        self.failed += 1
        return False


def notifier_from_env(env: Mapping[str, str], *, prefix: str = "") -> Notifier:
    token = (env.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = (env.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat:
        log.info("Telegram alerts disabled (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set)")
        return NullNotifier()
    log.info("Telegram alerts enabled")
    return TelegramNotifier(token, chat, prefix=prefix)
