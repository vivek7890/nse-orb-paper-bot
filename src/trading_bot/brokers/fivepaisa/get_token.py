"""Get today's 5paisa API access token through 5paisa's browser login (no TOTP secret needed).

    PYTHONPATH=src .venv/bin/python -m trading_bot.brokers.fivepaisa.get_token --env-file .env --write
    PYTHONPATH=src .venv/bin/python -m trading_bot.brokers.fivepaisa.get_token --tenant-id alice --write

Default (``--paste``): the script prints the login link; you open it and log in; 5paisa sends
the browser to ``http://127.0.0.1:8765/callback?RequestToken=...`` where nothing is listening,
so the page fails to load, but the address bar has the token; you paste that address back.
``--callback`` runs a one-shot server on that address instead, so no copy/paste is needed.
(Existing 5paisa apps cannot change their registered redirect URL; the login page uses the
``ResponseURL`` passed in the link, and requires one.)

Why a helper: the ``JwtToken`` cookie of xstream.5paisa.com is the *website's* session
token. The API wants the access token that ``GetAccessToken`` issues for your API key
(py5paisa ``get_oauth_session`` / ``get_totp_session`` both end there and then send it
as ``Authorization: Bearer <AccessToken>``), so the cookie is rejected.

What it does (5paisa's OAuth flow, as documented in the py5paisa README and
implemented by 5paisa's own login page script):

1. Builds ``https://dev-openapi.5paisa.com/WebVendorLogin/VLogin/Index?VendorKey=<FIVEPAISA_CLIENT_ID>
   &ResponseURL=http://127.0.0.1:<port>/callback&state=<random>``.
2. You log in there yourself (client code, OTP/TOTP, PIN). Nothing you type passes through this script.
3. 5paisa redirects the browser to ``<ResponseURL>?RequestToken=..&state=..``. You paste that
   address (default), or with ``--callback`` a one-shot server on 127.0.0.1 catches it. A
   ``state`` that does not match this run is refused.
4. The request token (valid for about 30 seconds) is exchanged at once with
   ``GetAccessToken`` (user key, encryption key, user id) for the API access token.
5. Prints ``FIVEPAISA_ACCESS_TOKEN=...`` and its expiry, or with ``--write`` puts it into the
   env file (file stays chmod 600; nothing is printed).

Needs FIVEPAISA_CLIENT_ID (the API key; FIVEPAISA_USER_KEY if unset), FIVEPAISA_ENCRYPTION_KEY,
FIVEPAISA_USER_ID. Leave
FIVEPAISA_TOTP_SECRET empty, or the bot logs in with TOTP and ignores the token.
"""

from __future__ import annotations

import argparse
import html
import os
import secrets
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Callable, Mapping, Optional
from urllib.parse import parse_qs, urlencode, urlsplit

from .client import (ACCESS_TOKEN_ENV, API_KEY_CHOICE, TOTP_ENV, FivePaisaError, api_key_from,
                     exchange_request_token, jwt_claims)

LOGIN_URL = "https://dev-openapi.5paisa.com/WebVendorLogin/VLogin/Index"
DEFAULT_PORT = 8765
NEEDED = ("FIVEPAISA_ENCRYPTION_KEY", "FIVEPAISA_USER_ID")
MIN_USER_KEY_LENGTH = 16


def check_user_key(user_key: str, name: str = "FIVEPAISA_CLIENT_ID") -> None:
    """The API key (xstream "Client ID" / API Key, a long random string such as 32 characters) is the
    login link's VendorKey, the request head ``Key`` of GetAccessToken and of every API call. A short
    value is almost certainly the app *name* (e.g. NSEBOT), which 5paisa does not accept."""
    if len(user_key) < MIN_USER_KEY_LENGTH or not user_key.isalnum():
        raise SystemExit(
            f"{name} is {len(user_key)} characters long: that looks like the app name, not its API key. "
            f"Set FIVEPAISA_CLIENT_ID to the API Key from the xstream dashboard (a long random string).")


def login_url(user_key: str, response_url: str, state: str) -> str:
    return f"{LOGIN_URL}?{urlencode({'VendorKey': user_key, 'ResponseURL': response_url, 'state': state})}"


