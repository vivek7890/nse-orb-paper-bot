"""Small, strict validation helpers used by domain models.

Design choices:
* Monetary and price values are ``Decimal``. Python ``float`` is rejected
  outright, because binary floating point silently corrupts prices such as
  0.05 * 3. Callers must pass ``Decimal``, ``int`` or a numeric ``str``.
* Every timestamp must be timezone-aware. Naive datetimes are ambiguous and
  have caused real trading incidents around session boundaries.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, TypeVar

from .errors import DomainValidationError

#: India Standard Time. IST has no daylight saving, so a fixed offset is exact
#: and avoids depending on the host's tz database.
IST = timezone(timedelta(hours=5, minutes=30), "IST")

_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:\-]{0,63}")

E = TypeVar("E", bound=Enum)


def to_decimal(value: Any, field: str) -> Decimal:
    """Convert ``value`` to a finite ``Decimal``; reject floats and bools."""
    if isinstance(value, bool) or isinstance(value, float):
        raise DomainValidationError(
            f"{field}: {type(value).__name__} is not accepted; use Decimal, int or str"
        )
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value)
        except (InvalidOperation, ValueError) as exc:
            raise DomainValidationError(f"{field}: {value!r} is not a number") from exc
    else:
        raise DomainValidationError(f"{field}: unsupported type {type(value).__name__}")
    if not result.is_finite():
        raise DomainValidationError(f"{field}: must be finite, got {result}")
    return result


def require_positive_decimal(value: Any, field: str) -> Decimal:
    result = to_decimal(value, field)
    if result <= 0:
        raise DomainValidationError(f"{field}: must be > 0, got {result}")
    return result


def require_non_negative_decimal(value: Any, field: str) -> Decimal:
    result = to_decimal(value, field)
    if result < 0:
        raise DomainValidationError(f"{field}: must be >= 0, got {result}")
    return result


def require_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DomainValidationError(f"{field}: must be int, got {type(value).__name__}")
    return value


def require_positive_int(value: Any, field: str) -> int:
    result = require_int(value, field)
    if result <= 0:
        raise DomainValidationError(f"{field}: must be > 0, got {result}")
    return result


def require_non_negative_int(value: Any, field: str) -> int:
    result = require_int(value, field)
    if result < 0:
        raise DomainValidationError(f"{field}: must be >= 0, got {result}")
    return result


def require_aware(value: Any, field: str) -> datetime:
    if not isinstance(value, datetime):
        raise DomainValidationError(f"{field}: must be datetime, got {type(value).__name__}")
    if value.tzinfo is None or value.utcoffset() is None:
        raise DomainValidationError(f"{field}: naive datetime is not allowed")
    return value


def require_identifier(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER_RE.fullmatch(value):
        raise DomainValidationError(
            f"{field}: must be 1-64 chars of [A-Za-z0-9_.:-] starting alphanumeric, got {value!r}"
        )
    return value


def require_enum(value: Any, enum_type: type[E], field: str) -> E:
    if not isinstance(value, enum_type):
        raise DomainValidationError(
            f"{field}: must be {enum_type.__name__}, got {type(value).__name__}"
        )
    return value


def require_tick_multiple(price: Decimal, tick_size: Decimal, field: str) -> None:
    if price % tick_size != 0:
        raise DomainValidationError(f"{field}: {price} is not a multiple of tick size {tick_size}")
