"""The default watchlist end to end: five symbols break out one after another, only 3 trades are taken."""

import unittest
from datetime import time
from decimal import Decimal as D

from trading_bot.runners.main import DEFAULT_WATCHLIST, build_settings

from .test_paper_runner import Harness, at, minutes


def staggered(i: int):
    """Range 09:15-09:30 = [1000, 1010]; at 1012 from 09:30 + 20*i min (breakout, entry), 1040 (target) 15 min later."""
    start = 15 + 20 * i

    def p(t):
        m = minutes(t)
        if m < 15:
            return D(1000 + 5 * (int(m) % 3)) if m >= 0 else D(1000)
        if m < start:
            return D(1005)
        if m < start + 15:
            return D(1012)
        return D(1040)
    return p


class WatchlistDayTests(unittest.TestCase):
    def test_max_three_trades_across_watchlist(self):
        defaults = build_settings()
        h = Harness({sym: staggered(i) for i, sym in enumerate(DEFAULT_WATCHLIST)}, risk=defaults.risk)
        summary = h.run()

        trades = summary["trades"]
        self.assertEqual([t["symbol"] for t in trades], list(DEFAULT_WATCHLIST[:3]))
        self.assertTrue(all(t["net"] > 0 for t in trades))
        # The 4th and 5th breakouts were signalled but refused by the daily limit.
        refused = [(e["symbol"], e["message"]) for e in h.events("outcome") if e["status"].value == "RISK_REJECTED"]
        self.assertEqual(refused, [("SBIN", "trades_per_day: 3 entries today >= limit 3"),
                                   ("TCS", "trades_per_day: 3 entries today >= limit 3")])
        self.assertEqual(summary["open_positions_at_exit"], {})

    def test_square_off_at_1515(self):
        # Breaks out but never reaches stop or target: force-closed at the 15:15 square-off.
        def flat_after(t):
            m = minutes(t)
            if m < 15:
                return D(1000 + 5 * (int(m) % 3)) if m >= 0 else D(1000)
            return D(1012) if m < 20 else D(1015)

        h = Harness({"RELIANCE": flat_after})
        self.assertEqual(h.settings.square_off_time, time(15, 15))
        summary = h.run()
        self.assertEqual(len(summary["trades"]), 1)
        self.assertGreaterEqual(summary["trades"][0]["exit_time"], at(15, 15))
        self.assertLess(summary["trades"][0]["exit_time"], at(15, 16))
        self.assertEqual(summary["open_positions_at_exit"], {})



class StateSnapshotTests(unittest.TestCase):
    """state.json: what the dashboard reads. Written during the day and once more at the end."""

    def test_snapshot_during_and_after_the_day(self):
        import json
        import tempfile
        from pathlib import Path

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_path = Path(tmp.name) / "state.json"
        h = Harness({sym: staggered(i) for i, sym in enumerate(DEFAULT_WATCHLIST)}, risk=build_settings().risk)
        h.bot._state_path = state_path
        seen = {}
        h.hooks.append((at(9, 40), lambda: seen.update(mid=json.loads(state_path.read_text()))))
        h.run()

        mid = seen["mid"]
        self.assertTrue(mid["running"])
        self.assertEqual(mid["mode"], "paper")
        self.assertEqual(mid["entries_today"], 1)
        [open_trade] = [t for t in mid["trades"] if t["status"] == "OPEN"]
        self.assertEqual((open_trade["symbol"], open_trade["stop"]), ("RELIANCE", "1000"))
        self.assertIsNotNone(open_trade["target"])
        rel = mid["watchlist"][0]
        self.assertEqual((rel["symbol"], rel["range_low"], rel["range_high"], rel["breakout"]),
                         ("RELIANCE", "1000", "1010", True))
        self.assertGreater(D(mid["risk"]["open_exposure"]), 0)

        end = json.loads(state_path.read_text())
        self.assertFalse(end["running"])
        self.assertEqual(end["stop_reason"], "square-off complete; all positions flat")
        self.assertEqual((end["entries_today"], end["max_trades_per_day"]), (3, 3))
        closed = [t for t in end["trades"] if t["status"] == "CLOSED"]
        self.assertEqual([t["symbol"] for t in closed], ["RELIANCE", "HDFCBANK", "INFY"])
        for t in closed:
            self.assertEqual(t["stop"], "1000")
            self.assertGreater(D(t["pnl"]), 0)
            self.assertGreater(D(t["exit_price"]), D(t["entry_price"]))
        r = end["risk"]
        self.assertEqual((r["max_daily_loss_pct"], r["max_risk_per_trade_pct"]), ("0.01", "0.005"))
        self.assertEqual(r["drawdown"], "0")
        self.assertEqual(D(r["equity"]) - D(r["starting_capital"]), D(r["realized_pnl"]))

    def test_unwritable_state_never_stops_trading(self):
        h = Harness({"RELIANCE": staggered(0)})
        h.bot._state_path = __import__("pathlib").Path("/proc/definitely/not/writable/state.json")
        self.assertEqual(len(h.run()["trades"]), 1)


if __name__ == "__main__":
    unittest.main()
