"""Resolve NSE cash-equity symbols to SmartAPI tokens and tick sizes.

Source: Angel One's public instrument master
``OpenAPIScripMaster.json``. Verified record fields: ``token``, ``symbol``
(``RELIANCE-EQ``), ``name``, ``lotsize``, ``exch_seg`` and ``tick_size``,
which is in **paise** (``"10.000000"`` == Rs 0.10). Tick sizes differ per
stock, so the default Rs 0.05 must not be assumed.

The master (~37 MB) is cached per calendar day under ``cache_dir``.
"""

from __future__ import annotations

import json
import logging
import urllib.request
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable, Optional

from ...domain.enums import Exchange, Segment
from ...domain.models import Instrument

log = logging.getLogger(__name__)

MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"


@dataclass(frozen=True)
class ResolvedInstrument:
    instrument: Instrument
    token: str


def _from_record(symbol: str, rec: dict) -> ResolvedInstrument:
    try:
        tick = Decimal(str(rec["tick_size"])) / 100
        lot = int(Decimal(str(rec.get("lotsize") or "1")))
    except (KeyError, InvalidOperation, ValueError) as exc:
        raise ValueError(f"{symbol}: malformed master record") from exc
    if tick <= 0:
        raise ValueError(f"{symbol}: master tick_size is not positive")
    token = str(rec["token"])
    if not token.isdigit():
        raise ValueError(f"{symbol}: master token {token!r} is not numeric")
    inst = Instrument(symbol, Exchange.NSE, Segment.CASH_EQUITY, tick_size=tick.normalize(), lot_size=lot)
    return ResolvedInstrument(inst, token)


def resolve_from_records(symbols: Iterable[str], records: Iterable[dict]) -> list[ResolvedInstrument]:
    wanted = {f"{s}-EQ": s for s in symbols}
    found: dict[str, ResolvedInstrument] = {}
    for rec in records:
        if rec.get("exch_seg") != "NSE":
            continue
        sym = wanted.get(rec.get("symbol", ""))
        if sym is not None:
            found[sym] = _from_record(sym, rec)
    missing = [s for s in wanted.values() if s not in found]
    if missing:
        raise ValueError(f"symbols not found as NSE -EQ in instrument master: {missing}")
    return [found[s] for s in wanted.values()]


def load_master(cache_dir: Path, today: date, *, url: str = MASTER_URL, timeout: float = 60.0) -> list[dict]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / f"scripmaster-{today.isoformat()}.json"
    if not path.exists():
        log.info("downloading instrument master")
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            raw = resp.read()
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(raw)
        tmp.replace(path)
        for old in cache_dir.glob("scripmaster-*.json"):
            if old != path:
                old.unlink(missing_ok=True)
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, list):
        raise ValueError("instrument master is not a JSON list")
    return data


def resolve(symbols: list[str], cache_dir: Path, today: date,
            overrides: Optional[dict[str, ResolvedInstrument]] = None) -> list[ResolvedInstrument]:
    overrides = overrides or {}
    need = [s for s in symbols if s not in overrides]
    resolved = {r.instrument.symbol: r for r in resolve_from_records(need, load_master(cache_dir, today))} if need else {}
    resolved.update(overrides)
    return [resolved[s] for s in symbols]
