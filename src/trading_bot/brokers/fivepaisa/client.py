"""5paisa Xstream OpenAPI REST client: TOTP login, orders, order book, positions, market-data access.

Standard library only, TLS certificate and hostname verification ON.

Endpoints, request envelopes and field names are taken from the py5paisa SDK
0.7.21.2 source (``urlconst.py``, ``py5paisa.py``, ``const.py``). The SDK
itself is not used (owner decision 2026-12-07) because it turns off TLS
verification for every request, swallows every exception into ``None``
(so a rejected order and a timed-out one look the same), builds requests in
a shared module-level dict that is never cleared (fields leak from one call
into the next), and prints the login request token to stdout.

Response *field names* below follow the SDK and 5paisa's published docs but
have not been seen on a live account: they are parsed defensively, and
anything unexpected raises rather than being guessed.

Every request body is built fresh::

    {"head": {"key": <user key>}, "body": {"ClientCode": <client code>, ...}}
"""

from __future__ import annotations

import base64
import json
import logging
import urllib.parse
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Mapping, Optional

from ..totp import totp

log = logging.getLogger(__name__)

ROOT_URL = "https://openapi.5paisa.com/VendorsAPI/Service1.svc"
ROUTES = {
    "totp_login": "/TOTPLogin",
    "access_token": "/GetAccessToken",
    "place_order": "/V1/PlaceOrderRequest",
    "cancel_order": "/V1/CancelOrderRequest",
    "order_book": "/V3/OrderBook",
    "positions": "/V2/NetPositionNetWise",
}
#: Sent as the ``5Paisa-API-Uid`` header on authenticated calls, as py5paisa does
#: (``urlconst.APIUID``). It is a public constant of the SDK, not a secret.
API_UID = "ka7SFqAU6SC"

#: Market-data endpoints (py5paisa ``get_feed_url`` / ``urlconst.HISTORICAL_DATA_ROUTE``).
#: The feed host is picked by the ``RedirectServer`` claim inside the access token.
FEED_URLS = {
    "A": "wss://aopenfeed.5paisa.com/feeds/api/chat?Value1=",
    "B": "wss://bopenfeed.5paisa.com/feeds/api/chat?Value1=",
    "C": "wss://openfeed.5paisa.com/feeds/api/chat?Value1=",
}
DEFAULT_FEED_URL = "wss://openfeed.5paisa.com/Feeds/api/chat?Value1="
HISTORICAL_URL = "https://openapi.5paisa.com/V2/historical"
#: Sent as ``Ocp-Apim-Subscription-Key`` on historical-data calls, as py5paisa does (``const.JWT_HEADERS``).
#: A public constant of the SDK, not a user secret.
HISTORICAL_SUBSCRIPTION_KEY = "c89fab8d895a426d9e00db380b433027"
HISTORICAL_INTERVALS = ("1m", "3m", "5m", "10m", "15m", "30m", "60m", "1d")


def jwt_claims(jwt: str) -> Optional[dict]:
    """The payload of a JWT, unverified (used for routing and expiry hints only), or None."""
    try:
        payload = jwt.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError, UnicodeDecodeError, AttributeError):
        return None
    return claims if isinstance(claims, dict) else None


def redirect_server(jwt: str) -> Optional[str]:
    """The ``RedirectServer`` claim of the access token (routing only, so the signature is not checked)."""
    value = (jwt_claims(jwt) or {}).get("RedirectServer")
    return value if isinstance(value, str) else None


