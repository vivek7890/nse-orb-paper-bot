"""Credential rules wired into the bot and ``check``: the market-data broker's keys are always required,
the order broker's only when PAPER_TRADE=false. (The rule matrix itself is in test_fivepaisa_feed.py.)"""

import contextlib
import io
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest import mock

from trading_bot.app import cli
from trading_bot.domain import IST, ManualClock
from trading_bot.notifications import RecordingNotifier
from trading_bot.runners import main as runner_main

SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
ANGEL = {"ANGEL_API_KEY": "k", "ANGEL_CLIENT_CODE": "c", "ANGEL_PIN": "1", "ANGEL_TOTP_SECRET": SECRET}
FIVE = {"FIVEPAISA_USER_KEY": "u", "FIVEPAISA_ENCRYPTION_KEY": "e", "FIVEPAISA_USER_ID": "i",
        "FIVEPAISA_CLIENT_CODE": "c", "FIVEPAISA_PIN": "1", "FIVEPAISA_TOTP_SECRET": SECRET}


class RunDayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.settings = replace(runner_main.build_settings(), journal_dir=tmp.name)
        self.md_client = mock.Mock(return_value=mock.Mock())
        self.build_feed = mock.Mock(return_value=(mock.Mock(), None))
        self.bot_cls = mock.Mock()
        self.bot_cls.return_value.run.return_value = {}
        for target, value in [("market_data_client", self.md_client), ("_resolve", mock.Mock(return_value=[])),
                              ("build_feed", self.build_feed), ("PaperTradingBot", self.bot_cls)]:
            p = mock.patch.object(runner_main, target, value)
            p.start()
            self.addCleanup(p.stop)

    def run_day(self, env, settings=None):
        return runner_main.run_day(settings or self.settings, env,
                                   clock=ManualClock(datetime(2026, 12, 7, 9, 0, tzinfo=IST)),
                                   notifier=RecordingNotifier(), kill_file=str(Path(self.settings.journal_dir) / "KILL"))

    def test_fivepaisa_paper_runs_with_no_angel_credentials(self):
        self.assertEqual(self.run_day({**FIVE, "BROKER": "fivepaisa"}), 0)
        self.assertEqual(self.md_client.call_args.args[0], "fivepaisa")
        self.assertEqual(self.build_feed.call_args.args[4], "fivepaisa")
        self.assertEqual(self.bot_cls.call_args.kwargs["market_data"], "fivepaisa")

    def test_angel_data_with_fivepaisa_orders_needs_no_fivepaisa_keys_in_paper(self):
        self.assertEqual(self.run_day({**ANGEL, "BROKER": "fivepaisa", "MARKET_DATA_BROKER": "angel_one"}), 0)
        self.assertEqual(self.md_client.call_args.args[0], "angel_one")
        self.assertIn("FIVEPAISA_USER_KEY", self.bot_cls.call_args.kwargs["broker_note"])

    def test_missing_market_data_keys_stop_before_login(self):
        for env, needs in [({**ANGEL, "BROKER": "fivepaisa"}, "FIVEPAISA_USER_KEY"),
                           ({**FIVE, "BROKER": "angel_one"}, "ANGEL_API_KEY"),
                           ({**FIVE, "BROKER": "fivepaisa", "MARKET_DATA_BROKER": "angel_one"}, "ANGEL_API_KEY")]:
            with self.subTest(env=sorted(env)), self.assertRaisesRegex(SystemExit, needs):
                self.run_day(env)
        self.md_client.assert_not_called()

    def test_bad_market_data_broker_or_rest_feed_refused(self):
        with self.assertRaisesRegex(SystemExit, "MARKET_DATA_BROKER"):
            self.run_day({**FIVE, "BROKER": "fivepaisa", "MARKET_DATA_BROKER": "zerodha"})
        rest = replace(self.settings, feed=replace(self.settings.feed, source="rest"))
        with self.assertRaisesRegex(SystemExit, "streamed only"):
            self.run_day({**FIVE, "BROKER": "fivepaisa"}, rest)
        self.md_client.assert_not_called()


class CheckCommandTests(unittest.TestCase):
    def run_check(self, env):
        client = mock.Mock()
        patches = [mock.patch.object(runner_main, "market_data_client", return_value=client),
                   mock.patch.object(cli, "_resolve", return_value=[]),
                   mock.patch.object(cli, "SmartApiQuoteSource"),
                   mock.patch.object(cli, "_check_broker", return_value=True),
                   mock.patch.object(cli, "_setup_logging"),
                   mock.patch.object(cli, "_check_stream", return_value=True),
                   mock.patch.dict(os.environ, env, clear=True)]
        with contextlib.ExitStack() as stack:
            mocks = [stack.enter_context(p) for p in patches]
            mocks[2].return_value.fetch_ticks.return_value = []
            mocks[2].return_value.dropped_quotes = 0
            out = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            try:
                code = cli.main(["check"])  # built-in paper defaults
            except SystemExit as exc:
                code = exc
            return code, out.getvalue(), mocks[3], mocks[0], mocks[5]

    def test_fivepaisa_only_check(self):
        code, out, check_broker, md_client, check_stream = self.run_check({**FIVE, "BROKER": "fivepaisa"})
        self.assertEqual(code, 0)
        self.assertIn("market data: fivepaisa", out)
        md_client.assert_called_once()
        self.assertEqual(md_client.call_args.args[0], "fivepaisa")
        self.assertEqual(check_stream.call_args.args[5], "fivepaisa")
        check_broker.assert_called_once()  # 5paisa keys present: read-only order-book check runs

    def test_paper_skips_order_broker_without_its_keys(self):
        code, out, check_broker, *_ = self.run_check({**ANGEL, "BROKER": "fivepaisa", "MARKET_DATA_BROKER": "angel_one"})
        self.assertEqual(code, 0)
        self.assertIn("BROKER fivepaisa: skipped", out)
        check_broker.assert_not_called()

    def test_paper_false_requires_order_broker_keys(self):
        code, out, check_broker, *_ = self.run_check({**ANGEL, "BROKER": "fivepaisa", "MARKET_DATA_BROKER": "angel_one",
                                                      "PAPER_TRADE": "false"})
        self.assertEqual(code, 1)
        self.assertIn("FAILED", out)
        check_broker.assert_not_called()

    def test_missing_market_data_keys_stop_check_before_login(self):
        code, _, _, md_client, _ = self.run_check({**ANGEL, "BROKER": "fivepaisa"})
        self.assertIsInstance(code, SystemExit)
        self.assertIn("market data comes from 5paisa", str(code))
        md_client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
