"""Minimal Angel One SmartAPI REST client (standard library only).

Scope: session login and MARKET DATA only (quotes and historical candles).
This client has NO order placement, modification or cancellation methods.
Paper trading fills are simulated locally by ``execution.paper``. Order
routes live in a separate subclass, ``orders.SmartApiTradingClient``, which
the paper runner never constructs.

Wire details (root URL, routes, headers, login body, Bearer prefix) are taken
from the official SDK, angel-one/smartapi-python ``SmartApi/smartConnect.py``.
The quote/candle *response* field layouts are not confirmed from that source;
they are parsed defensively in ``market_data.py`` and dropped if malformed.

Credentials come from the caller (read from environment variables by the app)
and are never logged; ``repr`` of the client is redacted.
"""

from __future__ import annotations

import json
import logging
import ssl
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Mapping, Optional

from .totp import totp

log = logging.getLogger(__name__)

ROOT_URL = "https://apiconnect.angelone.in"
ROUTES = {
    "login": "/rest/auth/angelbroking/user/v1/loginByPassword",
    "logout": "/rest/secure/angelbroking/user/v1/logout",
    "quote": "/rest/secure/angelbroking/market/v1/quote",
    "candles": "/rest/secure/angelbroking/historical/v1/getCandleData",
}

#: Error codes that mean the session token is no longer valid.
_AUTH_ERROR_CODES = frozenset({"AG8001", "AG8002", "AG8003", "AB1010", "AB1011"})
#: "Something went wrong, please try after sometime" style codes: the outcome is unknown.
_GENERIC_ERROR_CODES = frozenset({"AB1004", "AB2000"})


class SmartApiError(RuntimeError):
    def __init__(self, message: str, *, code: str = "", http_status: Optional[int] = None) -> None:
        super().__init__(f"{message} (code={code or '-'}, http={http_status or '-'})")
        self.code = code
        self.http_status = http_status

    @property
    def is_auth_error(self) -> bool:
        return self.code in _AUTH_ERROR_CODES or self.http_status in (401,)

    @property
    def outcome_unknown(self) -> bool:
        """True when the server may have acted on the request (transport error,
        5xx, unparseable body, or a generic "try again" error)."""
        if self.code in _GENERIC_ERROR_CODES:
            return True
        if self.code:
            return False
        return self.http_status is None or self.http_status >= 500 or self.http_status == 200


@dataclass(frozen=True)
class SmartApiCredentials:
    api_key: str
    client_code: str
    pin: str
    totp_secret: str = field(repr=False)

    def __repr__(self) -> str:  # never print secrets
        return f"SmartApiCredentials(client_code={self.client_code[:2]}***, api_key=***)"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "SmartApiCredentials":
        names = {
            "api_key": "ANGEL_API_KEY",
            "client_code": "ANGEL_CLIENT_CODE",
            "pin": "ANGEL_PIN",
            "totp_secret": "ANGEL_TOTP_SECRET",
        }
        missing = [v for v in names.values() if not env.get(v)]
        if missing:
            raise SmartApiError(f"missing environment variables: {', '.join(missing)}")
        return cls(**{k: env[v].strip() for k, v in names.items()})


def _mac_address() -> str:
    return ":".join(f"{(uuid.getnode() >> s) & 0xFF:02x}" for s in range(40, -1, -8))


@dataclass(frozen=True)
class StreamCredentials:
    jwt: str = field(repr=False)
    api_key: str = field(repr=False)
    client_code: str = field(repr=False)
    feed_token: str = field(repr=False)