#: Always required.
ENV_NAMES = {
    "user_key": "FIVEPAISA_USER_KEY",
    "encryption_key": "FIVEPAISA_ENCRYPTION_KEY",
    "user_id": "FIVEPAISA_USER_ID",
    "client_code": "FIVEPAISA_CLIENT_CODE",
    "pin": "FIVEPAISA_PIN",
}
#: Login, one of the two: the TOTP secret (automatic daily login, preferred) or today's API access token.
#: The TOTP secret wins when both are set. The access token must come from GetAccessToken (the
#: ``get_token`` helper does the browser login and the exchange); the ``JwtToken`` cookie of the
#: xstream.5paisa.com website is a different, website-session token and is rejected by the API.
TOTP_ENV = "FIVEPAISA_TOTP_SECRET"
ACCESS_TOKEN_ENV = "FIVEPAISA_ACCESS_TOKEN"
LOGIN_CHOICE = f"{TOTP_ENV} or {ACCESS_TOKEN_ENV}"
#: The app's API key as the xstream dashboard names it ("Client ID" / API Key, a long random
#: string). When set it is the API key: the login link's VendorKey, the request head ``Key`` of
#: GetAccessToken and of every API call. FIVEPAISA_USER_KEY is the older name, used when it is unset.
CLIENT_ID_ENV = "FIVEPAISA_CLIENT_ID"
USER_KEY_ENV = ENV_NAMES["user_key"]
API_KEY_CHOICE = f"{CLIENT_ID_ENV} (or {USER_KEY_ENV})"


def api_key_from(env: Mapping[str, str]) -> tuple[str, str]:
    """(variable name, value) of the API key: FIVEPAISA_CLIENT_ID if set, else FIVEPAISA_USER_KEY ("" if neither)."""
    for name in (CLIENT_ID_ENV, USER_KEY_ENV):
        value = (env.get(name) or "").strip()
        if value:
            return name, value
    return CLIENT_ID_ENV, ""


def missing_fivepaisa_env(env: Mapping[str, str]) -> list[str]:
    """Missing 5paisa variables; ``"FIVEPAISA_TOTP_SECRET or FIVEPAISA_ACCESS_TOKEN"`` when neither is set,
    ``"FIVEPAISA_CLIENT_ID (or FIVEPAISA_USER_KEY)"`` when there is no API key."""
    missing = [v for v in ENV_NAMES.values() if v != USER_KEY_ENV and not (env.get(v) or "").strip()]
    if not api_key_from(env)[1]:
        missing.insert(0, API_KEY_CHOICE)
    if not (env.get(TOTP_ENV) or "").strip() and not (env.get(ACCESS_TOKEN_ENV) or "").strip():
        missing.append(LOGIN_CHOICE)
    return missing


class FivePaisaError(RuntimeError):
    def __init__(self, message: str, *, http_status: Optional[int] = None, outcome_unknown: bool = False,
                 auth: bool = False) -> None:
        super().__init__(message)
        self.http_status = http_status
        self._unknown = outcome_unknown
        self._auth = auth

    @property
    def outcome_unknown(self) -> bool:
        """True when the server may have acted (transport error, 5xx, unreadable reply)."""
        return self._unknown

    @property
    def is_auth_error(self) -> bool:
        return self._auth or self.http_status in (401, 403)

    def __str__(self) -> str:
        return f"{self.args[0]} (http={self.http_status if self.http_status is not None else '-'})"


@dataclass(frozen=True)
class FivePaisaCredentials:
    """From the 5paisa developer portal (user key, encryption key, user id) plus login (client code, PIN) and
    either the TOTP secret or today's access token."""

    user_key: str = field(repr=False)
    encryption_key: str = field(repr=False)
    user_id: str = field(repr=False)
    client_code: str = field(repr=False)
    pin: str = field(repr=False)
    totp_secret: str = field(default="", repr=False)
    access_token: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        if not self.totp_secret and not self.access_token:
            raise FivePaisaError(f"one of {LOGIN_CHOICE} is required")
        if self.totp_secret:
            try:
                totp(self.totp_secret)
            except ValueError:
                raise FivePaisaError(f"{TOTP_ENV} is not a valid base32 TOTP secret (still the example placeholder?). "
                                     f"To log in with {ACCESS_TOKEN_ENV} instead, leave {TOTP_ENV} empty") from None

    def __repr__(self) -> str:  # never print secrets
        return f"FivePaisaCredentials(client_code={self.client_code[:2]}***, login={self.login_method})"

    @property
    def login_method(self) -> str:
        """``"totp"`` (automatic TOTP login) when the TOTP secret is set, else ``"access_token"``."""
        return "totp" if self.totp_secret else "access_token"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "FivePaisaCredentials":
        missing = missing_fivepaisa_env(env)
        if missing:
            raise FivePaisaError(f"missing environment variables: {', '.join(missing)}")
        values = {k: (env.get(v) or "").strip() for k, v in ENV_NAMES.items()}
        values["user_key"] = api_key_from(env)[1]
        return cls(**values,
                   totp_secret=(env.get(TOTP_ENV) or "").strip(), access_token=(env.get(ACCESS_TOKEN_ENV) or "").strip())


