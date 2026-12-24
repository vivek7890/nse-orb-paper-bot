"""Trade log: every trade, one row per event, in files a person and the dashboard can read.

    <trades dir>/
      trades.csv               append-only event log (one OPEN row at entry, one row at exit); open in Excel
      trades.json              every trade, current state, as a JSON array (source of truth)
      daily/YYYY-MM-DD.json    that day's trades (by entry date, IST)
      summary/monthly.json     monthly aggregates + since-inception totals
      summary/weekly.json      ISO-week aggregates + since-inception totals

Where: ``data/trades/`` for the default single-bot layout, ``data/<tenant>/trades/``
for a tenant, otherwise ``<journal_dir>/trades/`` (``trades_dir_for``).

Writing: JSON files are replaced atomically (temp file + rename), so a reader
never sees half a file; the CSV is only ever appended to and fsynced. If
trades.json is missing but trades.csv exists, the state is rebuilt from the
CSV (the last row of each trade wins). A trades.json that cannot be read is
an error, never silently replaced.

Numbers: money and prices are decimal strings (``"1012.60"``), never floats.
``pnl`` is net of estimated charges (``charges`` column); ``pnl_pct`` is
``pnl / capital_used * 100``; ``capital_used`` is ``entry_price * quantity``.

Status: OPEN, then one of TARGET_HIT, SL_HIT, SQUAREDOFF (from ``exit_reason``
TARGET / STOP_LOSS / SQUARE_OFF), or CLOSED for any other exit.

Summaries (``summarize``, ``period_summaries``):
* ``win_rate``: % of closed trades that hit their target (TARGET_HIT), as specified.
  ``profitable_rate`` is the % of closed trades with pnl > 0, shown alongside.
* ``avg_rr``: average realised R multiple, ``(exit - entry) / (entry - stop)``.
  ``avg_planned_rr``: average ``(target - entry) / (entry - stop)``.
* ``consistency_score`` (Sharpe-like): mean daily P&L / sample standard
  deviation of daily P&L, over trading days in the period; ``None`` with fewer
  than 2 days or no variation. Not annualised, no risk-free rate.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import statistics
import tempfile
import threading
from collections import OrderedDict, defaultdict
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from ..domain.validation import IST

log = logging.getLogger(__name__)

TRADE_FIELDS = (
    "trade_id", "date", "symbol", "entry_time", "entry_price", "quantity", "stop_loss", "target",
    "exit_time", "exit_price", "exit_reason", "pnl", "pnl_pct", "capital_used", "broker", "mode",
    "order_id_entry", "order_id_exit", "strategy", "opening_range_high", "opening_range_low", "breakout_time",
    "trade_duration_minutes", "status", "charges",
)
CSV_FIELDS = ("event", "recorded_at") + TRADE_FIELDS
TIME_FIELDS = ("entry_time", "exit_time", "breakout_time")
DECIMAL_FIELDS = ("entry_price", "stop_loss", "target", "exit_price", "pnl", "pnl_pct", "capital_used",
                  "opening_range_high", "opening_range_low", "trade_duration_minutes", "charges")

OPEN, CLOSED, SQUAREDOFF, SL_HIT, TARGET_HIT = "OPEN", "CLOSED", "SQUAREDOFF", "SL_HIT", "TARGET_HIT"
STATUSES = (OPEN, CLOSED, SQUAREDOFF, SL_HIT, TARGET_HIT)
EXIT_STATUS = {"TARGET": TARGET_HIT, "STOP_LOSS": SL_HIT, "SQUARE_OFF": SQUAREDOFF}
DEFAULT_LAYOUT_JOURNAL = "runs"
_CENT = Decimal("0.01")


class TradeLogError(ValueError):
    pass


# ------------------------------------------------------------------ helpers
def trades_dir_for(journal_dir: str | Path) -> Path:
    """data/trades for the default layout (journal in ./runs), else <journal_dir>/trades (tenants: data/<id>/trades)."""
    return Path("data") / "trades" if str(journal_dir) == DEFAULT_LAYOUT_JOURNAL else Path(journal_dir) / "trades"


def exit_reason_from(rationale: str) -> str:
    """Map an exit signal's rationale to TARGET / STOP_LOSS / SQUARE_OFF / OTHER."""
    r = (rationale or "").lower()
    if r.startswith("target hit"):
        return "TARGET"
    if r.startswith("stop hit"):
        return "STOP_LOSS"
    if "square-off" in r or "square off" in r or "squareoff" in r:
        return "SQUARE_OFF"
    return "OTHER"