def token_from_redirect(text: str, expected_state: Optional[str]) -> str:
    """The RequestToken from a redirected URL (or a bare token). The state must match when present."""
    text = (text or "").strip()
    if not text:
        raise ValueError("nothing pasted")
    if "RequestToken" not in text and "requesttoken" not in text.lower() and "://" not in text and "?" not in text:
        return text  # a bare token
    query = {k.lower(): v for k, v in parse_qs(urlsplit(text).query or text.lstrip("?")).items()}
    token = (query.get("requesttoken") or [""])[0].strip()
    if not token:
        raise ValueError("no RequestToken in that address (login declined or not finished?)")
    state = (query.get("state") or [""])[0]
    if expected_state is not None and state and not secrets.compare_digest(state, expected_state):
        raise ValueError("state does not match this login attempt; start again")
    return token


def handle_callback(path: str, expected_state: str) -> tuple[int, str, Optional[str]]:
    """(HTTP status, page text, request token or None) for one request to the local callback server."""
    parts = urlsplit(path)
    if parts.path != "/callback":
        return 404, "Not found.", None
    query = {k.lower(): v for k, v in parse_qs(parts.query).items()}
    state = (query.get("state") or [""])[0]
    if not state or not secrets.compare_digest(state, expected_state):
        return 400, "This login response does not belong to the running get_token. Start it again.", None
    token = (query.get("requesttoken") or [""])[0].strip()
    if not token:
        return 400, "5paisa sent no RequestToken (login declined?). Start get_token again.", None
    return 200, "Logged in. You can close this tab and go back to the terminal.", token


def wait_for_callback(port: int, expected_state: str, timeout: float) -> Optional[str]:
    """Serve 127.0.0.1:<port>/callback until a valid redirect arrives or ``timeout`` passes."""
    got: dict[str, str] = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            status, text, token = handle_callback(self.path, expected_state)
            body = f"<!doctype html><meta charset=utf-8><title>5paisa login</title><p>{html.escape(text)}</p>".encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)
            if token:
                got["token"] = token
                done.set()

        def log_message(self, *args) -> None:  # the request line carries the token: never log it
            pass

    server = HTTPServer(("127.0.0.1", port), Handler)
    server.timeout = 0.5
    deadline = time.monotonic() + timeout
    try:
        while not done.is_set() and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    return got.get("token")