class FivePaisaClient:
    """Single-session, thread-unsafe client. One HTTP attempt per call."""

    def __init__(
        self,
        credentials: FivePaisaCredentials,
        *,
        root_url: str = ROOT_URL,
        timeout_seconds: float = 7.0,
        min_relogin_interval: float = 60.0,
        urlopen: Optional[Callable[..., Any]] = None,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.__creds = credentials
        self._root = root_url.rstrip("/")
        self._timeout = timeout_seconds
        self._min_relogin = min_relogin_interval
        self._urlopen = urlopen or urllib.request.urlopen
        self._wall_clock = wall_clock
        self.__token: Optional[str] = None
        self._client_code = credentials.client_code
        self._last_login = 0.0
        self._ssl = _tls_context()

    def __repr__(self) -> str:
        return f"FivePaisaClient(root={self._root!r}, logged_in={self.__token is not None})"

    @property
    def is_logged_in(self) -> bool:
        return self.__token is not None

    # ---------------------------------------------------------------- session
    def login(self) -> None:
        """With the TOTP secret: TOTPLogin (client code + current TOTP + PIN) -> request token -> GetAccessToken.
        Without it: use FIVEPAISA_ACCESS_TOKEN as is (no network call), refusing one that has already expired."""
        c = self.__creds
        if c.login_method == "access_token":
            self._use_access_token()
            return
        self._last_login = time.monotonic()
        self.__token = None
        step1 = self._post("totp_login", {"head": {"Key": c.user_key},
                                          "body": {"Email_ID": c.client_code, "TOTP": totp(c.totp_secret), "PIN": c.pin}},
                           authenticated=False)
        request_token = step1.get("RequestToken")
        if step1.get("Status") != 0 or not isinstance(request_token, str) or not request_token:
            raise FivePaisaError(f"login refused: {step1.get('Message') or 'no request token'}", auth=True)
        token, client_code = exchange_request_token(
            c.user_key, c.encryption_key, c.user_id, request_token, root_url=self._root, urlopen=self._urlopen,
            timeout_seconds=self._timeout, ssl_context=self._ssl)
        self.__token = token
        self._client_code = client_code or c.client_code
        log.info("5paisa login ok")

    def _use_access_token(self) -> None:
        c = self.__creds
        self.__token = None
        claims = jwt_claims(c.access_token)
        if claims is None:
            raise FivePaisaError(f"{ACCESS_TOKEN_ENV} does not look like a 5paisa access token (a JWT)", auth=True)
        exp = claims.get("exp")
        if isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp <= self._wall_clock():
            when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(exp))
            raise FivePaisaError(f"{ACCESS_TOKEN_ENV} expired at {when}: get today's with "
                                 f"`python -m trading_bot.brokers.fivepaisa.get_token`", auth=True)
        self.__token = c.access_token
        self._client_code = c.client_code
        log.info("5paisa: using %s (daily token, no TOTP login)", ACCESS_TOKEN_ENV)

    def _relogin_after_auth_error(self) -> None:
        """A rejected session: log in again with TOTP; a pasted daily token cannot be renewed here."""
        if self.__creds.login_method == "access_token":
            self.__token = None
            raise FivePaisaError(f"5paisa rejected {ACCESS_TOKEN_ENV} (expired, revoked, or not an API access "
                                 f"token): paste today's token from `python -m trading_bot.brokers.fivepaisa.get_token`",
                                 auth=True)
        log.warning("5paisa session rejected; logging in again")
        self.login()

    def logout(self) -> None:
        """Forgets the access token. (py5paisa has no logout call; the token expires at day end.)"""
        self.__token = None

    # ------------------------------------------------------------------ calls
    def place_order(self, fields: Mapping[str, Any]) -> dict[str, Any]:
        """Returns the response body. Never re-logs-in and repeats."""
        return self._post("place_order", self._envelope(fields))

    def cancel_order(self, exch_order_id: str) -> dict[str, Any]:
        return self._post("cancel_order", self._envelope({"ExchOrderID": exch_order_id}))

    def order_book(self) -> list:
        return self._read("order_book", "OrderBookDetail")

    def positions(self) -> list:
        return self._read("positions", "NetPositionDetail")

    # ------------------------------------------------------------ market data
    @property
    def client_code(self) -> str:
        return self._client_code

    def feed_url(self) -> str:
        """The market-feed WebSocket URL for this session. It embeds the access token: never log it."""
        if self.__token is None:
            raise FivePaisaError("not logged in", auth=True)
        base = FEED_URLS.get(redirect_server(self.__token) or "", DEFAULT_FEED_URL)
        return f"{base}{self.__token}|{self._client_code}"

    def historical_candles(self, scrip_code: str, interval: str, from_date: str, to_date: str) -> list:
        """Rows ``[time, open, high, low, close, volume]`` for NSE cash ``scrip_code``, dates ``YYYY-MM-DD``.

        Read-only, so one re-login and one repeat on an auth error (at most once a minute).
        """
        if interval not in HISTORICAL_INTERVALS:
            raise ValueError(f"interval must be one of {HISTORICAL_INTERVALS}")
        if not str(scrip_code).isdigit():
            raise ValueError(f"scrip code {scrip_code!r} is not numeric")
        query = urllib.parse.urlencode({"from": from_date, "end": to_date})
        url = f"{HISTORICAL_URL}/N/C/{scrip_code}/{interval}?{query}"
        if self.__token is None:
            self.login()
        try:
            return self._candles(self._get(url))
        except FivePaisaError as exc:
            if not exc.is_auth_error or time.monotonic() - self._last_login < self._min_relogin:
                raise
            self._relogin_after_auth_error()
            return self._candles(self._get(url))

    @staticmethod
    def _candles(reply: Any) -> list:
        data = reply.get("data") if isinstance(reply, dict) else None
        rows = data.get("candles") if isinstance(data, dict) else None
        if rows is None and isinstance(data, dict):
            return []
        if not isinstance(rows, list):
            raise FivePaisaError("historical: no data.candles list in reply")
        return rows

    def _get(self, url: str) -> Any:
        if self.__token is None:
            raise FivePaisaError("not logged in", auth=True)
        req = urllib.request.Request(url, headers={"Accept": "application/json",
                                                   "Authorization": f"Bearer {self.__token}",
                                                   "Ocp-Apim-Subscription-Key": HISTORICAL_SUBSCRIPTION_KEY},
                                     method="GET")
        try:
            with self._urlopen(req, timeout=self._timeout, context=self._ssl) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, b""
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise FivePaisaError(f"historical: transport error {type(exc).__name__}") from None
        if status >= 400:
            raise FivePaisaError(f"historical: HTTP {status}", http_status=status, auth=status == 401)
        try:
            return json.loads(raw.decode("utf-8"), parse_float=Decimal)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise FivePaisaError("historical: non-JSON response", http_status=status) from None

    # --------------------------------------------------------------- plumbing
    def _envelope(self, fields: Mapping[str, Any]) -> dict[str, Any]:
        if self.__token is None:
            raise FivePaisaError("not logged in", auth=True)
        return {"head": {"key": self.__creds.user_key}, "body": {"ClientCode": self._client_code, **fields}}

    def _read(self, route: str, key: str) -> list:
        """Idempotent reads: one re-login and one repeat on an auth error (at most once a minute)."""
        if self.__token is None:
            self.login()
        try:
            return self._list(route, key, self._post(route, self._envelope({})))
        except FivePaisaError as exc:
            if not exc.is_auth_error or time.monotonic() - self._last_login < self._min_relogin:
                raise
            self._relogin_after_auth_error()
            return self._list(route, key, self._post(route, self._envelope({})))

    @staticmethod
    def _list(route: str, key: str, body: dict[str, Any]) -> list:
        if key not in body:
            msg = str(body.get("Message") or "")
            raise FivePaisaError(f"{route}: no {key} in reply ({msg[:200]})", auth="token" in msg.lower())
        rows = body[key]
        if rows is None and body.get("Status") == 0:
            return []
        if not isinstance(rows, list):
            raise FivePaisaError(f"{route}: {key} is not a list")
        return rows

    def _post(self, route: str, payload: Mapping[str, Any], *, authenticated: bool = True) -> dict[str, Any]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if authenticated:
            if self.__token is None:
                raise FivePaisaError("not logged in", auth=True)
            headers["Authorization"] = f"Bearer {self.__token}"
            headers["5Paisa-API-Uid"] = API_UID
        return _post_json(self._urlopen, self._ssl, self._timeout, self._root, route, payload, headers)


