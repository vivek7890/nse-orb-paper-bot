"""End-to-end paper-trading days: fake quote source + ManualClock -> real runner."""

import tempfile
import unittest
from datetime import datetime, time, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Callable, Optional

from trading_bot.app.journal import Journal
from trading_bot.app.runner import PaperTradingBot
from trading_bot.config.settings import AppSettings, FeedConfig, InstrumentConfig, PaperConfig, TradingMode
from trading_bot.domain import IST, Candle, Exchange, Instrument, ManualClock, MarketTick, Segment, TradingSession
from trading_bot.execution.kill_switch import FileKillSwitch
from trading_bot.market_data.feed import QuoteSource
from trading_bot.positions.tracker import ReconciliationStatus
from trading_bot.risk.limits import RiskLimits

DAY = datetime(2026, 11, 18, tzinfo=IST).date()
OPEN = datetime(2026, 11, 18, 9, 15, tzinfo=IST)
REL = Instrument("RELIANCE", Exchange.NSE, Segment.CASH_EQUITY, tick_size=D("0.1"))
SBIN = Instrument("SBIN", Exchange.NSE, Segment.CASH_EQUITY, tick_size=D("0.05"))
INSTRUMENTS = {"RELIANCE": REL, "SBIN": SBIN}
for _sym in ("HDFCBANK", "INFY", "TCS"):
    INSTRUMENTS[_sym] = Instrument(_sym, Exchange.NSE, Segment.CASH_EQUITY, tick_size=D("0.05"))

Path_ = Callable[[datetime], Optional[D]]


def minutes(t: datetime) -> float:
    return (t - OPEN).total_seconds() / 60


def orb_day(after: Callable[[float], int], base: int = 1000, bar: int = 12) -> Path_:
    """Range 09:15-09:30 = [base, base+10]; 09:30-09:35 trades at base+bar (breakout bar if > 10)."""
    def p(t):
        m = minutes(t)
        if m < 0:
            return D(base)
        if m < 15:
            return D(base + 5 * (int(m) % 3))
        if m < 20:
            return D(base + bar)
        return D(after(m))
    return p


class FakeSource(QuoteSource):
    def __init__(self, clock: ManualClock, paths: dict, *, lag=timedelta(0)):
        self.clock = clock
        self.paths = paths
        self.lag = lag
        self.vol = 0
        self.fail_between: Optional[tuple[datetime, datetime]] = None
        self.history_fails = False
        self.history_calls = 0

    def fetch_ticks(self, instruments):
        now = self.clock.now()
        if self.fail_between and self.fail_between[0] <= now < self.fail_between[1]:
            raise TimeoutError("simulated feed outage")
        out = []
        for inst in instruments:
            price = self.paths[inst.symbol](now)
            if price is not None:
                self.vol += 100
                ts = now - self.lag
                out.append(MarketTick(inst, price, ts, ts, volume=self.vol))
        return out

    def fetch_intraday_candles(self, instrument, start, end):
        self.history_calls += 1
        if self.history_fails:
            raise TimeoutError("history down")
        out, t = [], start
        path = self.paths[instrument.symbol]
        while t + timedelta(minutes=1) <= end:
            prices = [path(t + timedelta(seconds=s)) for s in range(0, 60, 5)]
            out.append(Candle(instrument, t, t + timedelta(minutes=1), prices[0], max(prices), min(prices), prices[-1], 100))
            t += timedelta(minutes=1)
        return out


