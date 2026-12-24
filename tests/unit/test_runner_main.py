"""runners/main.py wiring: paper-only, crash alerts, cleanup."""

import tempfile
from pathlib import Path
import unittest
from datetime import datetime, time
from unittest import mock

from trading_bot.domain.errors import ConfigurationError
from trading_bot.config.settings import AppSettings, InstrumentConfig, TradingMode
from trading_bot.domain import IST, ManualClock
from trading_bot.market_data.feed import StreamingQuoteSource
from trading_bot.notifications import RecordingNotifier
from trading_bot.runners import main as runner_main

from .helpers import RELIANCE

ENV = {"ANGEL_API_KEY": "k", "ANGEL_CLIENT_CODE": "c", "ANGEL_PIN": "1", "ANGEL_TOTP_SECRET": "GEZDGNBV"}


class RunDayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = AppSettings(mode=TradingMode.PAPER, instruments=(InstrumentConfig("RELIANCE"),),
                                    journal_dir=self.tmp.name)
        self.clock = ManualClock(datetime(2026, 11, 18, 9, 0, tzinfo=IST))
        self.client = mock.Mock()
        self.stream = mock.Mock()
        for target, value in [("SmartApiClient", mock.Mock(return_value=self.client)),
                              ("_resolve", mock.Mock(return_value=[mock.Mock(instrument=RELIANCE, token="2885")])),
                              ("build_feed", mock.Mock(return_value=(StreamingQuoteSource(mock.Mock()), self.stream)))]:
            p = mock.patch.object(runner_main, target, value)
            p.start()
            self.addCleanup(p.stop)

    def test_refuses_non_paper(self):
        with self.assertRaises(SystemExit):
            runner_main.run_day(AppSettings(), ENV, notifier=RecordingNotifier())

    def test_crash_alerts_and_cleans_up(self):
        rec = RecordingNotifier()
        with mock.patch.object(runner_main.PaperTradingBot, "run", side_effect=RuntimeError("boom")):
            rc = runner_main.run_day(self.settings, ENV, clock=self.clock, notifier=rec,
                                     kill_file=f"{self.tmp.name}/KILL")
        self.assertEqual(rc, 3)
        self.assertIn("CRASHED", rec.messages[-1][1])
        self.stream.stop.assert_called_once()
        self.client.logout.assert_called_once()

    def test_login_failure_alerts(self):
        from trading_bot.brokers.smartapi.client import SmartApiError

        self.client.login.side_effect = SmartApiError("Invalid totp", code="AB1050")
        rec = RecordingNotifier()
        self.assertEqual(runner_main.run_day(self.settings, ENV, clock=self.clock, notifier=rec), 2)
        self.assertIn("Invalid totp", rec.messages[-1][1])
        self.stream.stop.assert_not_called()  # never started
        self.client.logout.assert_called_once()

    def test_missing_credentials(self):
        with self.assertRaises(SystemExit):
            runner_main.run_day(self.settings, {}, clock=self.clock, notifier=RecordingNotifier())


if __name__ == "__main__":
    unittest.main()


class DefaultsAndFlagTests(unittest.TestCase):
    def test_built_in_defaults(self):
        s = runner_main.build_settings()
        self.assertIs(s.mode, TradingMode.PAPER)
        self.assertEqual([i.symbol for i in s.instruments], ["RELIANCE", "HDFCBANK", "INFY", "SBIN", "TCS"])
        self.assertEqual((s.risk.max_trades_per_day, s.risk.max_open_positions), (3, 2))
        self.assertEqual((s.entry_cutoff, s.square_off_time), (time(14, 45), time(15, 15)))
        self.assertEqual((s.strategy.range_minutes, s.strategy.reward_risk, s.feed.candle_minutes), (15, 2, 1))
        self.assertFalse(s.live_trading_enabled)

    def test_overrides_and_config_file(self):
        s = runner_main.build_settings(watchlist=[" sbin", "tcs", ""], max_trades=2)
        self.assertEqual([i.symbol for i in s.instruments], ["SBIN", "TCS"])
        self.assertEqual(s.risk.max_trades_per_day, 2)
        self.assertEqual(runner_main.DEFAULTS["instruments"][0], "RELIANCE")  # defaults not mutated
        s = runner_main.build_settings(str(Path(__file__).parents[2] / "examples" / "config.paper.json"), max_trades=1)
        self.assertEqual(s.risk.max_trades_per_day, 1)
        with self.assertRaises(ConfigurationError):
            runner_main.build_settings(max_trades=0)

    def test_args(self):
        import argparse

        ap = argparse.ArgumentParser()
        runner_main.add_run_arguments(ap)
        s = runner_main.settings_from_args(ap.parse_args(["--watchlist", "INFY,TCS", "--max-trades", "2"]))
        self.assertEqual(([i.symbol for i in s.instruments], s.risk.max_trades_per_day), (["INFY", "TCS"], 2))

    def test_paper_trade_flag(self):
        for env in ({}, {"PAPER_TRADE": ""}, {"PAPER_TRADE": "true"}, {"PAPER_TRADE": " TRUE "}, {"PAPER_TRADE": "1"}):
            self.assertTrue(runner_main.paper_trade_flag(env), env)
        for v in ("false", "0", "no", "OFF"):
            self.assertFalse(runner_main.paper_trade_flag({"PAPER_TRADE": v}))
        with self.assertRaises(SystemExit):
            runner_main.paper_trade_flag({"PAPER_TRADE": "maybe"})

    def test_paper_trade_false_refuses_before_login(self):
        with mock.patch.object(runner_main, "SmartApiClient") as client:
            with self.assertRaises(SystemExit) as cm:
                runner_main.run_day(runner_main.build_settings(), {**ENV, "PAPER_TRADE": "false"},
                                    notifier=RecordingNotifier())
        self.assertIn("live trading is not enabled", str(cm.exception))
        client.assert_not_called()
