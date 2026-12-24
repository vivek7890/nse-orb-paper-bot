"""TradeLog: files, fields, validation, summaries, and its wiring into the paper bot / ExecutionService."""

import csv
import functools
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from unittest import mock

from trading_bot.app.runner import PaperTradingBot
from trading_bot.domain import IST, ManualClock
from trading_bot.notifications import RecordingNotifier
from trading_bot.runners import main as runner_main
from trading_bot.storage.trade_log import (
    CSV_FIELDS,
    TRADE_FIELDS,
    TradeLog,
    TradeLogError,
    consistency_score,
    exit_reason_from,
    load_daily_trades,
    trades_dir_for,
)

from . import test_paper_runner as tpr

DAY = date(2026, 12, 7)


def at(h, m, s=0, day=DAY):
    return datetime(day.year, day.month, day.day, h, m, s, tzinfo=IST)


def entry(trade_id="T1", symbol="RELIANCE", when=None, price="1012.6", qty=29, **extra):
    return {"trade_id": trade_id, "symbol": symbol, "entry_time": when or at(9, 35), "entry_price": price,
            "quantity": qty, "stop_loss": "1000", "target": "1037.8", "broker": "fivepaisa", "mode": "PAPER",
            "order_id_entry": "ORD-000001", "strategy": "orb", "opening_range_high": "1010",
            "opening_range_low": "1000", "breakout_time": at(9, 34, 59), **extra}


class _Dir(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "trades"
        self.now = at(16, 0)
        self.log = TradeLog(self.root, now=lambda: self.now)

    def csv_rows(self):
        with open(self.root / "trades.csv", newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))

    def json(self, rel):
        return json.loads((self.root / rel).read_text())


class OpenCloseTests(_Dir):
    def test_open_and_close_writes_csv_rows(self):
        self.log.open_trade(entry())
        rows = self.csv_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["event"], rows[0]["status"], rows[0]["trade_id"]), ("OPEN", "OPEN", "T1"))
        self.assertEqual(rows[0]["entry_time"], "2026-12-07 09:35:00")  # Excel-friendly IST
        rec = self.log.close_trade("T1", "1039.4", "TARGET", at(9, 45), charges="57.77", order_id_exit="ORD-000002")
        rows = self.csv_rows()
        self.assertEqual([r["event"] for r in rows], ["OPEN", "CLOSE"])
        close = rows[1]
        expected = {"trade_id": "T1", "date": "2026-12-07", "symbol": "RELIANCE", "entry_price": "1012.6",
                    "quantity": "29", "stop_loss": "1000", "target": "1037.8", "exit_time": "2026-12-07 09:45:00",
                    "exit_price": "1039.4", "exit_reason": "TARGET", "pnl": "719.43", "pnl_pct": "2.45",
                    "capital_used": "29365.40", "broker": "fivepaisa", "mode": "PAPER",
                    "order_id_entry": "ORD-000001", "order_id_exit": "ORD-000002", "strategy": "ORB",
                    "opening_range_high": "1010", "opening_range_low": "1000",
                    "breakout_time": "2026-12-07 09:34:59", "trade_duration_minutes": "10.0",
                    "status": "TARGET_HIT", "charges": "57.77"}
        for k, v in expected.items():
            self.assertEqual(close[k], v, k)
        self.assertEqual(tuple(rows[0].keys()), CSV_FIELDS)
        self.assertEqual(set(TRADE_FIELDS) - set(rec), set())
        self.assertEqual(rec["pnl"], "719.43")  # (1039.4 - 1012.6) * 29 - 57.77

    def test_csv_is_append_only_across_restarts(self):
        self.log.open_trade(entry())
        before = (self.root / "trades.csv").read_bytes()
        again = TradeLog(self.root, now=lambda: self.now)
        again.close_trade("T1", "995", "STOP_LOSS", at(9, 50))
        after = (self.root / "trades.csv").read_bytes()
        self.assertTrue(after.startswith(before))
        self.assertEqual(after.count(b"\n"), 3)  # header, OPEN, CLOSE

    def test_status_from_exit_reason(self):
        for i, (reason, status) in enumerate([("TARGET", "TARGET_HIT"), ("STOP_LOSS", "SL_HIT"),
                                              ("square_off", "SQUAREDOFF"), ("OTHER", "CLOSED"), ("", "CLOSED")]):
            tid = f"S{i}"
            self.log.open_trade(entry(tid))
            self.assertEqual(self.log.close_trade(tid, "1020", reason, at(10, 0))["status"], status)

    def test_exit_reason_from_rationale(self):
        self.assertEqual(exit_reason_from("target hit: 1040 >= 1037.8"), "TARGET")
        self.assertEqual(exit_reason_from("stop hit: 995 <= 1000"), "STOP_LOSS")
        self.assertEqual(exit_reason_from("square-off time"), "SQUARE_OFF")
        self.assertEqual(exit_reason_from("auto square-off at 15:15"), "SQUARE_OFF")
        self.assertEqual(exit_reason_from(""), "OTHER")

    def test_partial_entry_fills_update_quantity_and_average(self):
        self.log.open_trade(entry(qty=10, price="1000"))
        self.log.update_entry("T1", 25, "1004")
        rec = self.log.close_trade("T1", "1010", "TARGET", at(10, 0))
        self.assertEqual((rec["quantity"], rec["entry_price"], rec["capital_used"], rec["pnl"]),
                         (25, "1004", "25100.00", "150.00"))
        self.assertEqual([r["event"] for r in self.csv_rows()], ["OPEN", "ADD", "CLOSE"])