def _tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _post_json(urlopen: Callable[..., Any], ctx: ssl.SSLContext, timeout: float, root: str, route: str,
               payload: Mapping[str, Any], headers: Mapping[str, str]) -> dict[str, Any]:
    """One POST; returns the reply's ``body`` object. Raises FivePaisaError (never returns None)."""
    req = urllib.request.Request(root + ROUTES[route], data=json.dumps(payload).encode("utf-8"),
                                 headers=dict(headers), method="POST")
    status: Optional[int] = None
    try:
        with urlopen(req, timeout=timeout, context=ctx) as resp:
            status = resp.status
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read() or b""
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise FivePaisaError(f"{route}: transport error {type(exc).__name__}", outcome_unknown=True) from None
    if status is not None and status >= 400:
        raise FivePaisaError(f"{route}: HTTP {status}", http_status=status, outcome_unknown=status >= 500)
    try:
        reply = json.loads(raw.decode("utf-8"), parse_float=Decimal)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise FivePaisaError(f"{route}: non-JSON response", http_status=status, outcome_unknown=True) from None
    body = reply.get("body") if isinstance(reply, dict) else None
    if not isinstance(body, dict):
        raise FivePaisaError(f"{route}: reply has no body object", http_status=status, outcome_unknown=True)
    return body