class Harness:
    def __init__(self, paths: dict, *, start=time(9, 10), risk: Optional[RiskLimits] = None, tmp: Optional[str] = None,
                 lag=timedelta(0)):
        self.clock = ManualClock(datetime.combine(DAY, start, tzinfo=IST))
        insts = [INSTRUMENTS[s] for s in paths]
        self.settings = AppSettings(
            mode=TradingMode.PAPER,
            instruments=tuple(InstrumentConfig(i.symbol) for i in insts),
            feed=FeedConfig(D("5"), 5),
            paper=PaperConfig(D("100000"), D("5")),
            risk=risk or RiskLimits(),
        )
        self.session = TradingSession.nse_equity(DAY, entry_cutoff=self.settings.entry_cutoff,
                                                 square_off=self.settings.square_off_time)
        self.source = FakeSource(self.clock, paths, lag=lag)
        self.tmpdir = tempfile.TemporaryDirectory() if tmp is None else None
        base = Path(tmp or self.tmpdir.name)
        self.kill_path = base / "KILL"
        self.journal = Journal(base / "journal.jsonl")
        self.bot = PaperTradingBot(settings=self.settings, session=self.session, instruments=insts, source=self.source,
                                   clock=self.clock, kill_switch=FileKillSwitch(self.kill_path, self.clock),
                                   journal=self.journal)
        self.hooks: list[tuple[datetime, Callable[[], None]]] = []

    def _sleep(self, seconds):
        self.clock.advance(timedelta(seconds=seconds))
        now = self.clock.now()
        for when, fn in list(self.hooks):
            if now >= when:
                fn()
                self.hooks.remove((when, fn))

    def run(self) -> dict:
        try:
            return self.bot.run(sleep=self._sleep, monotonic=lambda: 0.0)
        finally:
            if self.tmpdir:
                self.tmpdir.cleanup()

    def events(self, kind):
        return [e for e in self.journal.events if e["kind"] == kind]


def at(h, m, s=0):
    return datetime(2026, 11, 18, h, m, s, tzinfo=IST)