class ValidationTests(_Dir):
    def test_duplicate_trade_id_rejected(self):
        self.log.open_trade(entry())
        with self.assertRaisesRegex(TradeLogError, "duplicate trade_id 'T1'"):
            self.log.open_trade(entry(symbol="TCS"))
        with self.assertRaisesRegex(TradeLogError, "duplicate"):
            TradeLog(self.root).open_trade(entry())  # also after a restart
        self.assertEqual(len(self.csv_rows()), 1)  # nothing written for the rejected ones

    def test_bad_input_rejected_and_nothing_written(self):
        bad = [dict(trade_id=""), dict(symbol=""), dict(qty=0), dict(qty=1.5), dict(qty=True), dict(price="0"),
               dict(price="abc"), dict(when=datetime(2026, 12, 7, 9, 35)), dict(mode="DEMO"), dict(stop_loss="x")]
        for over in bad:
            with self.subTest(over), self.assertRaises(TradeLogError):
                args = {k: v for k, v in over.items() if k in ("trade_id", "symbol", "when", "price", "qty")}
                extra = {k: v for k, v in over.items() if k not in args}
                self.log.open_trade(entry(**args, **extra))
        self.assertFalse((self.root / "trades.csv").exists())

    def test_close_rules(self):
        with self.assertRaisesRegex(TradeLogError, "unknown trade_id"):
            self.log.close_trade("nope", "1", "TARGET", at(10, 0))
        self.log.open_trade(entry())
        with self.assertRaisesRegex(TradeLogError, "precedes"):
            self.log.close_trade("T1", "1020", "TARGET", at(9, 0))
        with self.assertRaises(TradeLogError):
            self.log.close_trade("T1", "1020", "TARGET", at(10, 0), charges="-1")
        self.log.close_trade("T1", "1020", "TARGET", at(10, 0))
        with self.assertRaisesRegex(TradeLogError, "already closed"):
            self.log.close_trade("T1", "1030", "TARGET", at(10, 5))


