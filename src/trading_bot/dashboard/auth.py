"""Dashboard logins: scrypt password hashes and a failed-login limiter (stdlib only).

Create a hash (prompts twice, prints the line to paste into the env file):

    PYTHONPATH=src .venv/bin/python -m trading_bot.dashboard.auth hash
    -> DASHBOARD_PASSWORD_HASH=scrypt$16384$8$1$<salt>$<hash>

Tenants put it in config/<tenant>.env (``DASHBOARD_PASSWORD_HASH``; username
``DASHBOARD_USERNAME``, default the tenant id). The admin puts
``ADMIN_USERNAME`` and ``ADMIN_PASSWORD_HASH`` in config/_admin.env.
Plain-text passwords are never read from any file.
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import secrets
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

N, R, P = 2 ** 14, 8, 1
MIN_PASSWORD_LENGTH = 10
_B64 = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")  # noqa: E731


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def hash_password(password: str, *, salt: Optional[bytes] = None) -> str:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=N, r=R, p=P, dklen=32)
    return f"scrypt${N}${R}${P}${_B64(salt)}${_B64(dk)}"


def valid_hash(stored: object) -> bool:
    if not isinstance(stored, str):
        return False
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n, r, p = (int(x) for x in parts[1:4])
        _unb64(parts[4]), _unb64(parts[5])
    except ValueError:
        return False
    return 2 ** 10 <= n <= 2 ** 20 and 1 <= r <= 32 and 1 <= p <= 4


_DUMMY = None


def verify_password(password: str, stored: Optional[str]) -> bool:
    """Constant-time check. An unknown user or malformed hash costs the same as a real check."""
    global _DUMMY
    if not valid_hash(stored):
        if _DUMMY is None:
            _DUMMY = hash_password("dummy-password-for-timing")
        stored, ok_hash = _DUMMY, False
    else:
        ok_hash = True
    _, n, r, p, salt, dk = stored.split("$")
    try:
        got = hashlib.scrypt((password or "").encode("utf-8"), salt=_unb64(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(_unb64(dk)), maxmem=128 * 1024 * 1024)
    except ValueError:
        return False
    return hmac.compare_digest(got, _unb64(dk)) and ok_hash


@dataclass
class LoginLimiter:
    """After ``max_failures`` failures within ``window`` seconds, a key is locked for ``lockout`` seconds.

    Keys are the username and the client address, both checked, so neither guessing one account from many
    places nor many accounts from one place gets more than a few tries.
    """

    max_failures: int = 5
    window: float = 900.0
    lockout: float = 900.0
    clock: Callable[[], float] = time.monotonic
    _failures: dict[str, list[float]] = field(default_factory=dict)
    _locked_until: dict[str, float] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def locked(self, *keys: str) -> float:
        """Seconds until all of ``keys`` are unlocked (0 = allowed)."""
        now = self.clock()
        with self._lock:
            return max([self._locked_until.get(k, 0) - now for k in keys] + [0.0])

    def failed(self, *keys: str) -> None:
        now = self.clock()
        with self._lock:
            for k in keys:
                recent = [t for t in self._failures.get(k, []) if now - t < self.window] + [now]
                self._failures[k] = recent
                if len(recent) >= self.max_failures:
                    self._locked_until[k] = now + self.lockout
                    self._failures[k] = []

    def succeeded(self, *keys: str) -> None:
        with self._lock:
            for k in keys:
                self._failures.pop(k, None)


def main(argv: Optional[list[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args != ["hash"]:
        print("usage: python -m trading_bot.dashboard.auth hash", file=sys.stderr)
        return 2
    pw = getpass.getpass("New dashboard password: ")
    if pw != getpass.getpass("Repeat: "):
        print("passwords differ", file=sys.stderr)
        return 1
    try:
        h = hash_password(pw)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    print("Paste into config/<tenant>.env as DASHBOARD_PASSWORD_HASH (or config/_admin.env as ADMIN_PASSWORD_HASH):")
    print(f"DASHBOARD_PASSWORD_HASH={h}")
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["hash_password", "verify_password", "valid_hash", "LoginLimiter", "MIN_PASSWORD_LENGTH"]
