"""Paper-trading runner: live quotes -> candles -> ORB -> risk -> paper fills.

One ``ExecutionService`` per instrument. All of them share a single
``OrderManager``, ``PositionTracker``, ``KillSwitch``, ``RiskEngine`` and
``PaperExecutor``, so portfolio-level limits (open positions, trades per
day, daily loss) apply across every symbol.

Each cycle (``step``):
1. Refresh the paper account snapshot (cash, equity, start-of-day equity).
2. Poll quotes. For every tick: strategy ``on_tick`` (exits), then feed the
   candle builder; each completed candle goes to strategy ``on_candle``.
3. Flush candles whose bucket ended without a new tick.
4. From ``square_off_time`` (default 15:15) force a MARKET EXIT of every
   open position, every cycle until flat.
5. After every pipeline call: deliver paper fills, journal outcomes, fills
   and completed trades, and reconcile our book with the paper executor's.

The runner stops after square-off once flat, at market close, or if no
fresh quote has been seen for 10 minutes of polling after the open (holiday / feed down).
"""

from __future__ import annotations

import logging
import os
import time as _time
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Callable, Optional, Sequence

from ..config.settings import AppSettings
from ..domain.clock import Clock
from ..domain.enums import SignalIntent
from ..domain.models import AccountBalance, Candle, Instrument, TradingSession
from ..execution.kill_switch import KillSwitch
from ..execution.paper import ChargeModel, PaperExecutor
from ..execution.service import ExecutionOutcome, ExecutionService, OutcomeStatus
from ..market_data.candles import CandleBuilder, aggregate
from ..market_data.feed import QuoteSource
from ..market_data.quality import LatestTickCache
from ..notifications import Notifier, NullNotifier
from ..orders.manager import OrderManager
from ..positions.tracker import PositionTracker
from ..risk.engine import RiskEngine
from ..storage.trade_log import TradeLog
from ..strategies.orb import OpeningRangeBreakout
from .journal import Journal
from .state import write_state_file

log = logging.getLogger(__name__)