class FileTests(_Dir):
    def test_daily_file_has_correct_date(self):
        # 23:45 UTC on 6 Dec is 05:15 IST on 7 Dec: the trade belongs to 7 Dec.
        self.log.open_trade(entry("EARLY", when=datetime(2026, 12, 6, 23, 45, tzinfo=timezone.utc)))
        self.log.open_trade(entry("PREV", when=at(10, 0, day=date(2026, 12, 4))))
        self.assertEqual(sorted(p.name for p in (self.root / "daily").iterdir()), ["2026-12-04.json", "2026-12-07.json"])
        today = self.json("daily/2026-12-07.json")
        self.assertEqual([t["trade_id"] for t in today], ["EARLY"])
        self.assertEqual(today[0]["date"], "2026-12-07")
        self.assertEqual(today[0]["entry_time"], "2026-12-07T05:15:00+05:30")
        self.assertEqual([t["trade_id"] for t in self.log.get_today_trades()], ["EARLY"])
        self.assertEqual(load_daily_trades(self.root, DAY), (today, ""))
        self.assertEqual(load_daily_trades(self.root, date(2026, 1, 1)), ([], ""))

    def test_trades_json_is_full_history(self):
        self.log.open_trade(entry("A", when=at(9, 40, day=date(2026, 12, 4))))
        self.log.open_trade(entry("B"))
        self.log.close_trade("B", "1030", "TARGET", at(10, 0))
        data = self.json("trades.json")
        self.assertEqual([(t["trade_id"], t["status"]) for t in data], [("A", "OPEN"), ("B", "TARGET_HIT")])
        self.assertEqual(self.log.get_all_trades(), data)
        self.assertTrue((self.root / "summary" / "monthly.json").exists())
        self.assertTrue((self.root / "summary" / "weekly.json").exists())
        self.assertEqual(list(self.root.glob("**/.*")), [])  # no temp files left behind

    def test_rebuilt_from_csv_when_json_missing(self):
        self.log.open_trade(entry("A"))
        self.log.close_trade("A", "1030", "TARGET", at(10, 0), charges="10")
        self.log.open_trade(entry("B", symbol="TCS"))
        original = self.json("trades.json")
        (self.root / "trades.json").unlink()
        rebuilt = TradeLog(self.root)
        self.assertEqual(rebuilt.get_all_trades(), original)
        self.assertEqual(self.json("trades.json"), original)

    def test_unreadable_json_is_an_error_not_overwritten(self):
        self.log.open_trade(entry())
        (self.root / "trades.json").write_text("[{broken")
        with self.assertRaisesRegex(TradeLogError, "unreadable"):
            TradeLog(self.root)
        self.assertEqual((self.root / "trades.json").read_text(), "[{broken")

    def test_foreign_csv_header_refused(self):
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "trades.csv").write_text("a,b\n1,2\n")
        with self.assertRaisesRegex(TradeLogError, "different columns"):
            TradeLog(self.root)

    def test_trades_dir_for(self):
        self.assertEqual(trades_dir_for("runs"), Path("data/trades"))
        self.assertEqual(trades_dir_for("data/alice"), Path("data/alice/trades"))


