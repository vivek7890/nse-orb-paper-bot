"""Dashboard: state/log/kill-file handling (stdlib) and the Flask pages and kill-switch endpoints."""

import os
import re
import tempfile
import unittest
import unittest.mock
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from trading_bot.app.state import write_state_file
from trading_bot.dashboard.data import (
    DashboardConfig,
    activate_kill,
    bot_status,
    deactivate_kill,
    kill_file_status,
    load_state,
    session_phase,
    tail_lines,
)
from trading_bot.domain import IST
from trading_bot.runners.main import build_settings

try:
    import flask  # noqa: F401
    HAVE_FLASK = True
except ImportError:  # system interpreter without the venv
    HAVE_FLASK = False

NOW = datetime(2026, 12, 7, 10, 5, 0, tzinfo=IST)


def sample_state(**over):
    s = {
        "running": True, "stop_reason": "", "pid": os.getpid(), "started_at": "2026-12-07T09:00:00+05:30",
        "updated_at": (NOW - timedelta(seconds=2)).isoformat(), "date": "2026-12-07", "mode": "paper",
        "broker": "angel_one",
        "kill_switch": {"engaged": False, "reason": None, "file": None},
        "feed": {"source": "websocket", "consecutive_errors": 0, "total_errors": 0,
                 "last_fresh_tick_at": "2026-12-07T10:04:59+05:30"},
        "trades": [
            {"symbol": "RELIANCE", "status": "CLOSED", "qty": 29, "entry_time": "2026-12-07T09:35:00+05:30",
             "entry_price": "1012.6", "stop": "1000", "target": "1037.8", "exit_time": "2026-12-07T09:45:00+05:30",
             "exit_price": "1039.4", "pnl": "719.43", "exit_reason": "target hit"},
            {"symbol": "HDFCBANK", "status": "OPEN", "qty": 10, "entry_time": "2026-12-07T09:55:00+05:30",
             "entry_price": "1500", "stop": "1490", "target": "1520", "exit_time": None, "exit_price": None,
             "pnl": "-25.5", "exit_reason": ""},
        ],
        "entries_today": 2, "max_trades_per_day": 3, "max_open_positions": 1,
        "watchlist": [
            {"symbol": "RELIANCE", "last_price": "1041.2", "last_tick_at": "2026-12-07T10:04:59+05:30",
             "range_low": "1000", "range_high": "1010", "range_ready": True, "range_invalid": "", "breakout": True,
             "position": 0, "status": "range 1000-1010, entries 1/1"},
            {"symbol": "TCS", "last_price": None, "last_tick_at": None, "range_low": None, "range_high": None,
             "range_ready": False, "range_invalid": "range 3.1% wider than 2%", "breakout": False, "position": 0,
             "status": "no trading today"},
        ],
        "risk": {"starting_capital": "100000", "equity": "100693.93", "realized_pnl": "719.43",
                 "unrealized_pnl": "-25.5", "open_exposure": "15000", "deployed_today": "44365.4",
                 "max_daily_loss_pct": "0.01", "max_daily_loss": "1000.00", "drawdown": "250",
                 "max_risk_per_trade_pct": "0.005", "max_risk_per_trade": "503.47"},
    }
    s.update(over)
    return s


