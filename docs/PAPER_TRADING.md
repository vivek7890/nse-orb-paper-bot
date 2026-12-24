# Paper trading with live Angel One SmartAPI data

Status (2026-12-07, Phase 1): WebSocket feed, 1-minute ORB, Telegram alerts, `runners/main.py`, and a
direct Angel One and 5paisa order adapters that are built and tested but **cannot be used** (live stays refused). 460 offline unit tests.
**Not yet run against the real SmartAPI with real credentials.** Run `check` before the first trading day (see §4).

## 0. Phase 1 changes (2026-12-07)

| Item | Where | Notes |
|---|---|---|
| Order adapter | `brokers/smartapi/orders.py` | Direct Angel One SmartAPI, no gateway (the OpenAlgo adapter was removed on 2026-12-07). Own stdlib HTTP client, not the SDK (it sends a hard-coded public IP, logs the JWT on errors, and can't tell rejected from garbled order replies). `AngelOneAdapter.from_env(env, instruments)`; `order_book()`, `position_book()`, `health_check()`; `login()` (client code + PIN + locally generated TOTP), `logout()`, or `with broker:`. `AngelOneAdapter` implements `OrderExecutor` (`submit_order` / alias `place_order`, `cancel_order`, `get_order_report` / alias `get_order_status`, `list_order_reports`) and `PositionProvider.get_positions`. Declares `LIVE`, so `ExecutionService` refuses it; nothing imports it (a test enforces this). Orders are sent once: no re-login and repeat; unknown outcomes become `AMBIGUOUS` → UNKNOWN; our order id goes in `ordertag` for reconciliation. Order-book / position response fields are from Angel's docs, not yet seen live. |
| 5paisa adapter | `brokers/fivepaisa/adapter.py`, `client.py` | `"broker": "fivepaisa"` in the config (default `"angelone"`). `FivePaisaAdapter`: TOTP login (client code + TOTP + PIN → request token → access token), `place_order` / `cancel_order` / `get_order_status` / `order_book` / `position_book`, NSE cash intraday (MIS) only; MARKET, LIMIT, STOP_LIMIT. Own stdlib client, not py5paisa (it disables TLS verification, swallows errors into `None`, leaks fields between requests through a shared dict). Declares `LIVE`, so refused like AngelOneAdapter. Market data: `MARKET_DATA_BROKER` (5paisa feed in `market_data/fivepaisa_feed.py`); paper mode sends no orders to either broker. `check` logs in to the selected broker and reads its books (read-only). Unverified until `check` runs on a real account: scrip code = NSE token, response field names, `OrderStatus` strings. Credentials: six `FIVEPAISA_*` variables (env.example). |
| Dashboard | `dashboard/app.py` (Flask), `dashboard/data.py`, `app/state.py` | `PYTHONPATH=src .venv/bin/python -m trading_bot.dashboard.app [--env-file .env]` → http://localhost:8080 (`DASHBOARD_PORT`). Status, trades, watchlist, risk, logs (5 s), kill switch. Reads `runs/<date>/state.json`, a snapshot the bot now rewrites atomically every ~2 s (failures never affect trading), and `bot.log`. Starts without the bot ("Bot offline", last known state). Read-only except the kill file: activate = create `KILL` (bot engages within ~1 s; **blocks exits and square-off too**); deactivate = delete it (an engaged bot **stays halted until restarted**: the switch latches; kill-switch code unchanged). Typed CONFIRM + form token; 127.0.0.1 only, non-localhost Host and cross-site POSTs refused, no framing. Start it from the bot's working directory with the same `--config` / `--kill-file` flags. Per-trade risk shown is the configured value (default 0.5%). |
| BrokerAdapter | `brokers/adapter.py` | Single entry point for broker operations; replaces `brokers/registry.py`. `BROKER=fivepaisa|angel_one` (env, overrides config `"broker"`; default `angel_one`; `examples/env.example` sets `fivepaisa`). Unknown → refuses to start; `zerodha` → NotImplementedError. Built once in `runners/main.py`, never given to the paper bot; reports `LIVE`, so ExecutionService would refuse it anyway. Dashboard home shows the active broker. The old unused interface ABC `BrokerAdapter` is now `FullBrokerInterface`. |
| WebSocket feed | `brokers/smartapi/websocket.py`, `market_data/feed.py` | Smart Stream v2, SnapQuote mode (LTP, cumulative volume, best bid/ask). Protocol ported from smartapi-python 1.5.5; parser cross-checked against the SDK's in tests. **Not the SDK class**: it disables TLS certificate checks and logs every tick to disk. Reconnects with 1→30 s backoff. `StreamingQuoteSource` buffers every tick for the single-threaded runner loop. `feed.source: "rest"` switches back to 1 s REST polling. |
| 1-minute candles | `feed.candle_minutes: 1` (new default) | Existing `CandleBuilder`. The opening range is fifteen 1-min bars, and the breakout is confirmed on a 1-min close. |
| Main runner | `runners/main.py` | `python -m trading_bot.runners.main --env-file …` (= `python -m trading_bot paper`). Without `--config`, built-in defaults: watchlist RELIANCE, HDFCBANK, INFY, SBIN, TCS; max 3 trades/day (all symbols, counted at submission); 1 open position; 09:15 start, entries until 14:45, square-off 15:15 IST. `--watchlist A,B` / `--max-trades N` override. `PAPER_TRADE` defaults to true; `false` refuses to run (no live path). SIGTERM ends the day cleanly. |
| Telegram alerts | `notifications/telegram.py` | Entry (price, stop, target), exit (reason, P&L), errors (feed down, reconciliation, kill switch, blocked exit, broker reject/ambiguous, warm-up failure, crash, positions open at exit), start and day summary. Background thread; failures never affect trading; repeats deduplicated (5 min). |

## 1. What it does

```
SmartAPI WebSocket (SnapQuote; or REST quote polled every 1 s with feed.source = "rest")
   └─▶ MarketTick (validated; unparseable packets dropped)
         ├─▶ ORB.on_tick ──── EXIT signals (stop / target / 15:15)
         └─▶ CandleBuilder (1-min, aligned to 09:15)
               └─▶ ORB.on_candle ── ENTRY signal (close > range high)
                         └─▶ RiskEngine (17 checks) ─▶ OrderManager ─▶ PaperExecutor (simulated fill)
                                                                         └─▶ PositionTracker (reconciled every cycle)
At 15:15 the runner force-exits every open position through the same pipeline, every cycle until flat.
```

There is **no live order path**. `SmartApiClient` has no order methods (a test asserts this),
`mode: "live"` / `live_trading_enabled: true` are refused, and `ExecutionService` refuses any
executor that is not `SIMULATED`.

## 2. Components added

| Path | Purpose |
|---|---|
| `brokers/smartapi/client.py` | Stdlib HTTPS client: TOTP login, quote, historical candles, logout, one re-login on token expiry |
| `brokers/smartapi/totp.py` | RFC 6238 TOTP (tested against RFC vectors) |
| `brokers/smartapi/instruments.py` | Symbol → token + tick size from Angel's public `OpenAPIScripMaster.json` (cached daily) |
| `brokers/smartapi/market_data.py` | `SmartApiQuoteSource`: quotes → `MarketTick`, candle rows → `Candle` |
| `market_data/candles.py` | Tick → N-minute candle builder; 1-min → N-min aggregation (complete buckets only) |
| `strategies/orb.py` | Opening Range Breakout, long only |
| `execution/paper.py` | `PaperExecutor` (fills at ask/bid ± slippage, tick-rounded) and `ChargeModel` |
| `execution/kill_switch.py` | `FileKillSwitch`: `touch KILL` engages it |
| `execution/service.py` | `square_off()`, `warm_up()`, optional shared tick cache |
| `app/runner.py` | `PaperTradingBot`: the main loop, journal, end-of-day summary |
| `app/cli.py` | `python -m trading_bot check|paper` |

## 3. Strategy: Opening Range Breakout

* Range = high/low of 09:15–09:30 (`range_minutes`, default 15), built from contiguous candles.
  A data gap in the range, or a range wider than `max_range_pct` (2 %), means no trade that day for that symbol.
* Entry: a 1-min candle closes above the range high **and** the current price is still above it,
  before the entry cutoff (14:45). Stop = range low. Target = entry + 2 × (entry − stop). One entry per symbol per day.
* Exit: price ≤ stop, price ≥ target, or 15:15.
* Late start: today's 1-minute history is fetched and replayed into the strategy. A breakout that already
  happened is **discarded**, not chased. If history can't be fetched, that symbol doesn't trade today.

## 4. Running it

```bash
cd ~/nse-trading-bot
cp examples/env.example .env && chmod 600 .env     # fill in the four ANGEL_* values
# Optional: cp examples/config.paper.json config.local.json and pass --config to change more than
# --watchlist / --max-trades. Without --config the built-in defaults apply (table in §0).

python3 -m venv .venv && .venv/bin/pip install -r requirements.txt   # websocket-client

# 1) Check (during market hours): Telegram test message, login, one REST quote per symbol,
#    then 10 s of WebSocket ticks per symbol
PYTHONPATH=src .venv/bin/python -m trading_bot check --env-file .env

# 2) Paper day (start before 09:15; starting later works via warm-up)
PYTHONPATH=src .venv/bin/python -m trading_bot.runners.main --env-file .env

# 3) Dashboard (optional, any time; same directory and flags as the bot): http://localhost:8080
PYTHONPATH=src .venv/bin/python -m trading_bot.dashboard.app --env-file .env

# cron, weekdays 09:00 IST (host clock in IST):
# 0 9 * * 1-5  cd ~/nse-trading-bot && PYTHONPATH=src .venv/bin/python -m trading_bot.runners.main --env-file .env >> runs/cron.log 2>&1
```

`check` must show every symbol with a price and a small `age` (seconds), and a non-zero WS tick count per symbol. If it prints
`NO PARSEABLE QUOTE`, the quote format differs from what the parser expects; nothing will trade until it's fixed.

Output goes to `runs/YYYY-MM-DD/`: `bot.log`, `state.json` (live snapshot for the dashboard), `journal.jsonl` (every candle, decision with risk reasons,
fill and trade) and `summary.json`. Emergency stop: `touch KILL` in the working directory.

Credentials: `ANGEL_API_KEY`, `ANGEL_CLIENT_CODE`, `ANGEL_PIN`, `ANGEL_TOTP_SECRET` (the base32 key shown when
enabling TOTP). Read from the environment or an env file that must be `chmod 600`. Never written to config or logs.

## 5. Risk controls in effect

All 17 M1 risk checks, now applied across every symbol (shared order manager, positions and kill switch):
0.5 % risk per trade, 1 % daily loss (realised + unrealised + the new trade's risk), 1 open position, 3 entries/day,
no leverage (order value ≤ cash), no shorting, intraday only, stale-data rejection (> 5 s), fresh account snapshot,
reconciliation (our book vs the paper executor's, every cycle), duplicate/ambiguous-order blocking, kill switch,
entry window 09:15–14:45, square-off 15:15. These are still the M1 test defaults.

## 6. Known limits and unverified items

* **WebSocket, verified so far:** TLS with certificate checking against `smartapisocket.angelone.in`, and the auth
  headers being read (a dummy token gets "401 Invalid Feed Token or Client Code"). Not yet seen: real tick packets.
  If `check` shows WS prices 100× off, or bid/ask always empty, the paise scaling or depth labelling differs.
  With 1-min candles, any minute with no packets in 09:15–09:30 means no trade that day (fail closed).
* **Unverified against the live API:** the quote response fields (`ltp`, `exchFeedTime`, `tradeVolume`, `depth`)
  and the candle row format. The request side (URL, routes, headers, login body) matches the official SDK source.
  The parser fails closed: a bad format means no trades.
* **Rate limits** are not confirmed. Polling is one quote call per second for up to 50 symbols.
  Raise `feed.poll_interval_seconds` if Angel throttles.
* **Kill switch blocks exits too** (M1 behaviour). Engaging it with a position open blocks the 15:15 square-off as well.
  That's harmless in paper mode, but it must change before any live use (M1 owner decision #4).
* **Paper fills are optimistic:** immediate, full quantity, at the touch ± 5 bps. Charges are an approximation of
  Angel One intraday charges (brokerage min(₹20, 0.1 %), STT 0.025 % sell, NSE 0.00297 %, SEBI, stamp 0.003 % buy, GST);
  verify the rates.
* **No persistence:** a restart loses the day's paper positions. The journal on disk survives.
* **No holiday calendar:** weekends are skipped; on a holiday quotes are stale, nothing trades, and the bot exits
  after 10 minutes without fresh quotes.
* Clock: the host clock must be within ~2 s of exchange time (`check` prints the quote age). Use NTP.
* The order adapter exists but is refused. Before live use: the exit-under-kill-switch decision, persistence/restart recovery, order-status
  reconciliation against the broker, and Angel One's static-IP / algo-registration requirements for API orders.