class SummaryTests(_Dir):
    def trade(self, tid, day, exit_price, reason, qty=10, price="1000", stop="990", target="1020"):
        self.log.open_trade(entry(tid, when=at(9, 40, day=day), price=price, qty=qty, stop_loss=stop, target=target))
        self.log.close_trade(tid, exit_price, reason, at(10, 40, day=day))

    def test_daily_summary_win_rate(self):
        self.trade("W1", DAY, "1020", "TARGET")        # +200, R = 2
        self.trade("W2", DAY, "1020", "TARGET")        # +200, R = 2
        self.trade("L1", DAY, "990", "STOP_LOSS")      # -100, R = -1
        self.trade("Q1", DAY, "1005", "SQUARE_OFF")    # +50,  R = 0.5 (profitable but not a target hit)
        self.log.open_trade(entry("OPEN1", when=at(11, 0)))
        s = self.log.get_summary(DAY)
        self.assertEqual((s["trades"], s["closed_trades"], s["open_trades"]), (5, 4, 1))
        self.assertEqual(s["win_rate"], "50.00")          # 2 of 4 closed hit target
        self.assertEqual(s["profitable_rate"], "75.00")   # 3 of 4 made money
        self.assertEqual((s["target_hits"], s["stop_hits"], s["squared_off"]), (2, 1, 1))
        self.assertEqual((s["total_pnl"], s["avg_pnl"]), ("350.00", "87.50"))
        self.assertEqual(s["avg_rr"], "0.88")            # (2 + 2 - 1 + 0.5) / 4 = 0.875
        self.assertEqual(s["avg_planned_rr"], "2.00")
        self.assertEqual(self.log.get_summary(date(2026, 1, 1))["win_rate"], None)  # no trades: no rate

    def test_weekly_and_monthly_summaries(self):
        mon, tue, wed = date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2)   # ISO week 2026-W49
        nxt = date(2026, 12, 7)                                                      # 2026-W50
        self.trade("A", mon, "1020", "TARGET")    # +200
        self.trade("B", tue, "990", "STOP_LOSS")  # -100
        self.trade("C", wed, "1010", "SQUARE_OFF")  # +100
        self.trade("D", nxt, "1020", "TARGET")    # +200
        monthly = self.json("summary/monthly.json")
        months = {p["period"]: p for p in monthly["periods"]}
        self.assertEqual(set(months), {"2026-11", "2026-12"})
        dec = months["2026-12"]
        self.assertEqual((dec["trades"], dec["total_pnl"], dec["win_rate"], dec["avg_pnl"]), (3, "200.00", "33.33", "66.67"))
        self.assertEqual(dec["best_day"], {"date": "2026-12-07", "pnl": "200.00"})
        self.assertEqual(dec["worst_day"], {"date": "2026-12-01", "pnl": "-100.00"})
        self.assertEqual(dec["total_pnl_since_inception"], "400.00")
        self.assertEqual(months["2026-11"]["total_pnl_since_inception"], "200.00")
        self.assertEqual(months["2026-11"]["consistency_score"], None)  # one day: undefined
        weekly = self.json("summary/weekly.json")
        self.assertEqual([p["period"] for p in weekly["periods"]], ["2026-W49", "2026-W50"])
        self.assertEqual(weekly["periods"][0]["total_pnl"], "200.00")
        inc = monthly["since_inception"]
        self.assertEqual((inc["total_pnl"], inc["trading_days"], inc["first_day"], inc["win_rate"]),
                         ("400.00", 4, "2026-11-30", "50.00"))
        self.assertEqual(inc["consistency_score"], consistency_score([D(200), D(-100), D(100), D(200)]))
        self.assertEqual(self.log.monthly_summary()["periods"], monthly["periods"])

    def test_consistency_score(self):
        self.assertEqual(consistency_score([D(100), D(100)]), None)       # no variation
        self.assertEqual(consistency_score([D(100)]), None)
        self.assertEqual(consistency_score([D(100), D(300)]), "1.41")     # mean 200 / sd 141.42


