"""Emergency kill-switch interface.

Provides the interface, an in-process latch and a file-triggered latch used by the risk
engine to block new orders. It does NOT cancel open orders, flatten
positions, contact a broker, or persist across restarts. Those behaviours
are future work requiring owner approval (see docs/SECURITY.md).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Optional

from ..domain.validation import require_aware


class KillSwitch(ABC):
    @abstractmethod
    def is_engaged(self) -> bool: ...

    @abstractmethod
    def engage(self, reason: str, at: datetime) -> None:
        """Engage. Must be idempotent and must never fail closed->open."""

    @abstractmethod
    def reset(self, authorised_by: str, reason: str, at: datetime) -> None:
        """Disengage. Requires an explicit, attributable human decision."""

    @property
    @abstractmethod
    def reason(self) -> Optional[str]: ...


class InMemoryKillSwitch(KillSwitch):
    """Latching, process-local switch. Offline/test use only."""

    def __init__(self) -> None:
        self._engaged = False
        self._reason: Optional[str] = None
        self._log: list[tuple[datetime, str]] = []

    def is_engaged(self) -> bool:
        return self._engaged

    def engage(self, reason: str, at: datetime) -> None:
        require_aware(at, "at")
        if not reason:
            raise ValueError("kill switch requires a reason")
        if not self._engaged:
            self._engaged = True
            self._reason = reason
        self._log.append((at, f"ENGAGE: {reason}"))

    def reset(self, authorised_by: str, reason: str, at: datetime) -> None:
        require_aware(at, "at")
        if not authorised_by or not reason:
            raise ValueError("reset requires authorised_by and reason")
        self._engaged = False
        self._reason = None
        self._log.append((at, f"RESET by {authorised_by}: {reason}"))

    @property
    def reason(self) -> Optional[str]:
        return self._reason

    @property
    def log(self) -> tuple[tuple[datetime, str], ...]:
        return tuple(self._log)


class FileKillSwitch(InMemoryKillSwitch):
    """Latching switch that also engages when ``path`` exists.

    Operator control for a running bot: ``touch <path>`` engages it. Once
    engaged it stays engaged for the rest of the process, even if the file is
    removed (reset still requires an explicit, attributed call).
    """

    def __init__(self, path, clock) -> None:
        super().__init__()
        from pathlib import Path

        self._path = Path(path)
        self._clock = clock

    def is_engaged(self) -> bool:
        if not self._engaged and self._path.exists():
            self.engage(f"kill file {self._path} present", self._clock.now())
        return self._engaged