def _dec(v: Any) -> Optional[Decimal]:
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _money(d: Decimal) -> Decimal:
    return d.quantize(_CENT, rounding=ROUND_HALF_UP)


def _price_str(v: Any, name: str, *, required: bool = False, positive: bool = True) -> Optional[str]:
    d = _dec(v)
    if d is None:
        if required or (v not in (None, "")):
            raise TradeLogError(f"{name} must be a number, got {v!r}")
        return None
    if positive and d <= 0:
        raise TradeLogError(f"{name} must be positive, got {v!r}")
    return format(d.normalize(), "f")  # "1000", "1012.6": never exponent notation


def _time(v: Any, name: str, *, required: bool = False) -> Optional[datetime]:
    if v is None or v == "":
        if required:
            raise TradeLogError(f"{name} is required")
        return None
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v)
        except ValueError:
            raise TradeLogError(f"{name}: not an ISO date-time: {v!r}") from None
    if not isinstance(v, datetime) or v.tzinfo is None:
        raise TradeLogError(f"{name} must be a timezone-aware datetime")
    return v.astimezone(IST)


def _iso(v: Optional[datetime]) -> Optional[str]:
    return v.isoformat() if v is not None else None


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _csv_cell(field: str, value: Any) -> str:
    if value is None:
        return ""
    if field in TIME_FIELDS or field == "recorded_at":
        return datetime.fromisoformat(value).astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")  # Excel-friendly, IST
    return str(value)


