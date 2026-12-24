"""Append-only JSON-lines journal of everything the bot decides and does."""

from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Optional


def _default(o: Any) -> Any:
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    if isinstance(o, Enum):
        return o.value
    if is_dataclass(o) and not isinstance(o, type):
        return asdict(o)
    if isinstance(o, (set, frozenset, tuple)):
        return list(o)
    return str(o)


class Journal:
    def __init__(self, path: Optional[Path]) -> None:
        self._path = path
        self.events: list[dict] = []
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, kind: str, at: datetime, **fields: Any) -> None:
        event = {"at": at.isoformat(), "kind": kind, **fields}
        self.events.append(event)
        if self._path is not None:
            with open(self._path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, default=_default) + "\n")

    @staticmethod
    def dumps(obj: Any) -> str:
        return json.dumps(obj, default=_default, indent=2)
