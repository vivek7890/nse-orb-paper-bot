"""Strategies must not be able to reach broker execution."""

import ast
import dataclasses
import unittest
from pathlib import Path

import trading_bot.strategies as strategies_pkg
from trading_bot.domain import ManualClock
from trading_bot.strategies import Strategy, StrategyContext

from .helpers import NOW, RELIANCE, session, tick

SRC = Path(strategies_pkg.__file__).resolve().parent
FORBIDDEN = ("brokers", "execution", "orders", "risk", "positions", "config")
FORBIDDEN_STDLIB = ("socket", "http", "urllib", "requests", "ssl", "subprocess", "websocket", "SmartApi", "py5paisa",
                    "httpx")


def imported_modules(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                yield a.name
        elif isinstance(node, ast.ImportFrom):
            yield ("." * node.level) + (node.module or "")


class StaticIsolationTests(unittest.TestCase):
    def test_strategy_package_imports_only_domain(self):
        files = list(SRC.glob("*.py"))
        self.assertTrue(files)
        for f in files:
            for mod in imported_modules(f):
                parts = mod.lstrip(".").split(".")
                for bad in FORBIDDEN:
                    self.assertFalse(bad in parts and not parts[0] == "domain",
                                     f"{f.name} imports {mod}")
                self.assertNotIn(parts[0], FORBIDDEN_STDLIB, f"{f.name} imports {mod}")

    def test_no_broker_sdk_imported_anywhere(self):
        """Owner decisions 2026-12-07: own HTTP clients, not the SmartAPI / py5paisa SDKs."""
        for f in SRC.parent.rglob("*.py"):
            for mod in imported_modules(f):
                self.assertNotIn(mod.split(".")[0], ("SmartApi", "py5paisa", "httpx", "requests"), f)

    def test_network_access_confined_to_smartapi_client(self):
        """Only the SmartAPI REST client, its WebSocket, the instrument-master download,
        Telegram alerts, the 5paisa REST client and market feed, and the local dashboard (127.0.0.1 only) may
        use the network."""
        allowed = {"brokers/smartapi/client.py", "brokers/smartapi/instruments.py",
                   "brokers/smartapi/websocket.py", "notifications/telegram.py",
                   "brokers/fivepaisa/client.py", "brokers/fivepaisa/get_token.py", "market_data/fivepaisa_feed.py",
                   "dashboard/app.py"}
        root = SRC.parent
        checked = 0
        for f in root.rglob("*.py"):
            rel = f.relative_to(root).as_posix()
            checked += 1
            if rel in allowed:
                continue
            for mod in imported_modules(f):
                self.assertNotIn(mod.split(".")[0], FORBIDDEN_STDLIB, f"{rel} imports {mod}")
        self.assertGreater(checked, 30)


class RuntimeIsolationTests(unittest.TestCase):
    def test_context_contains_only_data(self):
        allowed = {"now", "session", "instrument", "latest_tick", "recent_candles", "position_quantity"}
        self.assertEqual({f.name for f in dataclasses.fields(StrategyContext)}, allowed)
        ctx = StrategyContext(NOW, session(), RELIANCE, tick(), (), 0)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            ctx.position_quantity = 100  # type: ignore[misc]

    def test_strategy_base_has_no_execution_hooks(self):
        names = {n for n in dir(Strategy) if not n.startswith("__")}
        for word in ("submit", "order", "broker", "execute", "cancel", "risk"):
            self.assertFalse(any(word in n.lower() for n in names), (word, names))

    def test_strategy_sees_no_executor_at_runtime(self):
        from .test_execution_service import Harness

        h = Harness()
        h.svc.on_tick(tick())
        ctx = h.strategy.contexts[0]
        self.assertIsInstance(ctx, StrategyContext)
        for f in dataclasses.fields(ctx):
            value = getattr(ctx, f.name)
            self.assertNotIn(type(value).__module__.split(".")[1] if "." in type(value).__module__ else "",
                             ("brokers", "execution", "orders"), f.name)
        self.assertFalse(hasattr(h.strategy, "_ExecutionService__executor"))
        _ = ManualClock  # imported to document that strategies get time only via ctx.now


if __name__ == "__main__":
    unittest.main()