def write_env_value(path: Path, key: str, value: str) -> None:
    """Set ``key=value`` in an env file (replace the line or append), atomically, keeping it chmod 600."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    out, done = [], False
    for line in lines:
        if line.split("=", 1)[0].strip() == key and not line.lstrip().startswith("#"):
            if not done:
                out.append(f"{key}={value}")
                done = True
            continue
        out.append(line)
    if not done:
        out.append(f"{key}={value}")
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent if str(path.parent) else ".")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(out) + "\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _expiry_text(token: str) -> str:
    exp = (jwt_claims(token) or {}).get("exp")
    if isinstance(exp, (int, float)) and not isinstance(exp, bool):
        return time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(exp))
    return "unknown (no exp claim)"


def _load_env(args: argparse.Namespace) -> tuple[Mapping[str, str], Optional[Path]]:
    from ...app.cli import read_env_file  # refuses env files readable by group/others
    from ...tenants import Tenant, TenantError

    if args.tenant_id:
        try:
            path = Tenant.at(args.tenant_id, args.config_dir).env_path
        except TenantError as exc:
            raise SystemExit(str(exc)) from None
    elif args.env_file:
        path = Path(args.env_file)
    else:
        path = Path(".env") if Path(".env").exists() else None
    env: dict[str, str] = dict(os.environ) if not args.tenant_id else {}
    if path is not None:
        if not path.is_file():
            raise SystemExit(f"{path} not found")
        env.update(read_env_file(path))
    return env, path


def main(argv: Optional[list[str]] = None, *, open_browser: Callable[[str], bool] = webbrowser.open,
         prompt: Callable[[str], str] = input, wait: Callable[[int, str, float], Optional[str]] = wait_for_callback,
         urlopen=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m trading_bot.brokers.fivepaisa.get_token",
                                 description="Log in to 5paisa in your browser and get today's API access token.")
    ap.add_argument("--env-file", help="env file with the FIVEPAISA_* keys (default: .env if present)")
    ap.add_argument("--tenant-id", help="use config/<id>.env")
    ap.add_argument("--config-dir", default="config")
    ap.add_argument("--write", action="store_true", help=f"write {ACCESS_TOKEN_ENV} into that env file instead of printing it")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"local callback port (default {DEFAULT_PORT})")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--paste", action="store_true",
                      help="(default) print the login link; after logging in, paste the address the browser lands "
                           "on (it contains RequestToken=...)")
    mode.add_argument("--callback", action="store_true",
                      help="instead, open the browser and catch the redirect with a one-shot server on 127.0.0.1")
    ap.add_argument("--redirect-url", help="ResponseURL to send (default: http://127.0.0.1:<port>/callback)")
    ap.add_argument("--vendor-key", metavar="KEY|client-code",
                    help="VendorKey for the login link only (default: the API key). 'client-code' uses "
                         "FIVEPAISA_CLIENT_CODE. GetAccessToken still sends the API key.")
    ap.add_argument("--open", action="store_true", help="paste mode: also open the link in the default browser")
    ap.add_argument("--no-browser", action="store_true", help="callback mode: print the link instead of opening it")
    ap.add_argument("--timeout", type=float, default=300.0, help="seconds to wait for the login (default 300)")
    args = ap.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        raise SystemExit("--port must be within 1024..65535")

    env, env_path = _load_env(args)
    key_name, api_key = api_key_from(env)
    missing = ([] if api_key else [API_KEY_CHOICE]) + [k for k in NEEDED if not (env.get(k) or "").strip()]
    if missing:
        raise SystemExit(f"missing {', '.join(missing)} (from the 5paisa developer portal)")
    if args.write and env_path is None:
        raise SystemExit("--write needs an env file (--env-file or --tenant-id)")
    check_user_key(api_key, key_name)

    state = secrets.token_urlsafe(16)
    callback = f"http://127.0.0.1:{args.port}/callback"
    response_url = args.redirect_url or callback
    vendor_key = api_key
    if args.vendor_key:
        vendor_key = ((env.get("FIVEPAISA_CLIENT_CODE") or "").strip() if args.vendor_key == "client-code"
                      else args.vendor_key.strip())
        if not vendor_key:
            raise SystemExit("--vendor-key client-code needs FIVEPAISA_CLIENT_CODE")
    url = login_url(vendor_key, response_url, state)
    use_callback = args.callback and not args.redirect_url

    try:
        if not use_callback:  # paste mode (default): nothing listens on the callback address
            print("1. Open this link in your browser and log in to 5paisa (client code, OTP/TOTP, PIN):",
                  file=sys.stderr)
            print(f"   {url}", file=sys.stderr)
            if args.open:
                open_browser(url)
            print("2. The browser then goes to a page that does not load (\"can't connect\" / blank). That is "
                  "expected.\n3. Copy the whole address from the address bar (it contains RequestToken=...) and "
                  "paste it here.\n   Be quick: the RequestToken is only valid for about 30 seconds.", file=sys.stderr)
            request_token = token_from_redirect(prompt("Address: "), state)
        else:
            print("Log in to 5paisa in the browser window (client code, OTP/TOTP, PIN).", file=sys.stderr)
            if args.no_browser or not open_browser(url):
                print(f"Open this link:\n  {url}", file=sys.stderr)
            print(f"Waiting for 5paisa to send the browser back to {callback} ...", file=sys.stderr)
            request_token = wait(args.port, state, args.timeout)
            if request_token is None:
                raise SystemExit("no login response arrived. If 5paisa sent you to a different page "
                                 "(your app's registered redirect URL), run again without --callback and paste it.")
    except ValueError as exc:
        raise SystemExit(str(exc)) from None

    try:
        token, client_code = exchange_request_token(
            api_key, env["FIVEPAISA_ENCRYPTION_KEY"].strip(),
            env["FIVEPAISA_USER_ID"].strip(), request_token, urlopen=urlopen)
    except FivePaisaError as exc:
        raise SystemExit(f"GetAccessToken failed: {exc}. The request token is only valid for about 30 seconds; "
                         f"run again and finish the login promptly.") from None

    expires = _expiry_text(token)
    configured = (env.get("FIVEPAISA_CLIENT_CODE") or "").strip()
    if client_code and configured and client_code != configured:
        print(f"note: 5paisa says client code {client_code}, the env file has FIVEPAISA_CLIENT_CODE={configured}",
              file=sys.stderr)
    if (env.get(TOTP_ENV) or "").strip():
        print(f"note: {TOTP_ENV} is set, so the bot logs in with TOTP and ignores this token. Empty it to use the "
              f"token.", file=sys.stderr)
    if args.write:
        write_env_value(env_path, ACCESS_TOKEN_ENV, token)
        print(f"{ACCESS_TOKEN_ENV} written to {env_path} (expires {expires}). Restart the bot.", file=sys.stderr)
    else:
        print(f"Access token for client {client_code or configured or '?'}, expires {expires}. Paste into your env file:",
              file=sys.stderr)
        print(f"{ACCESS_TOKEN_ENV}={token}")
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["login_url", "token_from_redirect", "handle_callback", "wait_for_callback", "write_env_value", "main"]
