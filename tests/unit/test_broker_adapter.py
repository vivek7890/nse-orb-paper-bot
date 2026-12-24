"""BrokerAdapter: selection by BROKER / config, errors, delegation, and that it stays out of paper trading."""

import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from unittest import mock

from trading_bot.brokers.adapter import (
    BROKERS,
    BrokerAdapter,
    broker_name_from,
    normalize_broker_name,
)
from trading_bot.brokers.fivepaisa.adapter import FivePaisaAdapter
from trading_bot.brokers.fivepaisa.client import FivePaisaError
from trading_bot.brokers.interfaces import BrokerEnvironment, OrderExecutor, PositionProvider
from trading_bot.brokers.smartapi.client import SmartApiError
from trading_bot.brokers.smartapi.instruments import ResolvedInstrument
from trading_bot.brokers.smartapi.orders import AngelOneAdapter
from trading_bot.config import settings as settings_mod
from trading_bot.config.settings import AppSettings
from trading_bot.domain import IST, ManualClock
from trading_bot.domain.errors import LiveTradingDisabledError
from trading_bot.execution.kill_switch import InMemoryKillSwitch
from trading_bot.execution.service import ExecutionService
from trading_bot.market_data.feed import StreamingQuoteSource
from trading_bot.notifications import RecordingNotifier
from trading_bot.orders.manager import OrderManager
from trading_bot.positions.tracker import PositionTracker
from trading_bot.risk.engine import RiskEngine
from trading_bot.runners import main as runner_main
from trading_bot.strategies.orb import OpeningRangeBreakout

from .helpers import NOW, RELIANCE, TCS, entry_request, session

SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
ANGEL = {"ANGEL_API_KEY": "k", "ANGEL_CLIENT_CODE": "c", "ANGEL_PIN": "1", "ANGEL_TOTP_SECRET": SECRET}
FIVE = {"FIVEPAISA_USER_KEY": "u", "FIVEPAISA_ENCRYPTION_KEY": "e", "FIVEPAISA_USER_ID": "i",
        "FIVEPAISA_CLIENT_CODE": "c", "FIVEPAISA_PIN": "1", "FIVEPAISA_TOTP_SECRET": SECRET}
ENV = {**ANGEL, **FIVE}
RESOLVED = [ResolvedInstrument(RELIANCE, "2885"), ResolvedInstrument(TCS, "11536")]


class SelectionTests(unittest.TestCase):
    def test_loads_adapter_named_by_broker_env_var(self):
        for env_value, cls, name in [("fivepaisa", FivePaisaAdapter, "fivepaisa"),
                                     ("angel_one", AngelOneAdapter, "angel_one"),
                                     ("angelone", AngelOneAdapter, "angel_one"),
                                     (" FivePaisa ", FivePaisaAdapter, "fivepaisa")]:
            with self.subTest(env_value):
                env = {**ENV, "BROKER": env_value}
                b = BrokerAdapter(broker_name_from(env), env, RESOLVED)
                self.assertIsInstance(b._broker, cls)
                self.assertEqual(b.broker_name, name)
                self.assertFalse(b.is_logged_in)  # construction never logs in

    def test_env_overrides_config_and_default(self):
        cfg = AppSettings(broker="fivepaisa")
        self.assertEqual(broker_name_from({}, cfg), "fivepaisa")
        self.assertEqual(broker_name_from({"BROKER": "angel_one"}, cfg), "angel_one")
        self.assertEqual(broker_name_from({"BROKER": ""}, cfg), "fivepaisa")  # empty = unset
        self.assertEqual(broker_name_from({}), "angel_one")

    def test_unknown_broker_raises_value_error(self):
        for bad in ("icici", "", None, 5):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                BrokerAdapter(bad, ENV, RESOLVED)
        with self.assertRaises(ValueError):
            broker_name_from({"BROKER": "icici"})

    def test_planned_brokers_not_implemented(self):
        for name in ("zerodha", "upstox"):
            with self.subTest(name), self.assertRaisesRegex(NotImplementedError, "Adapter: TODO"):
                BrokerAdapter(name, ENV, RESOLVED)

    def test_missing_credentials_raise_the_broker_error(self):
        with self.assertRaises(FivePaisaError):
            BrokerAdapter("fivepaisa", ANGEL, RESOLVED)
        with self.assertRaises(SmartApiError):
            BrokerAdapter("angel_one", FIVE, RESOLVED)

    def test_settings_and_adapter_agree_on_names(self):
        self.assertEqual(settings_mod.BROKERS, BROKERS)
        for alias in settings_mod.BROKER_ALIASES:
            self.assertEqual(AppSettings(broker=alias).broker, normalize_broker_name(alias))