def exchange_request_token(user_key: str, encryption_key: str, user_id: str, request_token: str, *,
                           root_url: str = ROOT_URL, urlopen: Optional[Callable[..., Any]] = None,
                           timeout_seconds: float = 7.0,
                           ssl_context: Optional[ssl.SSLContext] = None) -> tuple[str, Optional[str]]:
    """``GetAccessToken``: a RequestToken (from TOTPLogin, or from the browser login's redirect) ->
    (API access token, client code). This access token is what every API call sends as
    ``Authorization: Bearer``; it is valid for the rest of the day."""
    if not isinstance(request_token, str) or not request_token.strip():
        raise FivePaisaError("empty request token", auth=True)
    body = _post_json(urlopen or urllib.request.urlopen, ssl_context or _tls_context(), timeout_seconds,
                      root_url.rstrip("/"), "access_token",
                      {"head": {"Key": user_key},
                       "body": {"RequestToken": request_token.strip(), "EncryKey": encryption_key, "UserId": user_id}},
                      {"Content-Type": "application/json", "Accept": "application/json"})
    token = body.get("AccessToken")
    if body.get("Message") != "Success" or not isinstance(token, str) or not token:
        raise FivePaisaError(f"access token refused: {body.get('Message') or 'no access token'}", auth=True)
    code = body.get("ClientCode")
    return token, (str(code) if code else None)


__all__ = ["FivePaisaClient", "FivePaisaCredentials", "FivePaisaError", "ROUTES", "ROOT_URL", "API_UID", "ENV_NAMES",
           "TOTP_ENV", "ACCESS_TOKEN_ENV", "exchange_request_token", "CLIENT_ID_ENV", "api_key_from", "LOGIN_CHOICE", "missing_fivepaisa_env", "jwt_claims",
           "FEED_URLS", "DEFAULT_FEED_URL", "HISTORICAL_URL", "redirect_server"]
