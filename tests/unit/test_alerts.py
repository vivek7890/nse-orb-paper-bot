"""Telegram notifier, and the alerts the runner sends during simulated trading days."""

import io
import json
import logging
import unittest
import urllib.error
from datetime import datetime, timedelta
from decimal import Decimal as D

from trading_bot.config.settings import AppSettings, FeedConfig, InstrumentConfig, PaperConfig, TradingMode
from trading_bot.notifications import NullNotifier, RecordingNotifier, TelegramNotifier, notifier_from_env

from .test_paper_runner import REL, Harness, at, orb_day

TOKEN = "123456:SECRET-BOT-TOKEN"


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TelegramTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.replies = []
        self.sleeps = []

    def urlopen(self, req, timeout, context):
        self.requests.append((req.full_url, json.loads(req.data)))
        r = self.replies.pop(0) if self.replies else _Resp(b'{"ok":true}')
        if isinstance(r, Exception):
            raise r
        return r

    def make(self, **kw):
        return TelegramNotifier(TOKEN, "-100777", urlopen=self.urlopen, sleep=self.sleeps.append, **kw)

    def test_sends_via_background_thread(self):
        n = self.make(prefix="[PAPER] ")
        n.notify("entry", "ENTRY BUY RELIANCE x10 @ 1012")
        n.close()
        url, body = self.requests[0]
        self.assertEqual(url, f"https://api.telegram.org/bot{TOKEN}/sendMessage")
        self.assertEqual(body["chat_id"], "-100777")
        self.assertEqual(body["text"], "🟢 [PAPER] ENTRY BUY RELIANCE x10 @ 1012")
        self.assertEqual(n.sent, 1)

    def test_failures_never_raise_and_never_log_token(self):
        n = self.make(start=False)
        self.replies = [urllib.error.HTTPError(f"https://api.telegram.org/bot{TOKEN}/sendMessage", 400, "Bad", {},
                                               io.BytesIO(b"{}"))]
        logging.disable(logging.NOTSET)  # the test package silences logging
        self.addCleanup(logging.disable, logging.CRITICAL)
        with self.assertLogs("trading_bot.notifications.telegram", logging.WARNING) as logs:
            self.assertFalse(n.send_now("x"))
            self.replies = [urllib.error.URLError(f"cannot reach bot{TOKEN}")] * 3
            self.assertFalse(n.send_now("x"))
        self.assertEqual(n.failed, 2)
        self.assertEqual(self.sleeps, [2.0, 4.0])
        for line in logs.output:
            self.assertNotIn("SECRET", line)
        self.assertNotIn("SECRET", repr(n))

    def test_rate_limit_respected(self):
        n = self.make(start=False)
        err = urllib.error.HTTPError("u", 429, "Too Many", {}, io.BytesIO(b'{"parameters":{"retry_after":3}}'))
        self.replies = [err]
        self.assertTrue(n.send_now("x"))
        self.assertEqual(self.sleeps, [3.0])

    def test_dedupe_and_queue_bound(self):
        clock = [0.0]
        n = self.make(start=False, monotonic=lambda: clock[0], max_queue=2)
        n.notify("error", "feed down", dedupe_key="feed")
        n.notify("error", "feed down", dedupe_key="feed")
        clock[0] = 301
        n.notify("error", "feed down", dedupe_key="feed")
        n.notify("info", "overflow")
        self.assertEqual((n.suppressed, n.dropped, n._q.qsize()), (1, 1, 2))

    def test_from_env(self):
        self.assertIsInstance(notifier_from_env({}), NullNotifier)
        self.assertIsInstance(notifier_from_env({"TELEGRAM_BOT_TOKEN": TOKEN}), NullNotifier)
        n = notifier_from_env({"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": "1"})
        self.assertIsInstance(n, TelegramNotifier)
        n.close(timeout=1)


