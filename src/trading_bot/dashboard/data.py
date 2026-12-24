"""Files the dashboard reads (and the one it writes), with no web framework involved.

Read: ``<journal_dir>/<YYYY-MM-DD>/state.json`` (snapshot the bot rewrites every
~2 s, see ``app/state.py``) and ``bot.log`` in the same folder.

Written: only the kill file (default ``KILL`` in the working directory, the
same file ``touch KILL`` creates). The bot's ``FileKillSwitch`` is unchanged:
creating the file engages it, and it then stays engaged for the rest of
that bot process even if the file is deleted. Deleting the file only stops
the *next* bot run from starting halted.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

from ..app.state import STATE_FILE
from ..config.settings import AppSettings
from ..domain.validation import IST

STALE_AFTER = timedelta(seconds=30)
LOG_FILE = "bot.log"


@dataclass(frozen=True)
class DashboardConfig:
    settings: AppSettings
    kill_file: Path
    stale_after: timedelta = STALE_AFTER
    market_data: str = "angel_one"  # configured source, shown while the bot is offline

    @property
    def journal_dir(self) -> Path:
        return Path(self.settings.journal_dir)

    @property
    def trades_dir(self) -> Path:
        """Where the bot's TradeLog writes (storage.trade_log.trades_dir_for)."""
        from ..storage.trade_log import trades_dir_for

        return trades_dir_for(self.settings.journal_dir)

    def day_dir(self, day: date) -> Path:
        return self.journal_dir / day.isoformat()


# ----------------------------------------------------------------------- state
def load_state(path: Path) -> tuple[Optional[dict], str]:
    """(state, problem). A missing or half-readable file is reported, never raised."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "no state file yet today"
    except OSError as exc:
        return None, f"cannot read {path}: {exc}"
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None, f"{path} is not valid JSON"
    if not isinstance(data, dict):
        return None, f"{path} has an unexpected shape"
    return data, ""


def parse_dt(v: Any) -> Optional[datetime]:
    if not isinstance(v, str) or not v:
        return None
    try:
        dt = datetime.fromisoformat(v)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=IST)


def dec(v: Any) -> Optional[Decimal]:
    if v is None or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _pid_alive(pid: Any) -> Optional[bool]:
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def bot_status(state: Optional[dict], now: datetime, stale_after: timedelta = STALE_AFTER) -> tuple[bool, str]:
    """(online, explanation). Online = the bot says it is running and wrote within ``stale_after``."""
    if state is None:
        return False, "Bot offline: no state written today"
    updated = parse_dt(state.get("updated_at"))
    if not state.get("running"):
        return False, f"Bot offline: stopped ({state.get('stop_reason') or 'finished'})"
    if updated is None:
        return False, "Bot offline: state has no timestamp"
    if _pid_alive(state.get("pid")) is False:
        return False, f"Bot offline: process {state.get('pid')} is gone (crashed or killed)"
    age = now - updated
    if age > stale_after:
        return False, f"Bot offline: no update for {int(age.total_seconds())} s"
    return True, "Bot running"


# ---------------------------------------------------------------- market phase
def session_phase(now: datetime, settings: AppSettings) -> str:
    t = now.astimezone(IST)
    if t.weekday() >= 5:
        return "Market closed (weekend)"
    open_, close = time(9, 15), time(15, 30)
    range_end = (datetime.combine(t.date(), open_) + timedelta(minutes=settings.strategy.range_minutes)).time()
    now_t = t.time()
    if now_t < open_:
        return "Pre-open (market opens 09:15)"
    if now_t < range_end:
        return f"Building opening range (09:15-{range_end:%H:%M})"
    if now_t < settings.entry_cutoff:
        return f"Entry window (new entries until {settings.entry_cutoff:%H:%M})"
    if now_t < settings.square_off_time:
        return f"No new entries; managing exits (square-off {settings.square_off_time:%H:%M})"
    if now_t < close:
        return f"Square-off from {settings.square_off_time:%H:%M}"
    return "Market closed"


# ------------------------------------------------------------------------ logs
def tail_lines(path: Path, n: int = 100, max_bytes: int = 256 * 1024) -> tuple[list[str], str]:
    """Last ``n`` lines of ``path`` (reads at most ``max_bytes`` from the end)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            chunk = fh.read()
    except FileNotFoundError:
        return [], f"no log yet ({path})"
    except OSError as exc:
        return [], f"cannot read {path}: {exc}"
    lines = chunk.decode("utf-8", "replace").splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]  # first line is probably cut
    return lines[-n:], ""


# ----------------------------------------------------------------- kill switch
def kill_file_status(path: Path) -> dict:
    try:
        st = path.stat()
    except FileNotFoundError:
        return {"present": False, "path": str(path.resolve()), "since": None, "note": ""}
    try:
        note = path.read_text(encoding="utf-8", errors="replace")[:300].strip()
    except OSError:
        note = ""
    return {"present": True, "path": str(path.resolve()),
            "since": datetime.fromtimestamp(st.st_mtime, tz=IST), "note": note}


def activate_kill(path: Path, now: datetime, who: str = "dashboard") -> None:
    """Create the kill file (idempotent). The running bot engages on its next loop."""
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(f"engaged from {who} at {now.astimezone(IST).isoformat()}\n", encoding="utf-8")
    os.replace(tmp, path)


def deactivate_kill(path: Path) -> bool:
    """Delete the kill file. Returns True if it existed. A running, engaged bot stays halted."""
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


__all__ = ["DashboardConfig", "load_state", "bot_status", "session_phase", "tail_lines", "kill_file_status",
           "activate_kill", "deactivate_kill", "parse_dt", "dec", "STALE_AFTER", "LOG_FILE", "STATE_FILE"]
