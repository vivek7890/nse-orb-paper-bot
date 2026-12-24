"""Live state snapshot for monitoring (the dashboard reads it; nothing in the bot does).

``runs/<date>/state.json`` is rewritten atomically (temp file + ``os.replace``)
every couple of seconds while the bot runs, and once more when it stops. A
reader therefore always sees a complete JSON document. Writing it can never
affect trading: failures are logged (once) and ignored.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from .journal import _default

log = logging.getLogger(__name__)

STATE_FILE = "state.json"
STATE_VERSION = 1


def write_state_file(path: Path, state: dict[str, Any]) -> None:
    """Atomically replace ``path`` with ``state`` as JSON. Raises OSError on failure."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": STATE_VERSION, **state}, fh, default=_default)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


__all__ = ["STATE_FILE", "STATE_VERSION", "write_state_file"]