class DelegationTests(unittest.TestCase):
    def setUp(self):
        self.inner = mock.MagicMock(spec=AngelOneAdapter)
        self.b = BrokerAdapter.wrapping("angel_one", self.inner)

    def test_all_interface_methods_delegate(self):
        req = entry_request()
        cases = [
            (lambda: self.b.place_order("ORD-1", req), "submit_order", ("ORD-1", req)),
            (lambda: self.b.submit_order("ORD-1", req), "submit_order", ("ORD-1", req)),
            (lambda: self.b.cancel_order("ORD-1", "B1"), "cancel_order", ("ORD-1", "B1")),
            (lambda: self.b.order_book(), "list_order_reports", ()),
            (lambda: self.b.list_order_reports(), "list_order_reports", ()),
            (lambda: self.b.get_order_status("B1"), "get_order_report", ("B1",)),
            (lambda: self.b.get_order_report("B1"), "get_order_report", ("B1",)),
            (lambda: self.b.position_book(), "get_positions", ()),
            (lambda: self.b.get_positions(), "get_positions", ()),
            (lambda: self.b.health_check(), "health_check", ()),
            (lambda: self.b.login(), "login", ()),
            (lambda: self.b.logout(), "logout", ()),
        ]
        for call, method, args in cases:
            with self.subTest(method=method):
                self.inner.reset_mock()
                sentinel = object()
                getattr(self.inner, method).return_value = sentinel
                result = call()
                getattr(self.inner, method).assert_called_once_with(*args)
                if method not in ("login", "logout"):
                    self.assertIs(result, sentinel)

    def test_context_manager_and_properties(self):
        with self.b as b:
            self.assertIs(b, self.b)
        self.inner.login.assert_called_once_with()
        self.inner.logout.assert_called_once_with()
        self.inner.environment = BrokerEnvironment.LIVE
        self.inner.is_logged_in = True
        self.inner.unmanaged_positions = [{"symbol": "ITC", "netqty": 5}]
        self.assertIs(self.b.environment, BrokerEnvironment.LIVE)
        self.assertTrue(self.b.is_logged_in)
        self.assertEqual(self.b.unmanaged_positions, [{"symbol": "ITC", "netqty": 5}])
        self.assertEqual((self.b.broker_name, self.b.display_name), ("angel_one", "Angel One"))

    def test_is_an_order_executor_and_position_provider(self):
        self.assertIsInstance(self.b, OrderExecutor)
        self.assertIsInstance(self.b, PositionProvider)


class StillRefusedTests(unittest.TestCase):
    def test_execution_service_refuses_broker_adapter(self):
        for name in BROKERS:
            with self.subTest(name):
                b = BrokerAdapter(name, ENV, RESOLVED)
                self.assertIs(b.environment, BrokerEnvironment.LIVE)
                clock = ManualClock(NOW)
                with self.assertRaises(LiveTradingDisabledError):
                    ExecutionService(settings=AppSettings(), session=session(), instrument=RELIANCE,
                                     strategy=OpeningRangeBreakout(), risk_engine=RiskEngine(AppSettings().risk),
                                     order_manager=OrderManager(clock), position_tracker=PositionTracker(),
                                     executor=b, kill_switch=InMemoryKillSwitch(), clock=clock)


class RunnerMainTests(unittest.TestCase):
    """runners/main.py reads BROKER, builds the BrokerAdapter, and never gives it to the paper bot."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.settings = replace(runner_main.build_settings(), journal_dir=tmp.name)
        self.clock = ManualClock(datetime(2026, 12, 7, 9, 0, tzinfo=IST))
        self.client = mock.Mock()
        self.bot_cls = mock.Mock()
        self.bot_cls.return_value.run.return_value = {}
        for target, value in [("SmartApiClient", mock.Mock(return_value=self.client)),
                              ("_resolve", mock.Mock(return_value=RESOLVED)),
                              ("build_feed", mock.Mock(return_value=(StreamingQuoteSource(mock.Mock()), None))),
                              ("PaperTradingBot", self.bot_cls)]:
            p = mock.patch.object(runner_main, target, value)
            p.start()
            self.addCleanup(p.stop)

    def run_day(self, env):
        return runner_main.run_day(self.settings, env, clock=self.clock, notifier=RecordingNotifier(),
                                   kill_file=f"{self.settings.journal_dir}/KILL")

    def test_reads_broker_from_env_and_records_it(self):
        self.assertEqual(self.run_day({**ENV, "BROKER": "fivepaisa", "MARKET_DATA_BROKER": "angel_one"}), 0)
        kwargs = self.bot_cls.call_args.kwargs
        self.assertEqual(kwargs["settings"].broker, "fivepaisa")
        self.assertIn("5paisa: configured; not used in paper mode", kwargs["broker_note"])
        for value in kwargs.values():  # the bot never receives a broker
            self.assertNotIsInstance(value, BrokerAdapter)

    def test_missing_broker_credentials_do_not_stop_paper_trading(self):
        self.assertEqual(self.run_day({**ANGEL, "BROKER": "fivepaisa", "MARKET_DATA_BROKER": "angel_one"}), 0)
        self.assertIn("credentials not set", self.bot_cls.call_args.kwargs["broker_note"])

    def test_unknown_or_planned_broker_stops_before_login(self):
        for bad in ("icici", "zerodha"):
            with self.subTest(bad), self.assertRaisesRegex(SystemExit, "BROKER"):
                self.run_day({**ENV, "BROKER": bad})
        self.client.login.assert_not_called()


if __name__ == "__main__":
    unittest.main()
