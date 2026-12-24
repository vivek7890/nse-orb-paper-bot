"""Command line entry point.

    python -m trading_bot check [--config config.paper.json] [--env-file .env]
    python -m trading_bot paper [--config config.paper.json] [--env-file .env]   (= runners.main)

Without --config both use the built-in paper defaults (runners.main.DEFAULTS).

Credentials are read from the environment (optionally loaded from an env
file that must not be readable by group/others):

    ANGEL_*      when Angel One supplies market data (BROKER=angel_one, or MARKET_DATA_BROKER=angel_one)
    FIVEPAISA_*  when 5paisa supplies market data (BROKER=fivepaisa / MARKET_DATA_BROKER=fivepaisa)
    The order broker's keys are required only when PAPER_TRADE=false (see brokers/credentials.py).

``check`` sends a Telegram test message (if configured), logs in, resolves
the instruments, prints one parsed REST quote per symbol and, with the
WebSocket feed, listens to the stream for ``--stream-seconds``. Finally it logs in to the
order broker (``BROKER`` env var, else ``"broker"`` in the config) and reads its order and position books (read-only). Run it first: it verifies credentials and that the quote format is
parsed correctly before a trading day depends on it.
"""

from __future__ import annotations

import argparse
import logging
import os
import stat
import sys
from datetime import time
from pathlib import Path
from typing import Mapping

from ..brokers.fivepaisa.client import FivePaisaError
from ..brokers.smartapi.client import SmartApiClient, SmartApiCredentials, SmartApiError
from ..brokers.smartapi.instruments import ResolvedInstrument, resolve
from ..brokers.smartapi.market_data import SmartApiQuoteSource
from ..config.settings import AppSettings, TradingMode
from ..domain.clock import SystemClock
from ..domain.enums import Exchange, Segment
from ..domain.models import Instrument
from ..notifications import TelegramNotifier, notifier_from_env

log = logging.getLogger("trading_bot")


def read_env_file(path: Path) -> dict[str, str]:
    st = path.stat()
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise SystemExit(f"{path} is readable by group/others; run: chmod 600 {path}")
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip().removeprefix("export ").strip()] = v.strip().strip('"').strip("'")
    return out


def _env(args: argparse.Namespace) -> Mapping[str, str]:
    env = dict(os.environ)
    if args.env_file:
        env.update(read_env_file(Path(args.env_file)))
    return env


def _resolve(settings: AppSettings, cache_dir: Path, today) -> list[ResolvedInstrument]:
    overrides = {
        i.symbol: ResolvedInstrument(Instrument(i.symbol, Exchange.NSE, Segment.CASH_EQUITY, tick_size=i.tick_size), i.token)
        for i in settings.instruments if i.token is not None
    }
    return resolve([i.symbol for i in settings.instruments], cache_dir, today, overrides)


def _setup_logging(log_file: Path | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                        handlers=handlers, force=True)


def _check_stream(settings: AppSettings, client, resolved: list[ResolvedInstrument], clock,
                  seconds: float, market_data: str = "angel_one") -> bool:
    import time

    from ..runners.main import build_feed

    source, stream = build_feed(settings, client, resolved, clock, market_data)
    try:
        time.sleep(seconds)
        ticks = source.fetch_ticks([r.instrument for r in resolved])
    except Exception as exc:  # noqa: BLE001
        print(f"WEBSOCKET: no ticks ({exc})")
        return False
    finally:
        stream.stop()
    counts = {r.instrument.symbol: 0 for r in resolved}
    last = {}
    for t in ticks:
        counts[t.instrument.symbol] += 1
        last[t.instrument.symbol] = t
    now = clock.now()
    for sym, n in counts.items():
        t = last.get(sym)
        detail = (f"ltp {t.last_price} bid {t.bid} ask {t.ask} vol {t.volume} "
                  f"age {(now - t.exchange_timestamp).total_seconds():.1f}s") if t else "NO TICKS"
        print(f"WS {sym:<12} {n:>4} ticks in {seconds:.0f}s  {detail}")
    print(f"dropped packets: {stream.dropped_packets}")
    return all(counts.values())


def _check_broker(broker: str, env: Mapping[str, str], resolved: list[ResolvedInstrument]) -> bool:
    """Read-only: log in to the selected order broker, read order book and position book, log out."""
    from ..brokers.adapter import BrokerAdapter
    from ..brokers.fivepaisa.client import FivePaisaError

    try:
        adapter = BrokerAdapter(broker, env, resolved)
        with adapter:
            orders = adapter.order_book()
            positions = adapter.position_book()
    except (SmartApiError, FivePaisaError, ValueError, NotImplementedError) as exc:
        print(f"BROKER {broker}: FAILED ({exc})")
        return False
    print(f"BROKER {adapter.broker_name}: login ok; {len(orders)} orders today; {len(positions)} positions in watchlist symbols; "
          f"other open positions: {adapter.unmanaged_positions or 'none'} (read-only check, nothing sent)")
    return True


