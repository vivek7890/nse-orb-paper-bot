"""RFC 6238 TOTP (SHA-1, 6 digits, 30 s), as used by Angel One SmartAPI and 5paisa logins.

Standard library only so that no third-party package (e.g. pyotp) is needed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import struct
import time


def totp(secret_b32: str, *, at: float | None = None, step: int = 30, digits: int = 6) -> str:
    """Return the TOTP code for ``secret_b32`` at unix time ``at`` (default: now)."""
    if not secret_b32 or not isinstance(secret_b32, str):
        raise ValueError("TOTP secret is empty")
    cleaned = secret_b32.replace(" ", "").upper()
    cleaned += "=" * (-len(cleaned) % 8)
    try:
        key = base64.b32decode(cleaned, casefold=True)
    except Exception as exc:  # binascii.Error
        raise ValueError("TOTP secret is not valid base32") from None
    counter = int((time.time() if at is None else at) // step)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return str(code).zfill(digits)