class _Files(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        settings = replace(build_settings(), journal_dir=str(self.root / "runs"))
        self.cfg = DashboardConfig(settings=settings, kill_file=self.root / "KILL")
        self.day = self.cfg.day_dir(NOW.date())
        self.state_path = self.day / "state.json"

    def write_state(self, **over):
        write_state_file(self.state_path, sample_state(**over))


class DataTests(_Files):
    def test_load_state(self):
        self.assertEqual(load_state(self.state_path), (None, "no state file yet today"))
        self.day.mkdir(parents=True)
        self.state_path.write_text("{half")
        self.assertIn("not valid JSON", load_state(self.state_path)[1])
        self.write_state()
        state, problem = load_state(self.state_path)
        self.assertEqual((state["version"], problem), (1, ""))
        self.assertEqual([p.name for p in self.day.iterdir()], ["state.json"])  # temp file cleaned up

    def test_bot_status(self):
        self.assertFalse(bot_status(None, NOW)[0])
        self.assertEqual(bot_status(sample_state(), NOW), (True, "Bot running"))
        stale = sample_state(updated_at=(NOW - timedelta(seconds=45)).isoformat())
        self.assertIn("no update for 45 s", bot_status(stale, NOW)[1])
        self.assertIn("stopped (market closed)", bot_status(sample_state(running=False, stop_reason="market closed"), NOW)[1])
        gone = sample_state(pid=2 ** 22 + 12345)
        with unittest.mock.patch("trading_bot.dashboard.data.os.kill", side_effect=ProcessLookupError):
            self.assertIn("is gone", bot_status(gone, NOW)[1])

    def test_session_phase(self):
        s = self.cfg.settings
        at = lambda h, m: datetime(2026, 12, 7, h, m, tzinfo=IST)  # noqa: E731 (a Monday)
        self.assertIn("Pre-open", session_phase(at(9, 0), s))
        self.assertIn("opening range", session_phase(at(9, 20), s))
        self.assertIn("Entry window", session_phase(at(11, 0), s))
        self.assertIn("No new entries", session_phase(at(14, 50), s))
        self.assertIn("Square-off", session_phase(at(15, 20), s))
        self.assertEqual(session_phase(at(16, 0), s), "Market closed")
        self.assertIn("weekend", session_phase(datetime(2026, 12, 5, 11, 0, tzinfo=IST), s))

    def test_tail_lines(self):
        log = self.root / "bot.log"
        self.assertEqual(tail_lines(log)[0], [])
        log.write_text("".join(f"line {i}\n" for i in range(500)))
        lines, problem = tail_lines(log)
        self.assertEqual((len(lines), lines[0], lines[-1], problem), (100, "line 400", "line 499", ""))
        lines, _ = tail_lines(log, max_bytes=50)
        self.assertTrue(all(re.fullmatch(r"line \d+", x) for x in lines))  # no half line

    def test_kill_file(self):
        k = self.cfg.kill_file
        self.assertFalse(kill_file_status(k)["present"])
        activate_kill(k, NOW)
        st = kill_file_status(k)
        self.assertTrue(st["present"])
        self.assertIn("engaged from dashboard", st["note"])
        activate_kill(k, NOW)  # idempotent
        self.assertTrue(deactivate_kill(k))
        self.assertFalse(deactivate_kill(k))
        self.assertFalse(k.exists())


@unittest.skipUnless(HAVE_FLASK, "Flask not installed (run with .venv/bin/python)")
class AppTests(_Files):
    def setUp(self):
        super().setUp()
        from trading_bot.dashboard.app import create_app

        self.app = create_app(self.cfg, now=lambda: NOW)
        self.app.testing = True
        self.c = self.app.test_client()

    def get(self, path, **kw):
        r = self.c.get(path, **kw)
        return r, r.get_data(as_text=True)

    def token(self):
        return re.search(r'name="token" value="([^"]+)"', self.get("/killswitch")[1]).group(1)

    def test_offline_when_no_state(self):
        for path in ("/", "/trades", "/watchlist", "/risk", "/logs", "/killswitch"):
            r, html = self.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertIn("Bot offline", html)
            self.assertIn("PAPER TRADE", html)
        _, html = self.get("/watchlist")
        for sym in ("RELIANCE", "HDFCBANK", "INFY", "SBIN", "TCS"):
            self.assertIn(sym, html)  # configured watchlist even when offline

    def test_status_page(self):
        self.write_state()
        r, html = self.get("/")
        self.assertIn("● Running", html)
        self.assertIn('class="badge paper"', html)
        self.assertIn("OFF: trading active", html)
        self.assertIn("2 / 3 used", html)
        self.assertIn("+₹693.93", html)  # 719.43 - 25.50
        self.assertIn("Mon 07 Dec 2026", html)
        self.assertIn("Entry window", html)
        self.assertIn('http-equiv="refresh" content="10"', html)
        self.assertIn("Active broker", html)
        self.assertIn("Broker: Angel One", html)
        for h in ("X-Frame-Options", "Content-Security-Policy", "X-Content-Type-Options"):
            self.assertIn(h, r.headers)

    def test_active_broker_from_running_bot(self):
        self.write_state(broker="fivepaisa", broker_note="5paisa: configured; not used in paper mode (orders are simulated)")
        _, html = self.get("/")
        self.assertIn("Broker: 5paisa", html)
        self.assertIn("not used in paper mode", html)

    def test_live_mode_badge_is_red(self):
        self.write_state(mode="live")
        _, html = self.get("/")
        self.assertIn('class="badge live"', html)
        self.assertIn("LIVE TRADING", html)

    def test_trades_page(self):
        """Reads the TradeLog's daily/<date>.json; open trades take the running bot's unrealized P&L."""
        from trading_bot.storage.trade_log import TradeLog

        self.write_state()
        tl = TradeLog(self.cfg.trades_dir)
        tl.open_trade({"trade_id": "T-REL", "symbol": "RELIANCE", "entry_time": "2026-12-07T09:35:00+05:30",
                       "entry_price": "1012.6", "quantity": 29, "stop_loss": "1000", "target": "1037.8"})
        tl.close_trade("T-REL", "1039.4", "TARGET", "2026-12-07T09:45:00+05:30", charges="57.77")
        tl.open_trade({"trade_id": "T-HDFC", "symbol": "HDFCBANK", "entry_time": "2026-12-07T09:55:00+05:30",
                       "entry_price": "1500", "quantity": 10, "stop_loss": "1490", "target": "1520"})
        tl.open_trade({"trade_id": "T-OLD", "symbol": "TCS", "entry_time": "2026-12-06T09:55:00+05:30",
                       "entry_price": "3500", "quantity": 1})
        _, html = self.get("/trades")
        for text in ("RELIANCE", "T-REL", "09:35:00", "₹1,012.60", "₹1,000.00", "₹1,037.80", "₹1,039.40", "09:45:00",
                     "+₹719.43", "2.45%", "TARGET_HIT", "10.0 min", "HDFCBANK", "OPEN", "-₹25.50", "2 / 3",
                     "1 closed · 1 open", "100.00%", "2.13", "daily/2026-12-07.json"):
            self.assertIn(text, html)
        self.assertNotIn("T-OLD", html)  # yesterday's file is not today's

    def test_trades_page_unreadable_file(self):
        self.write_state()
        daily = self.cfg.trades_dir / "daily"
        daily.mkdir(parents=True)
        (daily / "2026-12-07.json").write_text("{not json")
        _, html = self.get("/trades")
        self.assertIn("cannot read", html)
        self.assertIn("No trades today", html)

    def test_watchlist_page(self):
        self.write_state()
        _, html = self.get("/watchlist")
        self.assertIn("₹1,041.20", html)
        self.assertIn("YES", html)
        self.assertIn("no trade", html)

    def test_risk_page(self):
        self.write_state()
        _, html = self.get("/risk")
        for text in ("₹44,365.40", "₹15,000.00", "₹1,000.00", "1%", "₹250.00", "25% of the daily loss limit",
                     "₹503.47", "0.5%"):
            self.assertIn(text, html)

    def test_logs_escaped_and_plain_endpoint(self):
        self.day.mkdir(parents=True)
        (self.day / "bot.log").write_text("ok line\n<script>alert(1)</script>\n")
        _, html = self.get("/logs")
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertNotIn("<script>alert(1)", html)
        r, text = self.get("/logs.txt")
        self.assertEqual((r.mimetype, text), ("text/plain", "ok line\n<script>alert(1)</script>"))

    def test_kill_switch_requires_token_and_confirm(self):
        k = self.cfg.kill_file
        self.assertEqual(self.c.post("/killswitch/activate", data={"confirm": "CONFIRM"}).status_code, 403)
        self.assertEqual(self.c.post("/killswitch/activate", data={"confirm": "CONFIRM", "token": "x"}).status_code, 403)
        tok = self.token()
        r = self.c.post("/killswitch/activate", data={"confirm": "confirm", "token": tok}, follow_redirects=True)
        self.assertIn("type CONFIRM exactly", r.get_data(as_text=True))
        self.assertFalse(k.exists())
        r = self.c.post("/killswitch/activate", data={"confirm": "CONFIRM", "token": tok}, follow_redirects=True)
        self.assertTrue(k.exists())
        html = r.get_data(as_text=True)
        self.assertIn("Kill switch activated", html)
        self.assertIn("ON: trading halted", html)
        self.assertIn("Remove kill file", html)

    def test_deactivate_and_latch_warning(self):
        self.write_state(kill_switch={"engaged": True, "reason": "kill file present", "file": str(self.cfg.kill_file.resolve())})
        activate_kill(self.cfg.kill_file, NOW)
        _, html = self.get("/killswitch")
        self.assertIn("stays halted until it is restarted", html)
        r = self.c.post("/killswitch/deactivate", data={"confirm": "CONFIRM", "token": self.token()}, follow_redirects=True)
        self.assertFalse(self.cfg.kill_file.exists())
        html = r.get_data(as_text=True)
        self.assertIn("Kill file removed", html)
        self.assertIn("ON: trading halted", html)  # the bot is still engaged (latched)

    def test_open_positions_warning_on_kill_page(self):
        self.write_state()
        _, html = self.get("/killswitch")
        self.assertIn("including exits and the 15:15 square-off", html)
        self.assertIn("stay open while the switch is on", html)

    def test_kill_file_mismatch_warned(self):
        self.write_state(kill_switch={"engaged": False, "reason": None, "file": "/somewhere/else/KILL"})
        _, html = self.get("/killswitch")
        self.assertIn("--kill-file /somewhere/else/KILL", html)

    def test_cross_site_and_foreign_host_refused(self):
        tok = self.token()
        r = self.c.post("/killswitch/deactivate", data={"confirm": "CONFIRM", "token": tok},
                        headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)
        r = self.c.post("/killswitch/activate", data={"confirm": "CONFIRM", "token": tok},
                        headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status_code, 403)
        self.assertFalse(self.cfg.kill_file.exists())
        self.assertEqual(self.c.get("/", headers={"Host": "attacker.example:8080"}).status_code, 403)
        for host in ("localhost:8080", "127.0.0.1:8080", "[::1]:8080"):
            self.assertEqual(self.c.get("/", headers={"Host": host}).status_code, 200, host)

    def test_dashboard_is_read_only_otherwise(self):
        routes = {(r.rule, m) for r in self.app.url_map.iter_rules() for m in r.methods - {"HEAD", "OPTIONS"}}
        posts = {rule for rule, m in routes if m != "GET"}
        # Kill switch, plus sign-in/out (session only, no files).
        self.assertEqual(posts, {"/killswitch/activate", "/killswitch/deactivate", "/login", "/logout"})

    def test_main_binds_loopback_only(self):
        from trading_bot.dashboard import app as dash

        with unittest.mock.patch.object(dash.Flask, "run") as run, \
                unittest.mock.patch("builtins.print"):
            dash.main(["--port", "8099", "--kill-file", str(self.cfg.kill_file)])
        run.assert_called_once_with(host="127.0.0.1", port=8099, debug=False, use_reloader=False)
        with unittest.mock.patch.object(dash.Flask, "run"), unittest.mock.patch("builtins.print"), \
                unittest.mock.patch.dict(os.environ, {"BROKER": "zerodha"}), self.assertRaises(SystemExit):
            dash.main([])
        with unittest.mock.patch.object(dash.Flask, "run") as run, unittest.mock.patch("builtins.print"), \
                unittest.mock.patch.dict(os.environ, {"DASHBOARD_PORT": "8181"}):
            dash.main([])
        self.assertEqual(run.call_args.kwargs["port"], 8181)

    def test_bot_never_imports_the_dashboard(self):
        import ast

        root = Path(__file__).resolve().parents[2] / "src" / "trading_bot"
        for f in root.rglob("*.py"):
            rel = f.relative_to(root).as_posix()
            if rel.startswith("dashboard/"):
                continue
            for n in ast.walk(ast.parse(f.read_text())):
                mods = [a.name for a in n.names] if isinstance(n, ast.Import) else \
                    [n.module or ""] if isinstance(n, ast.ImportFrom) else []
                for m in mods:
                    self.assertFalse(m.split(".")[0] in ("flask", "werkzeug", "jinja2") or "dashboard" in m, (rel, m))

    def test_port_validation(self):
        from trading_bot.dashboard.app import _port

        self.assertEqual(_port("8080"), 8080)
        for bad in ("http", "80", "70000"):
            with self.assertRaises(SystemExit):
                _port(bad)


if __name__ == "__main__":
    unittest.main()