class PaperDayTests(unittest.TestCase):
    def test_breakout_then_target(self):
        h = Harness({"RELIANCE": orb_day(lambda m: 1012 if m < 30 else 1040)})
        summary = h.run()
        self.assertEqual(len(summary["trades"]), 1)
        t = summary["trades"][0]
        self.assertEqual(t["entry"], D("1012.6"))    # 1012 * 1.0005 rounded up to 0.1
        self.assertEqual(t["exit"], D("1039.4"))     # 1040 * 0.9995 rounded down
        self.assertEqual(t["qty"], 29)               # 500 risk budget / (1012*1.005 - 1000)
        self.assertGreater(t["net"], 0)
        self.assertEqual(t["exit_time"], at(9, 45))
        self.assertEqual(summary["open_positions_at_exit"], {})
        self.assertIs(h.bot.positions.reconciliation_status, ReconciliationStatus.RECONCILED)
        self.assertEqual(h.events("reconciliation_mismatch"), [])
        self.assertEqual(summary["net_realized_pnl"], t["net"])
        self.assertEqual(summary["ending_equity"], D("100000") + t["net"])

    def test_auto_square_off_at_1515(self):
        h = Harness({"RELIANCE": orb_day(lambda m: 1015)})
        summary = h.run()
        self.assertEqual(len(summary["trades"]), 1)
        exit_time = summary["trades"][0]["exit_time"]
        self.assertGreaterEqual(exit_time, at(15, 15))
        self.assertLess(exit_time, at(15, 15, 10))
        self.assertEqual(summary["open_positions_at_exit"], {})
        self.assertEqual(h.events("summary")[0]["at"][11:16], "15:15")  # stopped right after square-off

    def test_stop_loss_and_single_entry(self):
        h = Harness({"RELIANCE": orb_day(lambda m: 1012 if m < 30 else (995 if m < 60 else 1050))})
        summary = h.run()
        self.assertEqual(len(summary["trades"]), 1)
        self.assertLess(summary["trades"][0]["net"], 0)
        self.assertLess(-summary["trades"][0]["net"], D("1000"))  # loss bounded near the 0.5 % budget + slippage
        self.assertEqual(summary["trades"][0]["exit_time"], at(9, 45))

    def test_no_breakout_no_trade(self):
        h = Harness({"RELIANCE": orb_day(lambda m: 1005, bar=8)})
        summary = h.run()
        self.assertEqual(summary["trades"], [])
        self.assertEqual(summary["outcomes"], {})

    def test_max_open_positions_across_symbols(self):
        h = Harness({"RELIANCE": orb_day(lambda m: 1015), "SBIN": orb_day(lambda m: 515, base=500)})
        summary = h.run()
        self.assertEqual(len(summary["trades"]), 1)
        rejected = [e for e in h.events("outcome") if e["status"].value == "RISK_REJECTED"]
        self.assertTrue(rejected)
        self.assertIn("open_positions", rejected[0]["message"])

    def test_kill_switch_file_blocks_entries(self):
        h = Harness({"RELIANCE": orb_day(lambda m: 1040)})
        h.hooks.append((at(9, 20), lambda: h.kill_path.touch()))
        summary = h.run()
        self.assertEqual(summary["trades"], [])
        self.assertTrue(summary["kill_switch_engaged"])
        self.assertIn("kill_switch", h.events("outcome")[0]["message"])
        self.assertEqual(len(h.events("kill_switch")), 1)

    def test_late_start_warm_up_discards_stale_breakout(self):
        h = Harness({"RELIANCE": orb_day(lambda m: 1030)}, start=time(10, 30))
        summary = h.run()
        self.assertEqual(h.source.history_calls, 1)
        self.assertEqual(summary["trades"], [])
        skipped = [e for e in h.events("outcome") if "warm-up" in e["message"]]
        self.assertEqual(len(skipped), 1)
        self.assertIn("range 1000-1010", summary["strategy_status"]["RELIANCE"])

    def test_start_during_range_uses_history_and_still_trades(self):
        h = Harness({"RELIANCE": orb_day(lambda m: 1012 if m < 30 else 1040)}, start=time(9, 22, 30))
        summary = h.run()
        self.assertEqual(len(summary["trades"]), 1)

    def test_warm_up_failure_means_no_trading(self):
        h = Harness({"RELIANCE": orb_day(lambda m: 1030)}, start=time(9, 40))
        h.source.history_fails = True
        summary = h.run()
        self.assertEqual(summary["trades"], [])
        self.assertEqual(len(h.events("warmup_failed")), 1)
        self.assertIn("no trading today", summary["strategy_status"]["RELIANCE"])

    def test_feed_outage_while_holding_then_square_off(self):
        h = Harness({"RELIANCE": orb_day(lambda m: 1015)})
        h.source.fail_between = (at(10, 0), at(10, 30))
        summary = h.run()
        self.assertEqual(summary["feed_errors"], 30 * 60 // 5)
        self.assertEqual(summary["open_positions_at_exit"], {})
        self.assertEqual(len(summary["trades"]), 1)

    def test_stale_quotes_never_trade_and_bot_gives_up(self):
        h = Harness({"RELIANCE": orb_day(lambda m: 1040)}, lag=timedelta(minutes=30))
        summary = h.run()
        self.assertEqual(summary["trades"], [])
        self.assertEqual(h.events("summary")[0]["at"][11:16], "09:25")

    def test_daily_loss_limit_blocks_second_symbol(self):
        # RELIANCE breaks out at 09:35 and is stopped out at 09:45 (loss ~Rs 650 incl. charges).
        # SBIN only breaks out at 10:00. With a 1 % (Rs 1000) daily limit, SBIN's entry risk
        # (~Rs 500) on top of the realised loss exceeds the limit -> rejected by daily_loss.
        rel = orb_day(lambda m: 1012 if m < 30 else 990)
        sbin = orb_day(lambda m: 505 if m < 45 else 512, base=500, bar=505)
        h = Harness({"RELIANCE": rel, "SBIN": sbin}, risk=RiskLimits(max_open_positions=2))
        summary = h.run()
        self.assertEqual([t["symbol"] for t in summary["trades"]], ["RELIANCE"])
        rejected = [e for e in h.events("outcome") if e["symbol"] == "SBIN" and e["status"].value == "RISK_REJECTED"]
        self.assertEqual(len(rejected), 1)
        self.assertIn("daily_loss", rejected[0]["message"])

    def test_two_positions_when_limit_allows(self):
        h = Harness({"RELIANCE": orb_day(lambda m: 1015), "SBIN": orb_day(lambda m: 512, base=500)},
                    risk=RiskLimits(max_open_positions=2))
        summary = h.run()
        self.assertEqual(sorted(t["symbol"] for t in summary["trades"]), ["RELIANCE", "SBIN"])
        self.assertTrue(all(t["exit_time"] >= at(15, 15) for t in summary["trades"]))

    def test_journal_written_to_disk(self):
        with tempfile.TemporaryDirectory() as d:
            h = Harness({"RELIANCE": orb_day(lambda m: 1012 if m < 30 else 1040)}, tmp=d)
            h.run()
            lines = (Path(d) / "journal.jsonl").read_text().splitlines()
            kinds = {__import__("json").loads(x)["kind"] for x in lines}
            self.assertTrue({"start", "candle", "outcome", "fill", "trade", "summary"} <= kinds)


if __name__ == "__main__":
    unittest.main()