class PaperBotWiringTests(unittest.TestCase):
    """Real paper days (test_paper_runner harness) with a TradeLog: fills go through ExecutionService.on_fill."""

    def run_day(self, path, trade_log=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tl = trade_log or TradeLog(Path(tmp.name) / "trades")
        bot = functools.partial(PaperTradingBot, trade_log=tl, notifier=self.notifier)
        with mock.patch.object(tpr, "PaperTradingBot", bot):
            h = tpr.Harness({"RELIANCE": path})
        return h, h.run(), tl

    def setUp(self):
        self.notifier = RecordingNotifier()

    def test_target_hit_recorded_from_simulated_fills(self):
        h, summary, tl = self.run_day(tpr.orb_day(lambda m: 1012 if m < 30 else 1040))
        (t,) = tl.get_all_trades()
        s = summary["trades"][0]
        self.assertEqual((t["status"], t["exit_reason"], t["symbol"], t["quantity"]), ("TARGET_HIT", "TARGET", "RELIANCE", 29))
        self.assertEqual((D(t["entry_price"]), D(t["exit_price"])), (s["entry"], s["exit"]))
        self.assertEqual(D(t["pnl"]), s["net"].quantize(D("0.01")))      # same net P&L as the bot's own record
        self.assertEqual((t["opening_range_low"], t["opening_range_high"]), ("1000", "1010"))
        self.assertEqual(D(t["stop_loss"]), D(1000))
        self.assertIsNotNone(t["target"])
        self.assertEqual((t["mode"], t["strategy"], t["broker"]), ("PAPER", "ORB", "angel_one"))
        self.assertTrue(t["order_id_entry"].startswith("ORD-") and t["order_id_exit"].startswith("ORD-"))
        self.assertTrue(t["trade_id"].startswith("20261118-") and t["trade_id"].endswith(t["order_id_entry"]))
        self.assertIsNotNone(t["breakout_time"])
        self.assertLessEqual(t["breakout_time"], t["entry_time"])
        self.assertEqual(t["date"], "2026-11-18")
        self.assertEqual(h.events("trade_log_error"), [])

    def test_stop_loss_and_square_off_statuses(self):
        _, _, tl = self.run_day(tpr.orb_day(lambda m: 1012 if m < 30 else (995 if m < 60 else 1050)))
        self.assertEqual([t["status"] for t in tl.get_all_trades()], ["SL_HIT"])
        _, _, tl = self.run_day(tpr.orb_day(lambda m: 1015))
        (t,) = tl.get_all_trades()
        self.assertEqual((t["status"], t["exit_reason"]), ("SQUAREDOFF", "SQUARE_OFF"))
        self.assertGreaterEqual(t["exit_time"], "2026-11-18T15:15:00+05:30")

    def test_trade_log_failure_never_stops_trading(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        broken = TradeLog(Path(tmp.name) / "trades")
        broken._commit = mock.Mock(side_effect=OSError("disk full"))
        h, summary, _ = self.run_day(tpr.orb_day(lambda m: 1012 if m < 30 else 1040), trade_log=broken)
        self.assertEqual(len(summary["trades"]), 1)              # the trade still happened and closed
        self.assertEqual(summary["open_positions_at_exit"], {})
        errors = h.events("trade_log_error")
        self.assertTrue(errors)
        self.assertIn("disk full", errors[0]["last_error"])
        self.assertTrue(any("Trade log write failed" in m for _, m in self.notifier.messages))


class RunDayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.settings = replace(runner_main.build_settings(), journal_dir=tmp.name)
        self.md = mock.Mock()
        self.bot_cls = mock.Mock()
        self.bot_cls.return_value.run.return_value = {}
        for target, value in [("market_data_client", self.md), ("_resolve", mock.Mock(return_value=[])),
                              ("build_feed", mock.Mock(return_value=(mock.Mock(), None))),
                              ("PaperTradingBot", self.bot_cls)]:
            p = mock.patch.object(runner_main, target, value)
            p.start()
            self.addCleanup(p.stop)
        self.env = {"FIVEPAISA_USER_KEY": "u", "FIVEPAISA_ENCRYPTION_KEY": "e", "FIVEPAISA_USER_ID": "i",
                    "FIVEPAISA_CLIENT_CODE": "c", "FIVEPAISA_PIN": "1",
                    "FIVEPAISA_TOTP_SECRET": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", "BROKER": "fivepaisa"}

    def run_day(self):
        return runner_main.run_day(self.settings, self.env, clock=ManualClock(at(9, 0)), notifier=RecordingNotifier(),
                                   kill_file=str(Path(self.settings.journal_dir) / "KILL"))

    def test_bot_gets_trade_log_in_journal_dir(self):
        self.assertEqual(self.run_day(), 0)
        tl = self.bot_cls.call_args.kwargs["trade_log"]
        self.assertIsInstance(tl, TradeLog)
        self.assertEqual(tl.root, Path(self.settings.journal_dir) / "trades")

    def test_unreadable_trade_log_stops_before_login(self):
        d = Path(self.settings.journal_dir) / "trades"
        d.mkdir(parents=True)
        (d / "trades.json").write_text("not json")
        with self.assertRaisesRegex(SystemExit, "trade log"):
            self.run_day()
        self.md.assert_not_called()


if __name__ == "__main__":
    unittest.main()
