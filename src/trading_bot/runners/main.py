"""Main runner: one trading day of the ORB bot.

    PYTHONPATH=src python3 -m trading_bot.runners.main --env-file .env
    PYTHONPATH=src python3 -m trading_bot.runners.main --config config.local.json --env-file .env
    (same as: python3 -m trading_bot paper [--config ...] --env-file ...)

Without ``--config`` it uses the built-in defaults (``DEFAULTS`` below):
watchlist RELIANCE, HDFCBANK, INFY, SBIN, TCS; at most 3 entries a day
(all symbols together, counted when submitted); one open position at a time;
09:15-09:30 opening range on 1-minute candles; no new entries after 14:45;
square-off from 15:15 IST. ``--watchlist`` and ``--max-trades`` override
either source.

Broker: ``BROKER`` (env or env file; ``angel_one`` or ``fivepaisa``), else ``"broker"``
in the config, else ``angel_one``. It is loaded once into a ``BrokerAdapter``
(``brokers/adapter.py``), the only way to reach a broker; an unknown name stops
the run before login. Paper mode never hands it to the bot: orders are
simulated. Missing order-broker credentials are reported, not fatal, in paper mode.

Market data: ``MARKET_DATA_BROKER`` (``angel_one`` or ``fivepaisa``); unset, it
follows BROKER (fivepaisa -> 5paisa feed, else Angel One). With BROKER=fivepaisa
and PAPER_TRADE=true no Angel One credentials are needed at all
(``brokers/credentials.py``).

Tenants: ``--tenant-id alice`` reads only ``config/alice.env`` (plus optional
``config/alice.json``; WATCHLIST / MAX_TRADES keys in the env file) and
writes everything, kill file included, under ``data/alice/``. See tenants.py.

``PAPER_TRADE`` (environment or env file) defaults to true. Setting it to
false does not switch on live trading: the run is refused, because there is
no live order path in this phase.

Start it any time before 09:15 IST (e.g. from cron at 09:00 on weekdays). It
logs in, connects the market-data feed, waits for the open, builds the
09:15-09:30 opening range from 1-minute candles, trades the breakout, and
force-exits every position from the square-off time (default 15:15 IST),
then exits once flat. Started late, it rebuilds today's candles from history
first (breakouts that already happened are not chased).

Mode: ``"mode": "paper"`` in the config is required. Live order routing is
refused in this phase (settings, ExecutionService and the SmartAPI order
adapter's LIVE environment each block it).

Alerts: entries, exits and errors go to Telegram when TELEGRAM_BOT_TOKEN and
TELEGRAM_CHAT_ID are set. Emergency stop: ``touch KILL``. SIGTERM ends the
day cleanly (summary written, alerts flushed).
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
from dataclasses import dataclass, replace
import sys
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from ..app.cli import _env, _resolve, _setup_logging, read_env_file
from ..app.journal import Journal
from ..app.state import STATE_FILE
from ..app.runner import PaperTradingBot
from ..brokers.adapter import DISPLAY_NAMES, BrokerAdapter, broker_name_from, market_data_broker_from
from ..brokers.credentials import check_credentials, missing_broker_env
from ..brokers.fivepaisa.client import FivePaisaClient, FivePaisaCredentials, FivePaisaError
from ..brokers.smartapi.client import SmartApiClient, SmartApiCredentials, SmartApiError
from ..brokers.smartapi.instruments import ResolvedInstrument
from ..brokers.smartapi.market_data import SmartApiQuoteSource
from ..config.settings import AppSettings, TradingMode, settings_from_mapping
from ..domain.clock import Clock, SystemClock
from ..domain.models import TradingSession
from ..execution.kill_switch import FileKillSwitch
from ..market_data.feed import QuoteSource, StreamingQuoteSource
from ..notifications import Notifier, notifier_from_env
from ..storage.trade_log import TradeLog, TradeLogError, trades_dir_for
from ..tenants import DEFAULT_CONFIG_DIR, DEFAULT_DATA_DIR, Tenant, TenantError

log = logging.getLogger("trading_bot")

DEFAULT_WATCHLIST = ("RELIANCE", "HDFCBANK", "INFY", "SBIN", "TCS")
DEFAULT_MAX_TRADES_PER_DAY = 3

# Built-in paper configuration (same shape as a config file). Anything not
# listed takes the conservative default from RiskLimits / OrbParams.
DEFAULTS: dict = {
    "mode": "paper",
    "instruments": list(DEFAULT_WATCHLIST),
    "risk": {"max_trades_per_day": DEFAULT_MAX_TRADES_PER_DAY, "max_open_positions": 2},
    "strategy": {"name": "orb", "range_minutes": 15, "reward_risk": "2", "max_entries_per_day": 1, "max_range_pct": "0.03"},
    "feed": {"source": "websocket", "poll_interval_seconds": "0.5", "candle_minutes": 1},
    "session": {"entry_cutoff": "14:45", "square_off_time": "15:15"},
}

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def paper_trade_flag(env) -> bool:
    """PAPER_TRADE: unset or empty means true. Unrecognised values are an error, not a guess."""
    raw = (env.get("PAPER_TRADE") or "true").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise SystemExit(f"PAPER_TRADE must be true or false, got {raw!r}")


def build_settings(config: Optional[str] = None, *, watchlist: Optional[Sequence[str]] = None,
                   max_trades: Optional[int] = None) -> AppSettings:
    """Config file if given, else DEFAULTS; then the command-line overrides. Validated by AppSettings."""
    if config is None and watchlist is None and max_trades is None:
        return settings_from_mapping(DEFAULTS)
    if config is not None:
        with open(config, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise SystemExit(f"{config}: settings file must contain a JSON object")
    else:
        data = _copy(DEFAULTS)
    if watchlist is not None:
        data["instruments"] = [s.strip().upper() for s in watchlist if s.strip()]
    if max_trades is not None:
        data["risk"] = {**data.get("risk", {}), "max_trades_per_day": max_trades}
    return settings_from_mapping(data)


def _copy(d: dict) -> dict:
    return {k: (_copy(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v) for k, v in d.items()}


def _log_status(connected: bool, why: str) -> None:
    (log.info if connected else log.warning)("market-data stream %s: %s",
                                              "connected" if connected else "DISCONNECTED", why)


def market_data_client(market_data: str, env) -> Any:
    """A not-yet-logged-in client for the market-data broker (credentials already checked)."""
    if market_data == "fivepaisa":
        return FivePaisaClient(FivePaisaCredentials.from_env(env))
    return SmartApiClient(SmartApiCredentials.from_env(env))


def build_feed(settings: AppSettings, client: Any, resolved: Sequence[ResolvedInstrument],
               clock: Clock, market_data: str = "angel_one") -> tuple[QuoteSource, Optional[object]]:
    """Returns (quote source, stream-or-None). The stream is already started."""
    if market_data == "fivepaisa":
        if settings.feed.source != "websocket":
            raise ValueError("5paisa market data is streamed only: set feed.source to websocket")
        from ..market_data.fivepaisa_feed import start_fivepaisa_feed

        return start_fivepaisa_feed(client, resolved, clock, on_status=_log_status)
    rest = SmartApiQuoteSource(client, resolved, clock)
    if settings.feed.source == "rest":
        return rest, None
    from ..brokers.smartapi.websocket import SmartApiTickStream

    source = StreamingQuoteSource(rest)

    def status(connected: bool, why: str) -> None:
        source.set_connected(connected, why)
        _log_status(connected, why)

    stream = SmartApiTickStream(client.stream_credentials, resolved, clock, source.push, on_status=status)
    stream.start()
    return source, stream


def build_broker(name: str, env, resolved: Sequence[ResolvedInstrument]) -> tuple[Optional[BrokerAdapter], str]:
    """The configured BrokerAdapter, not logged in, and a one-line note for logs and the dashboard.

    Missing credentials do not stop a paper run (nothing is sent to the broker); they are reported.
    """
    missing = missing_broker_env(env, name)
    if missing:
        note = f"{DISPLAY_NAMES[name]}: credentials not set ({', '.join(missing)}); paper trading is unaffected"
        log.info("order broker %s", note)
        return None, note
    try:
        broker = BrokerAdapter(name, env, resolved)
    except (SmartApiError, FivePaisaError) as exc:
        note = f"{DISPLAY_NAMES[name]}: credentials not set ({exc}); paper trading is unaffected"
        log.warning("order broker %s", note)
        return None, note
    note = f"{broker.display_name}: configured; not used in paper mode (orders are simulated)"
    log.info("order broker %s", note)
    return broker, note


def _sigterm_to_interrupt(signum, frame):  # pragma: no cover - signal plumbing
    raise KeyboardInterrupt


def run_day(settings: AppSettings, env, *, kill_file: str = "KILL", clock: Optional[Clock] = None,
            notifier: Optional[Notifier] = None, tenant_id: Optional[str] = None) -> int:
    if not paper_trade_flag(env):
        raise SystemExit("PAPER_TRADE=false: live trading is not enabled in this phase; refusing to run")
    if settings.mode is not TradingMode.PAPER:
        raise SystemExit('config "mode" must be "paper" (live trading is not enabled in this phase)')
    try:
        broker_name = broker_name_from(env, settings)  # BROKER env var, else config "broker"
    except (ValueError, NotImplementedError) as exc:
        raise SystemExit(f"BROKER: {exc}") from None
    try:
        market_data = market_data_broker_from(env, broker_name)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if market_data == "fivepaisa" and settings.feed.source != "websocket":
        raise SystemExit('5paisa market data is streamed only: set "feed": {"source": "websocket"}')
    settings = replace(settings, broker=broker_name)
    clock = clock or SystemClock()
    today = clock.now().date()
    run_dir = Path(settings.journal_dir) / today.isoformat()
    label = settings.mode.value.upper() + (f" {tenant_id}" if tenant_id else "")
    notifier = notifier or notifier_from_env(env, prefix=f"[{label}] ")
    if tenant_id:
        log.info("tenant %s: data in %s", tenant_id, settings.journal_dir)
    report = check_credentials(env, broker_name, paper=True, market_data=market_data)  # paper: market-data keys only
    if not report.ok:
        notifier.close()
        raise SystemExit(report.error())
    log.info("market data: %s; order broker: %s (paper: orders simulated)", DISPLAY_NAMES[market_data],
             DISPLAY_NAMES[broker_name])
    try:  # before login: a trade log that cannot be read stops the run rather than losing records
        trade_log = TradeLog(trades_dir_for(settings.journal_dir))
    except (TradeLogError, OSError) as exc:
        notifier.close()
        raise SystemExit(f"trade log: {exc}") from None
    log.info("trade log: %s", trade_log.root)
    client = market_data_client(market_data, env)
    stream = None
    try:
        client.login()
        resolved = _resolve(settings, Path(settings.journal_dir) / "cache", today)
        broker, broker_note = build_broker(broker_name, env, resolved)
        source, stream = build_feed(settings, client, resolved, clock, market_data)
        session = TradingSession.nse_equity(today, entry_cutoff=settings.entry_cutoff,
                                            square_off=settings.square_off_time, is_trading_day=today.weekday() < 5)
        bot = PaperTradingBot(
            settings=settings, session=session, instruments=[r.instrument for r in resolved], source=source,
            clock=clock, kill_switch=FileKillSwitch(kill_file, clock), journal=Journal(run_dir / "journal.jsonl"),
            notifier=notifier, state_path=run_dir / STATE_FILE, kill_file=kill_file, broker_note=broker_note,
            tenant_id=tenant_id, market_data=market_data, trade_log=trade_log,
        )
        # The BrokerAdapter is deliberately NOT given to the bot: paper mode fills in PaperExecutor, and
        # ExecutionService refuses any LIVE executor (BrokerAdapter reports its broker's LIVE environment).
        summary = bot.run()
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "summary.json").write_text(Journal.dumps(summary), encoding="utf-8")
        print(Journal.dumps(summary))
        return 0
    except (SmartApiError, FivePaisaError) as exc:
        log.error("%s market data: %s", DISPLAY_NAMES[market_data], exc)
        notifier.notify("error", f"Bot stopped: {DISPLAY_NAMES[market_data]} market-data error: {exc}")
        return 2
    except Exception as exc:  # noqa: BLE001 - report, then fail the process
        log.exception("bot crashed")
        notifier.notify("error", f"Bot CRASHED: {type(exc).__name__}: {exc}. Check open positions manually.")
        return 3
    finally:
        if stream is not None:
            stream.stop()
        client.logout()
        notifier.close()


def add_run_arguments(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--config", help="JSON settings file (default: built-in paper defaults)")
    ap.add_argument("--env-file")
    ap.add_argument("--kill-file", help="touch this file to engage the kill switch (default: KILL, or "
                                        "data/<tenant>/KILL with --tenant-id)")
    ap.add_argument("--watchlist", help="comma-separated NSE symbols, e.g. RELIANCE,SBIN")
    ap.add_argument("--max-trades", type=int, help="maximum entries per day (all symbols together)")
    ap.add_argument("--tenant-id", help="run as this tenant: reads only config/<id>.env (and optional "
                                        "config/<id>.json), writes everything under data/<id>/")
    ap.add_argument("--config-dir", default=DEFAULT_CONFIG_DIR, help="tenant config directory (default: config)")
    ap.add_argument("--data-dir", default=DEFAULT_DATA_DIR, help="tenant data directory (default: data)")


def settings_from_args(args: argparse.Namespace) -> AppSettings:
    return run_context(args).settings


@dataclass(frozen=True)
class RunContext:
    """Everything a run (or the dashboard) derives from the command line: settings, env, kill file, tenant."""

    settings: AppSettings
    env: Mapping[str, str]
    kill_file: str
    tenant_id: Optional[str] = None


def _int_or_exit(name: str, value: str) -> int:
    try:
        return int(value)
    except ValueError:
        raise SystemExit(f"{name} must be a whole number, got {value!r}") from None


def tenant_context(tenant: Tenant, *, config: Optional[str] = None, watchlist: Optional[Sequence[str]] = None,
                   max_trades: Optional[int] = None) -> RunContext:
    """A tenant's run context. Reads only config/<id>.env (never the shell environment)."""
    if not tenant.env_path.is_file():
        raise SystemExit(f"tenant {tenant.tenant_id!r}: {tenant.env_path} not found")
    env = read_env_file(tenant.env_path)  # refuses files readable by group/others
    if config is None and tenant.json_path.is_file():
        config = str(tenant.json_path)
    if watchlist is None and env.get("WATCHLIST", "").strip():
        watchlist = env["WATCHLIST"].split(",")
    if max_trades is None and env.get("MAX_TRADES", "").strip():
        max_trades = _int_or_exit("MAX_TRADES", env["MAX_TRADES"].strip())
    settings = replace(build_settings(config, watchlist=watchlist, max_trades=max_trades),
                       journal_dir=str(tenant.data_dir))
    return RunContext(settings, env, str(tenant.kill_file), tenant.tenant_id)