def _from_csv_row(row: Mapping[str, str]) -> dict:
    rec: dict[str, Any] = {}
    for f in TRADE_FIELDS:
        v = row.get(f, "")
        if v == "":
            rec[f] = None
        elif f in TIME_FIELDS:
            rec[f] = datetime.strptime(v, "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST).isoformat()
        elif f == "quantity":
            rec[f] = int(v)
        else:
            rec[f] = v
    return rec


# ------------------------------------------------------------------ summaries (pure)
def _closed(trades: Iterable[Mapping]) -> list[Mapping]:
    return [t for t in trades if t.get("status") != OPEN]


def _rate(n: int, d: int) -> Optional[str]:
    return str(_money(Decimal(n) * 100 / d)) if d else None


def _mean(values: list[Decimal]) -> Optional[str]:
    return str(_money(sum(values, Decimal(0)) / len(values))) if values else None


def _is_short(rec: Mapping) -> bool:
    """A trade is a short when its stop is above entry, or its target below entry."""
    entry, stop, target = (_dec(rec.get(k)) for k in ("entry_price", "stop_loss", "target"))
    if entry is None:
        return False
    if stop is not None and stop > entry:
        return True
    return target is not None and target < entry


def summarize(trades: Iterable[Mapping]) -> dict:
    """Totals for a set of trades: counts, win rate (target hits), P&L, average R multiples."""
    trades = list(trades)
    closed = _closed(trades)
    pnls = [_dec(t.get("pnl")) or Decimal(0) for t in closed]
    r_multiples, planned = [], []
    for t in closed:
        entry, stop, exit_, target = (_dec(t.get(k)) for k in ("entry_price", "stop_loss", "exit_price", "target"))
        if entry is not None and stop is not None and entry != stop:
            sgn = 1 if entry > stop else -1
            risk = abs(entry - stop)
            if exit_ is not None:
                r_multiples.append((exit_ - entry) * sgn / risk)
            if target is not None:
                planned.append((target - entry) * sgn / risk)
    wins = sum(1 for t in closed if t.get("status") == TARGET_HIT)
    return {
        "trades": len(trades),
        "open_trades": len(trades) - len(closed),
        "closed_trades": len(closed),
        "target_hits": wins,
        "stop_hits": sum(1 for t in closed if t.get("status") == SL_HIT),
        "squared_off": sum(1 for t in closed if t.get("status") == SQUAREDOFF),
        "win_rate": _rate(wins, len(closed)),
        "profitable_rate": _rate(sum(1 for p in pnls if p > 0), len(closed)),
        "total_pnl": str(_money(sum(pnls, Decimal(0)))),
        "avg_pnl": _mean(pnls),
        "avg_rr": _mean(r_multiples),
        "avg_planned_rr": _mean(planned),
    }


def _daily_pnl(trades: Iterable[Mapping]) -> "OrderedDict[str, Decimal]":
    days: dict[str, Decimal] = defaultdict(Decimal)
    for t in _closed(trades):
        days[t["date"]] += _dec(t.get("pnl")) or Decimal(0)
    return OrderedDict(sorted(days.items()))


def consistency_score(daily: list[Decimal]) -> Optional[str]:
    if len(daily) < 2:
        return None
    sd = statistics.stdev(daily)
    if sd == 0:
        return None
    return str(_money(statistics.mean(daily) / sd))


def _period_key(day: str, kind: str) -> str:
    d = date.fromisoformat(day)
    if kind == "monthly":
        return f"{d.year:04d}-{d.month:02d}"
    y, w, _ = d.isocalendar()
    return f"{y:04d}-W{w:02d}"


def period_summaries(trades: Iterable[Mapping], kind: str) -> dict:
    """Per month ("monthly") or ISO week ("weekly"), plus totals since inception."""
    if kind not in ("monthly", "weekly"):
        raise ValueError("kind must be monthly or weekly")
    trades = list(trades)
    groups: dict[str, list[Mapping]] = defaultdict(list)
    for t in trades:
        groups[_period_key(t["date"], kind)].append(t)
    out, cumulative = [], Decimal(0)
    for key in sorted(groups):
        ts = groups[key]
        daily = _daily_pnl(ts)
        s = summarize(ts)
        cumulative += _dec(s["total_pnl"]) or Decimal(0)
        best = max(daily.items(), key=lambda kv: kv[1]) if daily else None
        worst = min(daily.items(), key=lambda kv: kv[1]) if daily else None
        out.append({
            "period": key, **s, "trading_days": len(daily),
            "best_day": {"date": best[0], "pnl": str(_money(best[1]))} if best else None,
            "worst_day": {"date": worst[0], "pnl": str(_money(worst[1]))} if worst else None,
            "consistency_score": consistency_score(list(daily.values())),
            "total_pnl_since_inception": str(_money(cumulative)),
        })
    daily_all = _daily_pnl(trades)
    best = max(daily_all.items(), key=lambda kv: kv[1]) if daily_all else None
    worst = min(daily_all.items(), key=lambda kv: kv[1]) if daily_all else None
    inception = {**summarize(trades), "trading_days": len(daily_all),
                 "first_day": next(iter(daily_all), None),
                 "best_day": {"date": best[0], "pnl": str(_money(best[1]))} if best else None,
                 "worst_day": {"date": worst[0], "pnl": str(_money(worst[1]))} if worst else None,
                 "consistency_score": consistency_score(list(daily_all.values()))}
    return {"kind": kind, "since_inception": inception, "periods": out}


# ------------------------------------------------------------------ reading (no writes; for the dashboard)
def load_daily_trades(trades_dir: str | Path, day: date) -> tuple[list[dict], str]:
    """(trades, problem). A missing file is not a problem: it means no trades that day."""
    path = Path(trades_dir) / "daily" / f"{day.isoformat()}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], ""
    except (OSError, ValueError) as exc:
        return [], f"cannot read {path}: {type(exc).__name__}"
    if not isinstance(data, list) or not all(isinstance(t, dict) for t in data):
        return [], f"{path}: not a list of trades"
    return data, ""


# ------------------------------------------------------------------ the log
class TradeLog:
    """Thread-safe recorder for one bot (one tenant). See the module docstring for the files."""

    def __init__(self, root: str | Path, *, now: Callable[[], datetime] = lambda: datetime.now(IST)) -> None:
        self.root = Path(root)
        self._now = now
        self._lock = threading.Lock()
        self.csv_path = self.root / "trades.csv"
        self.json_path = self.root / "trades.json"
        self._trades: "OrderedDict[str, dict]" = OrderedDict()
        self.root.mkdir(parents=True, exist_ok=True)
        self._load()

    # ---------------------------------------------------------------- loading
    def _load(self) -> None:
        if self.json_path.exists():
            try:
                data = json.loads(self.json_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise TradeLogError(f"{self.json_path} is unreadable ({type(exc).__name__}); fix or move it "
                                    f"(it can be rebuilt from trades.csv by removing it)") from None
            if not isinstance(data, list) or not all(isinstance(t, dict) and t.get("trade_id") for t in data):
                raise TradeLogError(f"{self.json_path}: expected a JSON array of trades")
            self._trades = OrderedDict((t["trade_id"], t) for t in data)
            self._check_csv_header()
        elif self.csv_path.exists():
            self._check_csv_header()
            with open(self.csv_path, newline="", encoding="utf-8") as fh:
                for row in csv.DictReader(fh):
                    rec = _from_csv_row(row)
                    self._trades[rec["trade_id"]] = rec  # last event of each trade wins
            log.warning("trades.json missing: rebuilt %d trades from %s", len(self._trades), self.csv_path)
            self._write_json_files({t["date"] for t in self._trades.values()})

    def _check_csv_header(self) -> None:
        if not self.csv_path.exists() or self.csv_path.stat().st_size == 0:
            return
        with open(self.csv_path, newline="", encoding="utf-8") as fh:
            header = next(csv.reader(fh), [])
        if tuple(header) != CSV_FIELDS:
            raise TradeLogError(f"{self.csv_path} has different columns than this version writes; "
                                f"move it aside to start a new file")

    # ---------------------------------------------------------------- writing
    def _append_csv(self, event: str, rec: Mapping) -> None:
        new = not self.csv_path.exists() or self.csv_path.stat().st_size == 0
        row = {"event": event, "recorded_at": _csv_cell("recorded_at", self._now().isoformat())}
        row.update({f: _csv_cell(f, rec.get(f)) for f in TRADE_FIELDS})
        with open(self.csv_path, "a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
            if new:
                w.writeheader()
            w.writerow(row)
            fh.flush()
            os.fsync(fh.fileno())

    def _write_json_files(self, days: Iterable[str]) -> None:
        trades = list(self._trades.values())
        _atomic_write_json(self.json_path, trades)
        for day in days:
            _atomic_write_json(self.root / "daily" / f"{day}.json", [t for t in trades if t["date"] == day])
        generated = self._now().isoformat()
        for kind in ("monthly", "weekly"):
            _atomic_write_json(self.root / "summary" / f"{kind}.json",
                               {"generated_at": generated, **period_summaries(trades, kind)})

    def _commit(self, event: str, rec: dict) -> dict:
        self._trades[rec["trade_id"]] = rec
        self._append_csv(event, rec)
        self._write_json_files([rec["date"]])
        return dict(rec)

    # ---------------------------------------------------------------- API
    def open_trade(self, trade: Mapping[str, Any]) -> dict:
        """Record an entry fill. Required: trade_id, symbol, entry_time, entry_price, quantity.

        Optional: stop_loss, target, broker, mode, order_id_entry, strategy, opening_range_high/low,
        breakout_time. A trade_id that was already recorded is rejected (TradeLogError).
        """
        trade_id = trade.get("trade_id")
        if not isinstance(trade_id, str) or not trade_id.strip():
            raise TradeLogError("trade_id is required")
        symbol = trade.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            raise TradeLogError("symbol is required")
        qty = trade.get("quantity")
        if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
            raise TradeLogError(f"quantity must be a positive whole number, got {qty!r}")
        entry_time = _time(trade.get("entry_time"), "entry_time", required=True)
        entry = _price_str(trade.get("entry_price"), "entry_price", required=True)
        rec = {f: None for f in TRADE_FIELDS}
        rec.update(
            trade_id=trade_id.strip(), date=entry_time.date().isoformat(), symbol=symbol.strip().upper(),
            entry_time=_iso(entry_time), entry_price=entry, quantity=qty,
            stop_loss=_price_str(trade.get("stop_loss"), "stop_loss"),
            target=_price_str(trade.get("target"), "target"),
            capital_used=str(_money(Decimal(entry) * qty)),
            broker=trade.get("broker"), mode=(str(trade.get("mode") or "PAPER")).upper(),
            order_id_entry=trade.get("order_id_entry"), strategy=str(trade.get("strategy") or "ORB").upper(),
            opening_range_high=_price_str(trade.get("opening_range_high"), "opening_range_high"),
            opening_range_low=_price_str(trade.get("opening_range_low"), "opening_range_low"),
            breakout_time=_iso(_time(trade.get("breakout_time"), "breakout_time")),
            status=OPEN,
        )
        if rec["mode"] not in ("PAPER", "LIVE"):
            raise TradeLogError(f"mode must be PAPER or LIVE, got {rec['mode']!r}")
        with self._lock:
            if rec["trade_id"] in self._trades:
                raise TradeLogError(f"duplicate trade_id {rec['trade_id']!r}")
            return self._commit("OPEN", rec)

    def update_entry(self, trade_id: str, quantity: int, entry_price: Any) -> dict:
        """A further entry fill (partial fills): new total quantity and average entry price."""
        with self._lock:
            rec = self._get_open(trade_id)
            if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
                raise TradeLogError(f"quantity must be a positive whole number, got {quantity!r}")
            price = _price_str(entry_price, "entry_price", required=True)
            rec = {**rec, "quantity": quantity, "entry_price": price,
                   "capital_used": str(_money(Decimal(price) * quantity))}
            return self._commit("ADD", rec)

    def close_trade(self, trade_id: str, exit_price: Any, exit_reason: str, exit_time: Any, *,
                    quantity: Optional[int] = None, entry_price: Any = None, charges: Any = None,
                    order_id_exit: Optional[str] = None) -> dict:
        """Record the exit. ``exit_reason``: TARGET, STOP_LOSS, SQUARE_OFF or anything else (status CLOSED).

        ``quantity`` / ``entry_price`` override the recorded entry (final figures from the position
        tracker); ``charges`` are subtracted from the P&L.
        """
        exit_t = _time(exit_time, "exit_time", required=True)
        price = _price_str(exit_price, "exit_price", required=True)
        reason = (exit_reason or "OTHER").strip().upper()
        fee = _dec(charges) if charges is not None else Decimal(0)
        if fee is None or fee < 0:
            raise TradeLogError(f"charges must be a non-negative number, got {charges!r}")
        with self._lock:
            rec = dict(self._get_open(trade_id))
            if quantity is not None:
                if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
                    raise TradeLogError(f"quantity must be a positive whole number, got {quantity!r}")
                rec["quantity"] = quantity
            if entry_price is not None:
                rec["entry_price"] = _price_str(entry_price, "entry_price", required=True)
            entry_t = datetime.fromisoformat(rec["entry_time"])
            if exit_t < entry_t:
                raise TradeLogError("exit_time precedes entry_time")
            entry, qty = Decimal(rec["entry_price"]), rec["quantity"]
            capital = _money(entry * qty)
            gross = (entry - Decimal(price)) * qty if _is_short(rec) else (Decimal(price) - entry) * qty
            pnl = _money(gross - fee)
            rec.update(
                exit_time=_iso(exit_t), exit_price=price, exit_reason=reason, charges=str(_money(fee)),
                pnl=str(pnl), capital_used=str(capital),
                pnl_pct=str(_money(pnl * 100 / capital)) if capital else None,
                order_id_exit=order_id_exit if order_id_exit is not None else rec.get("order_id_exit"),
                trade_duration_minutes=str((Decimal((exit_t - entry_t).total_seconds()) / 60).quantize(Decimal("0.1"))),
                status=EXIT_STATUS.get(reason, CLOSED),
            )
            return self._commit("CLOSE", rec)

    def _get_open(self, trade_id: str) -> dict:
        rec = self._trades.get(trade_id)
        if rec is None:
            raise TradeLogError(f"unknown trade_id {trade_id!r}")
        if rec["status"] != OPEN:
            raise TradeLogError(f"trade {trade_id!r} is already closed ({rec['status']})")
        return rec

    def get_trade(self, trade_id: str) -> Optional[dict]:
        with self._lock:
            rec = self._trades.get(trade_id)
            return dict(rec) if rec else None

    def get_trades_on(self, day: date) -> list[dict]:
        key = day.isoformat()
        with self._lock:
            return [dict(t) for t in self._trades.values() if t["date"] == key]

    def get_today_trades(self) -> list[dict]:
        return self.get_trades_on(self._now().astimezone(IST).date())

    def get_all_trades(self) -> list[dict]:
        with self._lock:
            return [dict(t) for t in self._trades.values()]

    def get_summary(self, day: Optional[date] = None) -> dict:
        """One day's totals (default today): P&L, win rate, average R multiple, counts."""
        day = day or self._now().astimezone(IST).date()
        return {"date": day.isoformat(), **summarize(self.get_trades_on(day))}

    def weekly_summary(self) -> dict:
        return period_summaries(self.get_all_trades(), "weekly")

    def monthly_summary(self) -> dict:
        return period_summaries(self.get_all_trades(), "monthly")


__all__ = ["TradeLog", "TradeLogError", "TRADE_FIELDS", "CSV_FIELDS", "STATUSES", "EXIT_STATUS", "trades_dir_for",
           "exit_reason_from", "summarize", "period_summaries", "consistency_score", "load_daily_trades"]