class SmartApiClient:
    """Thread-unsafe, single-session REST client. One HTTP attempt per call."""

    _routes: Mapping[str, str] = ROUTES

    def __init__(
        self,
        credentials: SmartApiCredentials,
        *,
        root_url: str = ROOT_URL,
        timeout_seconds: float = 7.0,
        local_ip: str = "127.0.0.1",
        public_ip: str = "127.0.0.1",
        min_relogin_interval: float = 60.0,
    ) -> None:
        self.__creds = credentials
        self._root = root_url.rstrip("/")
        self._timeout = timeout_seconds
        self._local_ip = local_ip
        self._public_ip = public_ip
        self._mac = _mac_address()
        self.__jwt: Optional[str] = None
        self.__refresh: Optional[str] = None
        self.__feed: Optional[str] = None
        self._last_login = 0.0
        self._min_relogin = min_relogin_interval
        self._ssl = ssl.create_default_context()
        self._ssl.minimum_version = ssl.TLSVersion.TLSv1_2

    def __repr__(self) -> str:
        return f"SmartApiClient(root={self._root!r}, logged_in={self.__jwt is not None})"

    @property
    def is_logged_in(self) -> bool:
        return self.__jwt is not None

    # ---------------------------------------------------------------- session
    def login(self) -> None:
        body = {
            "clientcode": self.__creds.client_code,
            "password": self.__creds.pin,
            "totp": totp(self.__creds.totp_secret),
        }
        self._last_login = time.monotonic()
        data = self._call("login", body, authenticated=False)
        if not isinstance(data, dict) or not data.get("jwtToken"):
            raise SmartApiError("login response has no jwtToken")
        jwt = str(data["jwtToken"])
        self.__jwt = jwt[7:] if jwt.startswith("Bearer ") else jwt
        self.__refresh = str(data.get("refreshToken") or "") or None
        self.__feed = str(data.get("feedToken") or "") or None
        log.info("SmartAPI login ok")

    def logout(self) -> None:
        if self.__jwt is None:
            return
        try:
            self._call("logout", {"clientcode": self.__creds.client_code})
        except SmartApiError as exc:
            log.warning("SmartAPI logout failed: %s", exc)
        finally:
            self.__jwt = None
            self.__refresh = None
            self.__feed = None

    def stream_credentials(self) -> "StreamCredentials":
        """Tokens for the market-data WebSocket. Requires a prior login with a feed token."""
        if self.__jwt is None or self.__feed is None:
            raise SmartApiError("not logged in (or login returned no feedToken)")
        return StreamCredentials(self.__jwt, self.__creds.api_key, self.__creds.client_code, self.__feed)

    # ------------------------------------------------------------ market data
    def quote(self, mode: str, exchange_tokens: Mapping[str, list[str]]) -> Any:
        """POST market/v1/quote. ``mode`` is LTP, OHLC or FULL. Max 50 tokens per call."""
        return self._call_with_relogin("quote", {"mode": mode, "exchangeTokens": dict(exchange_tokens)})

    def candles(self, exchange: str, token: str, interval: str, from_: str, to: str) -> Any:
        """POST historical/v1/getCandleData. Dates are ``YYYY-MM-DD HH:MM`` IST."""
        body = {"exchange": exchange, "symboltoken": token, "interval": interval, "fromdate": from_, "todate": to}
        return self._call_with_relogin("candles", body)

    # ----------------------------------------------------------------- plumbing
    def _ensure_login(self) -> None:
        if self.__jwt is None:
            self.login()

    def _call_with_relogin(self, route: str, body: Optional[Mapping[str, Any]], *, method: str = "POST",
                           path_suffix: str = "") -> Any:
        """For idempotent requests only: one re-login and one repeat on an auth error."""
        self._ensure_login()
        try:
            return self._call(route, body, method=method, path_suffix=path_suffix)
        except SmartApiError as exc:
            if not exc.is_auth_error or time.monotonic() - self._last_login < self._min_relogin:
                raise
            log.warning("SmartAPI session rejected (%s); logging in again", exc.code)
            self.__jwt = None
            self.login()
            return self._call(route, body, method=method, path_suffix=path_suffix)

    def _headers(self, authenticated: bool) -> dict[str, str]:
        h = {
            "Content-type": "application/json",
            "Accept": "application/json",
            "X-ClientLocalIP": self._local_ip,
            "X-ClientPublicIP": self._public_ip,
            "X-MACAddress": self._mac,
            "X-PrivateKey": self.__creds.api_key,
            "X-UserType": "USER",
            "X-SourceID": "WEB",
        }
        if authenticated:
            if self.__jwt is None:
                raise SmartApiError("not logged in")
            h["Authorization"] = f"Bearer {self.__jwt}"
        return h

    def _call(self, route: str, body: Optional[Mapping[str, Any]], *, authenticated: bool = True,
              method: str = "POST", path_suffix: str = "") -> Any:
        url = self._root + self._routes[route] + path_suffix
        data = json.dumps(body).encode("utf-8") if method == "POST" else None
        req = urllib.request.Request(url, data=data, headers=self._headers(authenticated), method=method)
        status: Optional[int] = None
        try:
            with urllib.request.urlopen(req, timeout=self._timeout, context=self._ssl) as resp:
                status = resp.status
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            status = exc.code
            raw = exc.read() or b""
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SmartApiError(f"{route}: transport error {type(exc).__name__}: {exc}") from None
        try:
            payload = json.loads(raw.decode("utf-8"), parse_float=Decimal)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise SmartApiError(f"{route}: non-JSON response", http_status=status) from None
        if not isinstance(payload, dict):
            raise SmartApiError(f"{route}: unexpected response shape", http_status=status)
        if payload.get("status") is not True:
            raise SmartApiError(
                f"{route}: {payload.get('message') or 'request failed'}",
                code=str(payload.get("errorcode") or payload.get("errorCode") or ""),
                http_status=status,
            )
        return payload.get("data")