def run_context(args: argparse.Namespace) -> RunContext:
    watchlist = args.watchlist.split(",") if getattr(args, "watchlist", None) else None
    max_trades = getattr(args, "max_trades", None)
    tenant_id = getattr(args, "tenant_id", None)
    if tenant_id:
        if args.env_file:
            raise SystemExit("--env-file cannot be used with --tenant-id (the tenant's file is config/<id>.env)")
        if args.kill_file:
            raise SystemExit("--kill-file cannot be used with --tenant-id (it is data/<id>/KILL)")
        try:
            tenant = Tenant.at(tenant_id, args.config_dir, args.data_dir)
        except TenantError as exc:
            raise SystemExit(str(exc)) from None
        return tenant_context(tenant, config=args.config, watchlist=watchlist, max_trades=max_trades)
    settings = build_settings(args.config, watchlist=watchlist, max_trades=max_trades)
    return RunContext(settings, _env(args), args.kill_file or "KILL")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="trading_bot.runners.main", description="NSE intraday ORB bot: run one day")
    add_run_arguments(ap)
    args = ap.parse_args(argv)
    ctx = run_context(args)
    clock = SystemClock()
    _setup_logging(Path(ctx.settings.journal_dir) / clock.now().date().isoformat() / "bot.log")
    signal.signal(signal.SIGTERM, _sigterm_to_interrupt)
    return run_day(ctx.settings, ctx.env, kill_file=ctx.kill_file, clock=clock, tenant_id=ctx.tenant_id)


if __name__ == "__main__":
    sys.exit(main())
