"""Multi-tenant: tenant ids and paths, isolated env/data per tenant, password hashes, logins, /admin."""

import argparse
import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from trading_bot.app.state import write_state_file
from trading_bot.dashboard.auth import LoginLimiter, hash_password, valid_hash, verify_password
from trading_bot.domain import IST
from trading_bot.runners import main as runner_main
from trading_bot.tenants import Tenant, TenantError, list_tenants, validate_tenant_id

try:
    import flask  # noqa: F401
    HAVE_FLASK = True
except ImportError:
    HAVE_FLASK = False

NOW = datetime(2026, 12, 7, 11, 0, tzinfo=IST)
SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
ANGEL = {"ANGEL_API_KEY": "k", "ANGEL_CLIENT_CODE": "c", "ANGEL_PIN": "1", "ANGEL_TOTP_SECRET": SECRET}
PASSWORDS = {"alice": "alice-password-1", "bob": "bob-password-22", "admin": "admin-password-333"}
_HASHES = {}


def pw_hash(who):
    if who not in _HASHES:
        _HASHES[who] = hash_password(PASSWORDS[who])
    return _HASHES[who]


def write_env(path: Path, values: dict, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    os.chmod(path, mode)


class _Dirs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config_dir, self.data_dir = self.root / "config", self.root / "data"

    def args(self, *argv):
        ap = argparse.ArgumentParser()
        runner_main.add_run_arguments(ap)
        return ap.parse_args(["--config-dir", str(self.config_dir), "--data-dir", str(self.data_dir), *argv])


class TenantPathTests(_Dirs):
    def test_ids_are_safe_names(self):
        for ok in ("alice", "a", "team-7", "x_1"):
            self.assertEqual(validate_tenant_id(ok), ok)
        for bad in ("", "../alice", "a/b", "Alice", "_admin", "-x", "a" * 33, None, "al ice", "alice.env"):
            with self.subTest(bad=bad), self.assertRaises(TenantError):
                validate_tenant_id(bad)

    def test_paths(self):
        t = Tenant.at("alice", self.config_dir, self.data_dir)
        self.assertEqual((t.env_path, t.json_path, t.data_dir, t.kill_file),
                         (self.config_dir / "alice.env", self.config_dir / "alice.json",
                          self.data_dir / "alice", self.data_dir / "alice" / "KILL"))

    def test_list_tenants_skips_admin_and_bad_names(self):
        for name in ("alice", "bob", "_admin", "Bad Name"):
            write_env(self.config_dir / f"{name}.env", {})
        (self.config_dir / "alice.json").write_text("{}")
        self.assertEqual(list_tenants(self.config_dir), ["alice", "bob"])
        self.assertEqual(list_tenants(self.root / "missing"), [])


class RunContextTests(_Dirs):
    def test_tenant_reads_only_its_own_env_file(self):
        write_env(self.config_dir / "alice.env", {**ANGEL, "BROKER": "fivepaisa", "WATCHLIST": "sbin, tcs",
                                                  "MAX_TRADES": "2"})
        with mock.patch.dict(os.environ, {"ANGEL_API_KEY": "OPERATOR-KEY", "TELEGRAM_BOT_TOKEN": "operator"}):
            ctx = runner_main.run_context(self.args("--tenant-id", "alice"))
        self.assertEqual(ctx.env["ANGEL_API_KEY"], "k")
        self.assertNotIn("TELEGRAM_BOT_TOKEN", ctx.env)  # shell environment never leaks into a tenant run
        self.assertEqual(ctx.tenant_id, "alice")
        self.assertEqual(Path(ctx.settings.journal_dir), self.data_dir / "alice")
        self.assertEqual(Path(ctx.kill_file), self.data_dir / "alice" / "KILL")
        self.assertEqual([i.symbol for i in ctx.settings.instruments], ["SBIN", "TCS"])
        self.assertEqual(ctx.settings.risk.max_trades_per_day, 2)

    def test_tenant_json_and_cli_overrides(self):
        write_env(self.config_dir / "bob.env", {**ANGEL, "MAX_TRADES": "2"})
        cfg = json.loads((Path(__file__).parents[2] / "examples" / "config.paper.json").read_text())
        cfg["instruments"] = ["INFY"]
        (self.config_dir / "bob.json").write_text(json.dumps(cfg))
        ctx = runner_main.run_context(self.args("--tenant-id", "bob", "--max-trades", "1"))
        self.assertEqual([i.symbol for i in ctx.settings.instruments], ["INFY"])
        self.assertEqual(ctx.settings.risk.max_trades_per_day, 1)  # CLI beats env beats json
        self.assertEqual(Path(ctx.settings.journal_dir), self.data_dir / "bob")  # json journal_dir ignored

    def test_refusals(self):
        write_env(self.config_dir / "alice.env", ANGEL)
        cases = [(("--tenant-id", "nobody"), "not found"), (("--tenant-id", "../alice"), "invalid tenant id"),
                 (("--tenant-id", "alice", "--env-file", ".env"), "--env-file"),
                 (("--tenant-id", "alice", "--kill-file", "KILL"), "--kill-file")]
        for argv, msg in cases:
            with self.subTest(argv), self.assertRaisesRegex(SystemExit, re.escape(msg)):
                runner_main.run_context(self.args(*argv))
        write_env(self.config_dir / "carol.env", ANGEL, mode=0o644)
        with self.assertRaisesRegex(SystemExit, "readable by group/others"):
            runner_main.run_context(self.args("--tenant-id", "carol"))
        write_env(self.config_dir / "dave.env", {**ANGEL, "MAX_TRADES": "three"})
        with self.assertRaisesRegex(SystemExit, "MAX_TRADES"):
            runner_main.run_context(self.args("--tenant-id", "dave"))

    def test_without_tenant_behaves_as_before(self):
        ctx = runner_main.run_context(self.args())
        self.assertEqual((ctx.tenant_id, ctx.kill_file, ctx.settings.journal_dir), (None, "KILL", "runs"))

    def test_run_day_passes_tenant_to_bot(self):
        bot_cls = mock.Mock()
        bot_cls.return_value.run.return_value = {}
        patches = [mock.patch.object(runner_main, "SmartApiClient"),
                   mock.patch.object(runner_main, "_resolve", return_value=[]),
                   mock.patch.object(runner_main, "build_feed", return_value=(mock.Mock(), None)),
                   mock.patch.object(runner_main, "PaperTradingBot", bot_cls)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        write_env(self.config_dir / "alice.env", ANGEL)
        ctx = runner_main.run_context(self.args("--tenant-id", "alice"))
        from trading_bot.notifications import RecordingNotifier

        runner_main.run_day(ctx.settings, ctx.env, kill_file=ctx.kill_file, tenant_id="alice",
                            notifier=RecordingNotifier())
        kw = bot_cls.call_args.kwargs
        self.assertEqual(kw["tenant_id"], "alice")
        self.assertEqual(Path(kw["state_path"]).parents[1], self.data_dir / "alice")
        self.assertEqual(Path(kw["kill_file"]), self.data_dir / "alice" / "KILL")


class AuthTests(unittest.TestCase):
    def test_hash_and_verify(self):
        h = pw_hash("alice")
        self.assertTrue(valid_hash(h))
        self.assertTrue(h.startswith("scrypt$16384$8$1$"))
        self.assertNotIn(PASSWORDS["alice"], h)
        self.assertTrue(verify_password(PASSWORDS["alice"], h))
        self.assertFalse(verify_password("wrong-password", h))
        self.assertFalse(verify_password(PASSWORDS["alice"], None))
        self.assertFalse(verify_password(PASSWORDS["alice"], "plaintext"))
        self.assertNotEqual(hash_password(PASSWORDS["alice"]), h)  # salted
        with self.assertRaises(ValueError):
            hash_password("short")

    def test_limiter_locks_and_expires(self):
        t = [0.0]
        lim = LoginLimiter(max_failures=3, window=60, lockout=100, clock=lambda: t[0])
        for _ in range(2):
            lim.failed("user:a", "addr:1")
        self.assertEqual(lim.locked("user:a"), 0)
        lim.failed("user:a", "addr:1")
        self.assertEqual(lim.locked("user:a", "addr:9"), 100)
        self.assertEqual(lim.locked("user:b", "addr:1"), 100)  # same address, other user: also locked
        t[0] = 101
        self.assertEqual(lim.locked("user:a", "addr:1"), 0)


@unittest.skipUnless(HAVE_FLASK, "Flask not installed (run with .venv/bin/python)")
class MultiTenantDashboardTests(_Dirs):
    def setUp(self):
        super().setUp()
        write_env(self.config_dir / "alice.env", {**ANGEL, "DASHBOARD_PASSWORD_HASH": pw_hash("alice"),
                                                  "WATCHLIST": "RELIANCE"})
        write_env(self.config_dir / "bob.env", {**ANGEL, "BROKER": "fivepaisa", "DASHBOARD_USERNAME": "bobby",
                                                "DASHBOARD_PASSWORD_HASH": pw_hash("bob"), "WATCHLIST": "TCS"})
        write_env(self.config_dir / "carol.env", ANGEL)  # no password: listed, cannot sign in
        write_env(self.config_dir / "_admin.env", {"ADMIN_USERNAME": "root", "ADMIN_PASSWORD_HASH": pw_hash("admin")})
        for tid, sym, pnl in (("alice", "RELIANCE", "500"), ("bob", "TCS", "-120")):
            write_state_file(self.data_dir / tid / NOW.date().isoformat() / "state.json", {
                "running": True, "pid": os.getpid(), "updated_at": (NOW - timedelta(seconds=3)).isoformat(),
                "mode": "paper", "broker": "fivepaisa" if tid == "bob" else "angel_one", "tenant_id": tid,
                "kill_switch": {"engaged": False}, "feed": {"source": "websocket", "consecutive_errors": 0},
                "entries_today": 1, "max_trades_per_day": 3,
                "trades": [{"symbol": sym, "status": "CLOSED", "qty": 5, "entry_price": "100", "exit_price": "110",
                            "pnl": pnl, "entry_time": None, "exit_time": None}],
                "watchlist": [{"symbol": sym, "last_price": "101"}],
                "risk": {"realized_pnl": pnl, "unrealized_pnl": "0"}})
            from trading_bot.storage.trade_log import TradeLog

            tl = TradeLog(self.data_dir / tid / "trades")
            tl.open_trade({"trade_id": f"T-{sym}", "symbol": sym, "entry_time": "2026-12-07T09:40:00+05:30",
                           "entry_price": "100", "quantity": 5})
            tl.close_trade(f"T-{sym}", "110" if pnl == "500" else "90", "TARGET", "2026-12-07T10:00:00+05:30",
                           quantity=50 if pnl == "500" else 6)
        from trading_bot.dashboard.app import create_multi_tenant_app, load_tenant_directory

        self.directory = load_tenant_directory(self.config_dir, self.data_dir)
        self.t = [0.0]
        self.app = create_multi_tenant_app(self.directory, now=lambda: NOW,
                                           limiter=LoginLimiter(clock=lambda: self.t[0]))
        self.app.testing = True
        self.c = self.app.test_client()

    def token(self, path="/login"):
        return re.search(r'name="token" value="([^"]+)"', self.c.get(path).get_data(as_text=True)).group(1)

    def login(self, user, password):
        return self.c.post("/login", data={"username": user, "password": password, "token": self.token()},
                           follow_redirects=True)

    def html(self, path):
        r = self.c.get(path)
        return r.status_code, r.get_data(as_text=True)

    def test_everything_needs_login(self):
        for path in ("/", "/trades", "/watchlist", "/risk", "/logs", "/logs.txt", "/killswitch", "/admin"):
            r = self.c.get(path)
            self.assertEqual((r.status_code, r.headers["Location"]), (303, "/login"), path)
        self.assertEqual(self.c.post("/killswitch/activate", data={"confirm": "CONFIRM"}).status_code, 403)

    def test_tenant_sees_only_own_data(self):
        page = self.login("alice", PASSWORDS["alice"]).get_data(as_text=True)
        self.assertIn("alice · tenant alice", page)
        for path in ("/", "/trades", "/watchlist", "/risk"):
            _, html = self.html(path)
            self.assertNotIn("TCS", html, path)
            self.assertNotIn("bobby", html, path)
        _, trades = self.html("/trades")
        self.assertIn("RELIANCE", trades)
        self.assertIn("+₹500.00", trades)
        self.assertEqual(self.c.get("/admin").status_code, 403)

    def test_custom_username_and_broker(self):
        self.login("bobby", PASSWORDS["bob"])
        _, home = self.html("/")
        self.assertIn("Broker: 5paisa", home)
        self.assertIn("-₹120.00", home)
        self.assertEqual(self.login("bob", PASSWORDS["bob"]).request.path, "/login")  # tenant id is not the login

    def test_tenant_kill_switch_is_their_own(self):
        self.login("alice", PASSWORDS["alice"])
        self.c.post("/killswitch/activate", data={"confirm": "CONFIRM", "token": self.token("/killswitch")})
        self.assertTrue((self.data_dir / "alice" / "KILL").exists())
        self.assertFalse((self.data_dir / "bob" / "KILL").exists())
        self.assertIn("alice", (self.data_dir / "alice" / "KILL").read_text())

    def test_admin_overview(self):
        page = self.login("root", PASSWORDS["admin"]).get_data(as_text=True)
        self.assertIn("All tenants", page)
        for text in ("alice", "bob", "bobby", "carol", "no password", "+₹380.00", "Angel One", "5paisa", "2 running"):
            self.assertIn(text, page)
        r = self.c.get("/")
        self.assertEqual((r.status_code, r.headers["Location"]), (303, "/admin"))  # admin has no tenant pages
        self.assertEqual(self.c.post("/killswitch/activate",
                                     data={"confirm": "CONFIRM", "token": self.token("/admin")}).status_code, 303)
        self.assertFalse(any(self.data_dir.glob("*/KILL")))  # admin cannot flip tenants' switches

    def test_wrong_password_and_lockout(self):
        page = self.login("alice", "nope-nope-nope").get_data(as_text=True)
        self.assertIn("Wrong username or password", page)
        self.assertIn("Wrong username or password", self.login("nobody", "x" * 12).get_data(as_text=True))
        for _ in range(4):
            self.login("alice", "nope-nope-nope")
        page = self.login("alice", PASSWORDS["alice"]).get_data(as_text=True)
        self.assertIn("Too many failed attempts", page)  # right password, still locked
        self.t[0] += 901
        self.assertIn("tenant alice", self.login("alice", PASSWORDS["alice"]).get_data(as_text=True))

    def test_no_password_tenant_cannot_sign_in(self):
        self.assertTrue(self.directory.tenants["carol"].problem)
        self.assertIn("Wrong username or password", self.login("carol", "").get_data(as_text=True))

    def test_session_rotates_and_logout(self):
        before = self.token()
        self.login("alice", PASSWORDS["alice"])
        after = self.token("/")
        self.assertNotEqual(before, after)  # fresh session on login
        self.c.post("/logout", data={"token": after})
        self.assertEqual(self.c.get("/").status_code, 303)

    def test_tampered_session_cookie_rejected(self):
        self.login("alice", PASSWORDS["alice"])
        cookie = self.c.get_cookie("tb_session")
        self.c.set_cookie("tb_session", cookie.value[:-3] + "AAA")
        self.assertEqual(self.c.get("/").status_code, 303)

    def test_bad_tenant_files_are_reported_not_fatal(self):
        write_env(self.config_dir / "eve.env", ANGEL, mode=0o644)
        write_env(self.config_dir / "mallory.env", {**ANGEL, "DASHBOARD_USERNAME": "alice",
                                                    "DASHBOARD_PASSWORD_HASH": pw_hash("bob")})
        from trading_bot.dashboard.app import load_tenant_directory

        d = load_tenant_directory(self.config_dir, self.data_dir)
        self.assertIn("readable by group/others", d.tenants["eve"].problem)
        self.assertIn("already used by alice", d.tenants["mallory"].problem)
        self.assertFalse(d.tenants["mallory"].can_login)
        self.assertEqual(d.by_username("alice").tenant_id, "alice")

    def test_broker_credentials_not_kept_by_dashboard(self):
        for entry in self.directory.tenants.values():
            self.assertNotIn("k", vars(entry).values())
            self.assertFalse(hasattr(entry, "env"))


if __name__ == "__main__":
    unittest.main()