def _finish_check(ok: bool, report, broker: str, env: Mapping[str, str], resolved: list[ResolvedInstrument]) -> int:
    if report.order_broker_missing:
        if report.order_broker_required:
            print(f"BROKER {broker}: FAILED ({report.error()})")
            ok = False
        else:  # paper mode never calls the order broker
            print(f"BROKER {broker}: skipped ({report.order_broker_note()})")
    else:
        ok = _check_broker(broker, env, resolved) and ok
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="trading_bot", description="NSE intraday ORB bot (paper trading)")
    from ..runners.main import add_run_arguments, run_context

    ap.add_argument("command", choices=["check", "paper"])
    add_run_arguments(ap)
    ap.add_argument("--stream-seconds", type=float, default=10.0, help="check: how long to listen to the WebSocket")
    args = ap.parse_args(argv)

    if args.command == "paper":
        from ..runners.main import main as run_main

        rest = ["--config-dir", args.config_dir, "--data-dir", args.data_dir]
        for flag, value in (("--config", args.config), ("--env-file", args.env_file), ("--kill-file", args.kill_file),
                            ("--watchlist", args.watchlist), ("--max-trades", args.max_trades),
                            ("--tenant-id", args.tenant_id)):
            if value is not None:
                rest += [flag, str(value)]
        return run_main(rest)

    run_ctx = run_context(args)
    settings = run_ctx.settings
    if settings.mode is not TradingMode.PAPER:
        raise SystemExit('config "mode" must be "paper"')
    clock = SystemClock()
    today = clock.now().date()
    _setup_logging(None)
    env = run_ctx.env

    notifier = notifier_from_env(env)
    if isinstance(notifier, TelegramNotifier):
        ok = notifier.send_now("ℹ️ trading_bot check: Telegram alerts are working")
        print(f"telegram: {'test message sent' if ok else 'FAILED (see log)'}")
    else:
        print("telegram: disabled (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set)")

    from ..brokers.adapter import broker_name_from
    from ..brokers.credentials import check_credentials
    from ..runners.main import paper_trade_flag

    try:
        broker = broker_name_from(env, settings)
    except (ValueError, NotImplementedError) as exc:
        print(f"BROKER: FAILED ({exc})")
        return 1
    try:
        report = check_credentials(env, broker, paper=paper_trade_flag(env))
    except ValueError as exc:  # MARKET_DATA_BROKER
        print(f"MARKET DATA: FAILED ({exc})")
        return 1
    if report.market_data_missing:
        raise SystemExit(report.error())
    market_data = report.market_data
    print(f"market data: {market_data}; order broker: {broker}")
    if market_data == "fivepaisa" and settings.feed.source != "websocket":
        raise SystemExit('5paisa market data is streamed only: set "feed": {"source": "websocket"}')
    from ..runners.main import market_data_client

    client = market_data_client(market_data, env)
    try:
        client.login()
        resolved = _resolve(settings, Path(settings.journal_dir) / "cache", today)
        if market_data == "fivepaisa":  # no REST snapshot quotes: the stream check below is the test
            ok = _check_stream(settings, client, resolved, clock, args.stream_seconds, market_data)
            return _finish_check(ok, report, broker, env, resolved)
        source = SmartApiQuoteSource(client, resolved, clock)
        instruments = [r.instrument for r in resolved]

        ticks = source.fetch_ticks(instruments)
        now = clock.now()
        for r in resolved:
            t = next((t for t in ticks if t.instrument == r.instrument), None)
            if t is None:
                print(f"{r.instrument.symbol:<12} token {r.token:<7} tick {r.instrument.tick_size}: NO PARSEABLE QUOTE")
            else:
                age = (now - t.exchange_timestamp).total_seconds()
                print(f"{r.instrument.symbol:<12} token {r.token:<7} tick {r.instrument.tick_size}: ltp {t.last_price} "
                      f"bid {t.bid} ask {t.ask} vol {t.volume} exch_time {t.exchange_timestamp:%H:%M:%S} (age {age:.1f}s)")
        print(f"dropped quotes: {source.dropped_quotes}")
        ok = len(ticks) == len(instruments)
        if settings.feed.source == "websocket":
            ok = _check_stream(settings, client, resolved, clock, args.stream_seconds) and ok
        return _finish_check(ok, report, broker, env, resolved)
    except (SmartApiError, FivePaisaError) as exc:
        log.error("%s market data: %s", market_data, exc)
        return 2
    finally:
        client.logout()


if __name__ == "__main__":
    sys.exit(main())
