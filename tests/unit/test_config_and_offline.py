import json
import socket
import tempfile
import unittest
from datetime import time
from decimal import Decimal as D
from pathlib import Path

from tests import NetworkAccessBlocked
from trading_bot.config import AppSettings, TradingMode, load_settings, settings_from_mapping
from trading_bot.domain import ConfigurationError, LiveTradingDisabledError

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "config.example.json"


class SettingsTests(unittest.TestCase):
    def test_defaults_are_offline(self):
        s = AppSettings()
        self.assertIs(s.mode, TradingMode.OFFLINE)
        self.assertFalse(s.live_trading_enabled)

    def test_live_refused(self):
        with self.assertRaises(LiveTradingDisabledError):
            AppSettings(mode=TradingMode.LIVE)
        with self.assertRaises(LiveTradingDisabledError):
            AppSettings(live_trading_enabled=True)
        with self.assertRaises(LiveTradingDisabledError):
            settings_from_mapping({"mode": "live"})

    def test_paper_mode_requires_instruments(self):
        with self.assertRaises(ConfigurationError):
            AppSettings(mode=TradingMode.PAPER)
        s = settings_from_mapping({"mode": "paper", "instruments": ["RELIANCE", {"symbol": "SBIN", "token": "3045", "tick_size": "0.05"}]})
        self.assertIs(s.mode, TradingMode.PAPER)
        self.assertEqual(s.instruments[1].tick_size, D("0.05"))
        self.assertEqual(s.square_off_time, time(15, 15))

    def test_paper_example_config_loads_and_has_no_secrets(self):
        p = EXAMPLE.with_name("config.paper.json")
        s = load_settings(p)
        self.assertIs(s.mode, TradingMode.PAPER)
        self.assertEqual(s.square_off_time, time(15, 15))
        text = p.read_text().lower()
        for word in ("password", "api_key", "apikey", "secret", "totp", "token", "pin"):
            self.assertNotIn(f'"{word}', text)

    def test_new_sections_strict(self):
        bad = [
            {"strategy": {"rang_minutes": 15}},
            {"strategy": {"name": "vwap"}},
            {"strategy": {"reward_risk": 2.0}},
            {"paper": {"starting_capital": 100000.0}},
            {"paper": {"api_key": "x"}},
            {"feed": {"candle_minutes": 7}},
            {"instruments": ["reliance"]},
            {"instruments": [{"symbol": "SBIN", "token": "3045"}]},
            {"instruments": ["SBIN", "SBIN"]},
            {"strategy": {"range_minutes": 10}, "feed": {"candle_minutes": 15}},
        ]
        for data in bad:
            with self.assertRaises(ConfigurationError, msg=data):
                settings_from_mapping(data)

    def test_example_config_loads(self):
        s = load_settings(EXAMPLE)
        self.assertEqual(s.risk.max_risk_per_trade_pct, D("0.005"))
        self.assertEqual(s.risk.max_trades_per_day, 3)
        self.assertEqual(s.entry_cutoff, time(14, 45))

    def test_example_config_contains_no_secrets(self):
        text = EXAMPLE.read_text().lower()
        for word in ("password", "api_key", "apikey", "secret", "totp", "token", "pin"):
            self.assertNotIn(f'"{word}', text)

    def test_unknown_keys_rejected(self):
        with self.assertRaises(ConfigurationError):
            settings_from_mapping({"risk": {"max_daily_los_pct": "0.01"}})
        with self.assertRaises(ConfigurationError):
            settings_from_mapping({"broker_password": "x"})

    def test_float_decimals_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.json"
            p.write_text(json.dumps({"risk": {"max_daily_loss_pct": 0.01}}))
            with self.assertRaises(ConfigurationError):
                load_settings(p)

    def test_unsafe_flags_in_file_rejected(self):
        for flag in ("allow_leverage", "allow_overnight", "allow_derivatives"):
            with self.assertRaises(ConfigurationError, msg=flag):
                settings_from_mapping({"risk": {flag: True}})

    def test_short_selling_flag_accepted_but_validated(self):
        self.assertTrue(settings_from_mapping({"risk": {"allow_short_selling": True}}).risk.allow_short_selling)
        with self.assertRaises(ConfigurationError):
            settings_from_mapping({"risk": {"allow_short_selling": "yes"}})

    def test_session_times_validated(self):
        with self.assertRaises(ConfigurationError):
            settings_from_mapping({"session": {"entry_cutoff": "15:20", "square_off_time": "15:10"}})


class OfflineGuardTests(unittest.TestCase):
    def test_network_is_blocked_during_tests(self):
        with self.assertRaises(NetworkAccessBlocked):
            socket.create_connection(("127.0.0.1", 5000), timeout=0.1)
        with self.assertRaises(NetworkAccessBlocked):
            socket.getaddrinfo("example.com", 443)
        s = socket.socket()
        try:
            with self.assertRaises(NetworkAccessBlocked):
                s.connect(("127.0.0.1", 5000))
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
