#!/usr/bin/env python3
"""Close an orphaned OPEN paper trade in a daily trade log (admin tool).

Usage: python scripts/close_orphan_trade.py <trades.json> <trade_id> <exit_price> <exit_time_iso> [STOP_LOSS|TARGET|SQUARE_OFF]
Fills exit fields, charges (same ChargeModel as the paper broker), P&L and status.
Shows the result and asks before writing; backs the file up first."""
import json
import shutil
import sys
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from trading_bot.domain.enums import Side
from trading_bot.execution.paper import ChargeModel

STATUS = {"STOP_LOSS": "SL_HIT", "TARGET": "TARGET_HIT", "SQUARE_OFF": "SQUAREDOFF"}
Q = Decimal("0.01")


def main() -> int:
    if len(sys.argv) not in (5, 6):
        print(__doc__)
        return 2
    path, trade_id = Path(sys.argv[1]), sys.argv[2]
    exit_price, exit_time = Decimal(sys.argv[3]), sys.argv[4]
    reason = sys.argv[5] if len(sys.argv) == 6 else "STOP_LOSS"
    if reason not in STATUS:
        print("reason must be one of", ", ".join(STATUS))
        return 2
    trades = json.loads(path.read_text())
    t = next((x for x in trades if x["trade_id"] == trade_id), None)
    if t is None:
        print("no such trade_id in", path)
        return 1
    if t["status"] != "OPEN":
        print("trade is not OPEN (status %s); nothing to do" % t["status"])
        return 1
    qty, entry = int(t["quantity"]), Decimal(t["entry_price"])
    cm = ChargeModel()
    charges = cm.charges(Side.BUY, qty, entry) + cm.charges(Side.SELL, qty, exit_price)
    gross = (exit_price - entry) * qty
    pnl = (gross - charges).quantize(Q, ROUND_HALF_UP)
    pct = (pnl / Decimal(t["capital_used"]) * 100).quantize(Q, ROUND_HALF_UP)
    minutes = (datetime.fromisoformat(exit_time) - datetime.fromisoformat(t["entry_time"])).total_seconds() / 60
    new = dict(exit_time=exit_time, exit_price=str(exit_price), exit_reason=reason,
               pnl=str(pnl), pnl_pct=str(pct), order_id_exit="MANUAL",
               trade_duration_minutes=str(round(minutes, 1)), status=STATUS[reason], charges=str(charges))
    print(t["symbol"], "qty", qty, "entry", entry, "-> exit", exit_price, "| gross", gross)
    for k, v in new.items():
        print("  %s = %s" % (k, v))
    if input("write this? [y/N] ").strip().lower() != "y":
        print("not written")
        return 0
    shutil.copy2(path, str(path) + ".bak")
    t.update(new)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(trades, indent=2) + "\n")
    tmp.replace(path)
    print("written; backup at", str(path) + ".bak")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