class RunnerAlertTests(unittest.TestCase):
    def harness(self, path, **kw):
        h = Harness({"RELIANCE": path}, **kw)
        # dedupe on the simulated clock, as the real notifier does on wall time
        h.bot.notifier = self.rec = RecordingNotifier(monotonic=lambda: h.clock.now().timestamp())
        return h

    def test_entry_target_exit_and_summary(self):
        h = self.harness(orb_day(lambda m: 1012 if m < 30 else 1040))
        h.run()
        kinds = self.rec.kinds()
        self.assertEqual(kinds[0], "info")  # started
        entry = next(t for k, t in self.rec.messages if k == "entry")
        self.assertIn("ENTRY BUY RELIANCE", entry)
        self.assertIn("stop 1000", entry)
        self.assertIn("target", entry)
        exit_ = next(t for k, t in self.rec.messages if k == "exit")
        self.assertIn("EXIT RELIANCE", exit_)
        self.assertIn("target hit", exit_)
        self.assertIn("net P&L +", exit_)
        self.assertTrue(self.rec.messages[-1][1].startswith("Day summary"))
        self.assertNotIn("error", kinds)

    def test_stop_loss_exit_reason(self):
        h = self.harness(orb_day(lambda m: 1012 if m < 30 else 995))
        h.run()
        exit_ = next(t for k, t in self.rec.messages if k == "exit")
        self.assertIn("stop hit", exit_)
        self.assertIn("net P&L -", exit_)

    def test_square_off_exit_reason(self):
        h = self.harness(orb_day(lambda m: 1015))
        h.run()
        exit_ = next(t for k, t in self.rec.messages if k == "exit")
        self.assertIn("square-off", exit_)

    def test_feed_outage_kill_switch_and_blocked_exit_alerts(self):
        h = self.harness(orb_day(lambda m: 1015))
        h.source.fail_between = (at(10, 0), at(10, 2))
        h.hooks.append((at(11, 0), lambda: h.kill_path.write_text("stop")))
        h.run()
        errors = [t for k, t in self.rec.messages if k == "error"]
        self.assertTrue(any("Market data failing" in e for e in errors))
        self.assertTrue(any("recovered" in t for k, t in self.rec.messages if k == "info"))
        self.assertTrue(any("KILL SWITCH" in e for e in errors))
        self.assertTrue(any("EXIT BLOCKED" in e for e in errors))
        self.assertTrue(any("STILL OPEN" in e for e in errors))
        # square-off is retried every cycle 15:15-15:30 but alerted once per 5-minute dedupe window
        self.assertEqual(sum("EXIT BLOCKED" in e for e in errors), 3)


class OneMinuteCandleDayTests(unittest.TestCase):
    """The Phase 1 default: breakout confirmed on a 1-minute close."""

    def harness(self, path):
        h = Harness({"RELIANCE": path})
        h.settings = AppSettings(mode=TradingMode.PAPER, instruments=(InstrumentConfig("RELIANCE"),),
                                 feed=FeedConfig(D("5"), 1), paper=PaperConfig(D("100000"), D("5")))
        h.bot = type(h.bot)(settings=h.settings, session=h.session, instruments=[REL], source=h.source, clock=h.clock,
                            kill_switch=h.bot._kill, journal=h.journal)
        return h

    def test_defaults_are_websocket_and_one_minute(self):
        self.assertEqual((FeedConfig().source, FeedConfig().candle_minutes), ("websocket", 1))

    def test_entry_on_first_one_minute_close_above_range(self):
        h = self.harness(orb_day(lambda m: 1012 if m < 30 else 1040))
        summary = h.run()
        candles = h.events("candle")
        starts = {c["start"] for c in candles}
        self.assertIn(at(9, 15), starts)
        self.assertIn(at(9, 16), starts)  # 1-minute buckets
        fills = h.events("fill")
        self.assertEqual(fills[0]["intent"].value, "ENTRY")
        # first 1-min close above the 09:15-09:30 range is the 09:30 bar, filled within seconds of 09:31
        entry_time = datetime.fromisoformat(fills[0]["at"])
        self.assertTrue(at(9, 31) <= entry_time < at(9, 31, 30), entry_time)
        self.assertEqual(len(summary["trades"]), 1)
        self.assertGreater(summary["trades"][0]["net"], 0)


if __name__ == "__main__":
    unittest.main()