class PaperTradingBot:
    def __init__(
        self,
        *,
        settings: AppSettings,
        session: TradingSession,
        instruments: Sequence[Instrument],
        source: QuoteSource,
        clock: Clock,
        kill_switch: KillSwitch,
        journal: Journal,
        charges: ChargeModel = ChargeModel(),
        notifier: Notifier = NullNotifier(),
        state_path: Optional[Path] = None,
        kill_file: Optional[str] = None,
        broker_note: str = "",
        tenant_id: Optional[str] = None,
        market_data: str = "angel_one",
        trade_log: Optional[TradeLog] = None,
        state_interval_seconds: float = 2.0,
    ) -> None:
        if not instruments:
            raise ValueError("no instruments")
        self.settings = settings
        self.session = session
        self.instruments = list(instruments)
        self._source = source
        self._clock = clock
        self._kill = kill_switch
        self.journal = journal
        self.notifier = notifier
        self._exit_reason: dict[str, str] = {}
        self._ticks = LatestTickCache()
        self.orders = OrderManager(clock, id_prefix="ORD")
        self.positions = PositionTracker()
        self.executor = PaperExecutor(
            clock=clock, latest_tick=self._ticks.get, charges=charges,
            slippage_bps=settings.paper.slippage_bps, max_quote_age=settings.risk.max_tick_age,
        )
        self.executor.allow_short(settings.risk.allow_short_selling)
        risk = RiskEngine(settings.risk)
        self.services: dict[str, ExecutionService] = {}
        self.builders: dict[str, CandleBuilder] = {}
        self._outcome_seen: dict[str, int] = {}
        for inst in self.instruments:
            key = inst.instrument_id
            self.services[key] = ExecutionService(
                settings=settings, session=session, instrument=inst,
                strategy=OpeningRangeBreakout(settings.strategy), risk_engine=risk,
                order_manager=self.orders, position_tracker=self.positions, executor=self.executor,
                kill_switch=kill_switch, clock=clock, tick_cache=self._ticks, trade_log=trade_log,
            )
            self.builders[key] = CandleBuilder(inst, session, settings.feed.candle_minutes)
            self._outcome_seen[key] = 0
        self._capital = settings.paper.starting_capital
        self._trades_journaled = 0
        self.trade_log = trade_log
        self._trade_log_errors_seen = 0
        self.feed_errors = 0
        self.consecutive_feed_errors = 0
        self.last_fresh_tick_at: Optional[datetime] = None
        self._kill_reported = False
        self._warmed = False
        self._first_step_at: Optional[datetime] = None
        # Monitoring only (state.json for the dashboard); never read by trading logic.
        self._state_path = state_path
        self._kill_file = str(Path(kill_file).resolve()) if kill_file else None
        self._state_every = timedelta(seconds=state_interval_seconds)
        self._state_written_at: Optional[datetime] = None
        self._state_failed = False
        self._started_at = clock.now()
        self._stop_reason = ""
        self._broker_note = broker_note
        self._tenant_id = tenant_id
        self._market_data = market_data
        self._open_entry: dict[str, dict] = {}    # instrument id -> entry time/price/stop/target
        self._closed_extra: list[dict] = []        # per completed trade: stop, target, exit reason
        self.positions.reconcile(self.executor.positions(), clock.now())
        self._refresh_account()

    # ------------------------------------------------------------ accounting
    def _marks(self) -> dict[str, Decimal]:
        marks = {}
        for key, pos in self.positions.positions().items():
            if pos.quantity:
                tick = self._ticks.get(pos.instrument)
                marks[key] = tick.last_price if tick is not None else pos.average_price
        return marks

    def account(self) -> AccountBalance:
        now = self._clock.now()
        realized = self.positions.realized_pnl()
        unrealized = self.positions.unrealized_pnl(self._marks())
        open_cost = sum((p.quantity * p.average_price for p in self.positions.positions().values() if p.quantity),
                        Decimal("0"))
        equity = self._capital + realized + unrealized
        cash = max(Decimal("0"), self._capital + realized - open_cost)
        return AccountBalance(cash, max(equity, Decimal("0.01")), self._capital, now)

    def _refresh_account(self) -> None:
        acct = self.account()
        for svc in self.services.values():
            svc.update_account(acct)

    # --------------------------------------------------------------- pipeline
    def _after(self, svc: ExecutionService) -> None:
        """Journal new outcomes, deliver paper fills, journal trades, reconcile."""
        now = self._clock.now()
        key = svc.instrument.instrument_id
        new = svc.outcomes[self._outcome_seen[key]:]
        self._outcome_seen[key] += len(new)
        for o in new:
            self._journal_outcome(svc.instrument, o)

        for fill in self.executor.pop_fills():
            order = self.orders.get(fill.order_id)
            target = self.services[order.request.instrument.instrument_id]
            target.on_fill(fill)
            self.journal.write("fill", now, symbol=order.request.instrument.symbol, side=order.request.side,
                               intent=order.request.intent, qty=fill.quantity, price=fill.price,
                               charges=fill.charges, order_id=fill.order_id, broker_order_id=fill.broker_order_id)
            log.info("FILL %s %s %d @ %s (charges %s)", order.request.side.value, order.request.instrument.symbol,
                     fill.quantity, fill.price, fill.charges)
            if order.request.intent is SignalIntent.ENTRY:
                stop, tgt = getattr(target.strategy, "exit_levels", (None, None))
                self._open_entry.setdefault(order.request.instrument.instrument_id,
                                            {"entry_time": now, "stop": stop, "target": tgt})
                self.notifier.notify("entry", (
                    f"ENTRY {order.request.side.value} {order.request.instrument.symbol} x{fill.quantity} @ {fill.price}"
                    f" | stop {stop} | target {tgt} | {now:%H:%M:%S}"))

        trades = self.positions.trades()
        for t in trades[self._trades_journaled:]:
            self.journal.write("trade", now, trade=t, net_pnl=t.net_pnl)
            log.info("TRADE %s qty %d entry %s exit %s net %.2f", t.instrument.symbol, t.quantity,
                     t.entry_price, t.exit_price, t.net_pnl)
            reason = self._exit_reason.pop(t.instrument.instrument_id, "")
            levels = self._open_entry.pop(t.instrument.instrument_id, {})
            self._closed_extra.append({"stop": levels.get("stop"), "target": levels.get("target"),
                                       "exit_reason": reason})
            self.notifier.notify("exit", (
                f"EXIT {t.instrument.symbol} x{t.quantity} @ {t.exit_price} ({reason or 'exit'})"
                f" | entry {t.entry_price} | net P&L {t.net_pnl:+.2f} | day {self.positions.realized_pnl():+.2f}"))
        self._trades_journaled = len(trades)
        self._check_trade_log(now)

        report = self.positions.reconcile(self.executor.positions(), now)
        if report.mismatches:
            self.journal.write("reconciliation_mismatch", now, mismatches=report.mismatches)
            log.error("RECONCILIATION MISMATCH (trading blocked): %s", "; ".join(report.mismatches))
            self.notifier.notify("error", "Reconciliation mismatch, trading blocked: " + "; ".join(report.mismatches),
                                 dedupe_key="reconciliation")
        self._refresh_account()

    def _check_trade_log(self, now: datetime) -> None:
        errors = sum(s.trade_log_errors for s in self.services.values())
        if errors > self._trade_log_errors_seen:
            last = next((s.trade_log_last_error for s in self.services.values() if s.trade_log_last_error), "")
            self._trade_log_errors_seen = errors
            self.journal.write("trade_log_error", now, errors=errors, last_error=last)
            self.notifier.notify("error", f"Trade log write failed ({errors} so far): {last[:300]}. Trading "
                                          f"continues; the journal still has every fill.", dedupe_key="trade-log")

    def _journal_outcome(self, inst: Instrument, o: ExecutionOutcome) -> None:
        now = self._clock.now()
        fields = dict(symbol=inst.symbol, status=o.status, message=o.message, signal_id=o.signal_id,
                      order_id=o.order_id)
        if o.request is not None:
            fields.update(side=o.request.side, intent=o.request.intent, qty=o.request.quantity,
                          stop=o.request.stop_loss_price)
        if o.rationale:
            fields["rationale"] = o.rationale
        self.journal.write("outcome", now, **fields)
        level = logging.INFO if o.status in (OutcomeStatus.ACCEPTED, OutcomeStatus.SKIPPED) else logging.WARNING
        log.log(level, "%s %s: %s", o.status.value, inst.symbol, o.message[:300])
        is_exit = o.request is not None and o.request.intent is SignalIntent.EXIT
        if o.status is OutcomeStatus.ACCEPTED and is_exit:
            self._exit_reason[inst.instrument_id] = o.rationale
        elif o.status in (OutcomeStatus.BROKER_REJECTED, OutcomeStatus.AMBIGUOUS, OutcomeStatus.STRATEGY_ERROR):
            self.notifier.notify("error", f"{o.status.value} {inst.symbol}: {o.message[:500]}",
                                 dedupe_key=f"{o.status.value}-{inst.symbol}")
        elif o.status is OutcomeStatus.RISK_REJECTED and is_exit:
            self.notifier.notify("error", f"EXIT BLOCKED by risk engine for {inst.symbol} (position still open): "
                                          f"{o.message[:500]}", dedupe_key=f"exit-blocked-{inst.symbol}")

    def _on_candle(self, svc: ExecutionService, candle: Candle) -> None:
        self.journal.write("candle", self._clock.now(), symbol=candle.instrument.symbol, start=candle.start,
                           o=candle.open, h=candle.high, l=candle.low, c=candle.close, v=candle.volume)
        svc.on_candle(candle)
        self._after(svc)

    # -------------------------------------------------------------- lifecycle
    def _fetch_candles_with_retry(self, inst, start, end):
        """Read-only history call; 403/throttle errors are transient, so retry with backoff."""
        delays = (2, 4, 8, 12, 15)
        last = None
        for attempt in range(len(delays) + 1):
            try:
                return self._source.fetch_intraday_candles(inst, start, end)
            except Exception as exc:
                last = exc
                if attempt < len(delays):
                    log.warning("candles for %s failed (%s); retry %d/%d in %ds", inst.symbol, exc,
                                attempt + 1, len(delays), delays[attempt])
                    _time.sleep(delays[attempt])
        raise last

    def warm_up(self) -> None:
        """If started after the open, rebuild today's candles from history (signals discarded)."""
        now = self._clock.now()
        open_ = self.session.market_open
        if now <= open_:
            return
        end = min(now, self.session.market_close).replace(second=0, microsecond=0)
        for inst in self.instruments:
            key = inst.instrument_id
            _time.sleep(1.5)
            try:
                minutes = self._fetch_candles_with_retry(inst, open_, end)
            except Exception as exc:
                log.error("warm-up failed for %s (%s); ORB will not trade it today", inst.symbol, exc)
                self.journal.write("warmup_failed", now, symbol=inst.symbol, error=str(exc))
                self.notifier.notify("error", f"Warm-up failed for {inst.symbol}; it will not trade today: {exc}")
                _time.sleep(0.4)
                continue
            _time.sleep(0.4)
            done = aggregate(minutes, self.session, self.settings.feed.candle_minutes)
            discarded = self.services[key].warm_up(done)
            self._after(self.services[key])
            builder = self.builders[key]
            current = builder.bucket_start(end) if self.session.is_market_open(end) else None
            partial = [c for c in minutes if current is not None and c.start >= current]
            try:
                builder.seed(partial)
            except ValueError:
                pass
            log.info("warm-up %s: %d one-minute candles, %d complete bars, %d stale signals discarded; %s",
                     inst.symbol, len(minutes), len(done), discarded, self.services[key].strategy.status)
        # Flush stale ticks that accumulated during warm-up
        self._source.fetch_ticks(self.instruments)
        log.info('warm-up complete; stale tick backlog flushed')

    def step(self) -> None:
        now = self._clock.now()
        if self._first_step_at is None:
            self._first_step_at = now
        if self._kill.is_engaged() and not self._kill_reported:
            self._kill_reported = True
            log.critical("KILL SWITCH ENGAGED: %s", getattr(self._kill, "reason", ""))
            self.journal.write("kill_switch", now, reason=getattr(self._kill, "reason", ""))
            self.notifier.notify("error", f"KILL SWITCH ENGAGED: {getattr(self._kill, 'reason', '')}. "
                                          "No new orders (exits included).")
        self._refresh_account()

        try:
            ticks = self._source.fetch_ticks(self.instruments)
            if self.consecutive_feed_errors >= 5:
                log.info("market data recovered after %d failed cycles", self.consecutive_feed_errors)
                self.notifier.notify("info", f"Market data recovered after {self.consecutive_feed_errors} failed cycles")
            self.consecutive_feed_errors = 0
        except Exception as exc:
            self.feed_errors += 1
            self.consecutive_feed_errors += 1
            if self.consecutive_feed_errors in (1, 5) or self.consecutive_feed_errors % 60 == 0:
                log.error("quote fetch failed (%d in a row): %s", self.consecutive_feed_errors, exc)
            if self.consecutive_feed_errors == 5 or self.consecutive_feed_errors % 300 == 0:
                self.notifier.notify("error", f"Market data failing ({self.consecutive_feed_errors} cycles in a row): "
                                              f"{exc}. Stale data blocks new orders.")
            ticks = []

        max_age = self.settings.risk.max_tick_age
        for tick in ticks:
            key = tick.instrument.instrument_id
            svc = self.services.get(key)
            if svc is None or not self._ticks.update(tick):
                continue
            if now - tick.exchange_timestamp <= max_age:
                self.last_fresh_tick_at = now
            self._refresh_account()
            svc.on_tick(tick)
            self._after(svc)
            for candle in self.builders[key].add(tick):
                self._on_candle(svc, candle)

        for key, builder in self.builders.items():
            for candle in builder.flush_due(now):
                self._on_candle(self.services[key], candle)

        if now >= self.session.square_off_time:
            for svc in self.services.values():
                if self.positions.position(svc.instrument).quantity != 0:
                    svc.square_off(f"auto square-off at {self.session.square_off_time.time():%H:%M}")
                    self._after(svc)
        self.write_state()

    # ------------------------------------------------------------- monitoring
    def snapshot(self, *, running: bool = True) -> dict:
        """Everything the dashboard shows. Plain data; built from state the bot already holds."""
        now = self._clock.now()
        s, risk = self.settings, self.settings.risk
        acct = self.account()
        realized = self.positions.realized_pnl()
        unrealized = self.positions.unrealized_pnl(self._marks())
        trades = []
        for t, extra in zip(self.positions.trades(), self._closed_extra):
            trades.append({"symbol": t.instrument.symbol, "status": "CLOSED", "qty": t.quantity,
                           "entry_time": t.entry_time, "entry_price": t.entry_price, "stop": extra["stop"],
                           "target": extra["target"], "exit_time": t.exit_time, "exit_price": t.exit_price,
                           "pnl": t.net_pnl, "exit_reason": extra["exit_reason"]})
        open_exposure = Decimal("0")
        watch = []
        for inst in self.instruments:
            key = inst.instrument_id
            svc = self.services[key]
            pos = self.positions.position(inst)
            tick = self._ticks.get(inst)
            rng = getattr(svc.strategy, "opening_range", {})
            if pos.quantity:
                open_exposure += abs(pos.quantity) * pos.average_price
                entry = self._open_entry.get(key, {})
                mark = tick.last_price if tick is not None else pos.average_price
                trades.append({"symbol": inst.symbol, "status": "OPEN", "qty": pos.quantity,
                               "entry_time": entry.get("entry_time"), "entry_price": pos.average_price,
                               "stop": entry.get("stop"), "target": entry.get("target"), "exit_time": None,
                               "exit_price": None, "pnl": (mark - pos.average_price) * pos.quantity,
                               "exit_reason": ""})
            watch.append({"symbol": inst.symbol, "last_price": tick.last_price if tick else None,
                          "last_tick_at": tick.exchange_timestamp if tick else None,
                          "day_high": tick.day_high if tick else None,
                          "day_low": tick.day_low if tick else None,
                          "range_low": rng.get("low"), "range_high": rng.get("high"),
                          "range_ready": rng.get("ready", False), "range_invalid": rng.get("invalid", ""),
                          "breakout": rng.get("entries", 0) > 0, "position": pos.quantity,
                          "status": svc.strategy.status})
        deployed = sum((abs(t["qty"]) * t["entry_price"] for t in trades), Decimal("0"))
        return {
            "running": running,
            "stop_reason": "" if running else (self._stop_reason or "finished"),
            "pid": os.getpid(),
            "started_at": self._started_at,
            "updated_at": now,
            "date": self.session.session_date,
            "mode": s.mode.value,
            "broker": s.broker,
            "broker_note": self._broker_note,
            "tenant_id": self._tenant_id,
            "market_data": self._market_data,
            "session": {"market_open": self.session.market_open, "entry_cutoff": self.session.entry_cutoff,
                        "square_off": self.session.square_off_time, "market_close": self.session.market_close,
                        "is_trading_day": self.session.is_trading_day},
            "kill_switch": {"engaged": self._kill.is_engaged(), "reason": getattr(self._kill, "reason", None),
                            "file": self._kill_file},
            "feed": {"source": s.feed.source, "consecutive_errors": self.consecutive_feed_errors,
                     "total_errors": self.feed_errors, "last_fresh_tick_at": self.last_fresh_tick_at},
            "trades": trades,
            "entries_today": self.orders.entries_submitted_on(self.session.session_date),
            "max_trades_per_day": risk.max_trades_per_day,
            "max_open_positions": risk.max_open_positions,
            "watchlist": watch,
            "risk": {"starting_capital": self._capital, "equity": acct.total_equity, "realized_pnl": realized,
                     "unrealized_pnl": unrealized, "open_exposure": open_exposure, "deployed_today": deployed,
                     "max_daily_loss_pct": risk.max_daily_loss_pct,
                     "max_daily_loss": (self._capital * risk.max_daily_loss_pct).quantize(Decimal("0.01")),
                     "drawdown": max(Decimal("0"), self._capital - acct.total_equity),
                     "max_risk_per_trade_pct": risk.max_risk_per_trade_pct,
                     "max_risk_per_trade": (acct.total_equity * risk.max_risk_per_trade_pct).quantize(Decimal("0.01"))},
        }

    def write_state(self, *, force: bool = False, running: bool = True) -> None:
        """Rewrite state.json (throttled). Never raises: monitoring must not affect trading."""
        if self._state_path is None:
            return
        now = self._clock.now()
        if not force and self._state_written_at is not None and now - self._state_written_at < self._state_every:
            return
        self._state_written_at = now
        try:
            write_state_file(self._state_path, self.snapshot(running=running))
            self._state_failed = False
        except Exception as exc:  # noqa: BLE001
            if not self._state_failed:
                log.warning("could not write %s (dashboard will show stale data): %s", self._state_path, exc)
            self._state_failed = True

    def is_flat(self) -> bool:
        return all(p.quantity == 0 for p in self.positions.positions().values()) and not self.orders.active_orders()

    def should_stop(self) -> Optional[str]:
        now = self._clock.now()
        s = self.session
        if not s.is_trading_day:
            return "not a trading day"
        if now >= s.market_close:
            return "market closed"
        if now >= s.square_off_time and self.is_flat():
            return "square-off complete; all positions flat"
        if (self.last_fresh_tick_at is None and self._first_step_at is not None and self.is_flat()
                and now >= max(s.market_open, self._first_step_at) + timedelta(minutes=10)):
            return "no fresh quotes for 10 minutes after the open (holiday, feed or clock problem)"
        return None

    def run(self, *, sleep: Callable[[float], None] = _time.sleep, monotonic: Callable[[], float] = _time.monotonic) -> dict:
        poll = float(self.settings.feed.poll_interval_seconds)
        log.info("paper bot starting: %s; square-off %s; capital %s", ", ".join(i.symbol for i in self.instruments),
                 self.session.square_off_time.time(), self._capital)
        self.journal.write("start", self._clock.now(), symbols=[i.symbol for i in self.instruments],
                           settings=self.settings)
        self.notifier.notify("info", f"Bot started ({self.settings.mode.value}): "
                                     f"{', '.join(i.symbol for i in self.instruments)}; square-off "
                                     f"{self.session.square_off_time:%H:%M}")
        try:
            while True:
                now = self._clock.now()
                if now < self.session.market_open - timedelta(seconds=30) and self.session.is_trading_day:
                    wait = (self.session.market_open - timedelta(seconds=30) - now).total_seconds()
                    log.info("waiting %.0fs for the market to open", wait)
                    self.write_state(force=True)
                    sleep(min(wait, 60.0))
                    continue
                if not self._warmed:
                    self._warmed = True
                    self.warm_up()
                reason = self.should_stop()
                if reason:
                    log.info("stopping: %s", reason)
                    self._stop_reason = reason
                    break
                t0 = monotonic()
                self.step()
                sleep(max(0.0, poll - (monotonic() - t0)))
        except KeyboardInterrupt:
            log.warning("interrupted by operator")
            self._stop_reason = "interrupted by operator"
            self.journal.write("interrupted", self._clock.now())
            self.notifier.notify("error", "Bot interrupted by operator")
        return self.finish()

    def finish(self) -> dict:
        now = self._clock.now()
        trades = self.positions.trades()
        gross = sum((t.gross_pnl for t in trades), Decimal("0"))
        charges = sum((t.charges for t in trades), Decimal("0"))
        acct = self.account()
        open_positions = {k: p.quantity for k, p in self.positions.positions().items() if p.quantity}
        counts = Counter(o.status.value for svc in self.services.values() for o in svc.outcomes)
        summary = {
            "date": self.session.session_date,
            "trades": [{"symbol": t.instrument.symbol, "qty": t.quantity, "entry": t.entry_price,
                        "exit": t.exit_price, "entry_time": t.entry_time, "exit_time": t.exit_time,
                        "gross": t.gross_pnl, "charges": t.charges, "net": t.net_pnl} for t in trades],
            "gross_pnl": gross,
            "charges": charges,
            "net_realized_pnl": self.positions.realized_pnl(),
            "ending_equity": acct.total_equity,
            "starting_capital": self._capital,
            "open_positions_at_exit": open_positions,
            "outcomes": dict(counts),
            "feed_errors": self.feed_errors,
            "kill_switch_engaged": self._kill.is_engaged(),
            "strategy_status": {svc.instrument.symbol: svc.strategy.status for svc in self.services.values()},
        }
        self.journal.write("summary", now, **summary)
        self.write_state(force=True, running=False)
        if open_positions:
            log.error("positions still open at exit: %s", open_positions)
            self.notifier.notify("error", f"POSITIONS STILL OPEN at bot exit: {open_positions}")
        self.notifier.notify("info", (
            f"Day summary {self.session.session_date}: {len(trades)} trades | gross {gross:+.2f} | "
            f"charges {charges:.2f} | net {self.positions.realized_pnl():+.2f} | equity {acct.total_equity:.2f}"))
        return summary
