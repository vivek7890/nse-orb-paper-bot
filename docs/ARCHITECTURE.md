# Architecture

Status legend: **[Implemented]** exists in M1 code and is tested. **[Interface]** abstract only.
**[Future]** planned, not present.

## 1. Principles

1. **Our application is the authority.** Risk, permissions, order state and position truth are decided
   in this codebase. The broker (Angel One SmartAPI, called directly) is an untrusted transport.
2. **Fail closed.** Missing, stale, inconsistent or ambiguous information blocks new orders. Nothing is
   inferred optimistically.
3. **No hidden retries.** An order submission happens at most once per idempotency key. An ambiguous
   outcome is resolved only by reconciliation against the broker's order book.
4. **Determinism.** The risk engine is a pure function; time is injected via `Clock`. The same inputs
   always produce the same decision with the same reasons.
5. **Broker independence.** Domain objects carry no broker codes, tokens or field names.

## 2. Components

| Component | Module | Responsibility | Status |
|---|---|---|---|
| Domain model | `domain/models.py` | Validated immutable value objects: `Instrument`, `MarketTick`, `Candle`, `TradingSignal`, `OrderRequest`, `OrderFill`, `Position`, `AccountBalance`, `RiskCheckResult`, `RiskDecision`, `TradeRecord`, `TradingSession` | Implemented |
| Order entity | `domain/order.py` | `Order` with explicit state machine, fill accounting, broker-id separation | Implemented |
| Clock | `domain/clock.py` | `SystemClock`, `ManualClock` | Implemented |
| Risk limits | `risk/limits.py` | Configurable, validated limits; unsafe capabilities refused | Implemented |
| Risk engine | `risk/engine.py` | 17 checks; approve only if all pass; reason for every check | Implemented |
| Sizing | `risk/sizing.py` | Largest lot-multiple quantity within risk budget and cash | Implemented |
| Order manager | `orders/manager.py` | Creates orders only from approved decisions; single-use request ids; lifecycle events; UNKNOWN resolution | Implemented |
| Position tracker | `positions/tracker.py` | Fill-driven positions, realized/unrealized P&L, trade records, reconciliation status | Implemented |
| Market-data quality | `market_data/quality.py` | Staleness / future-timestamp / instrument-mismatch checks; ordered tick cache | Implemented |
| Strategy interface | `strategies/base.py` | `Strategy` ABC, immutable `StrategyContext` | Interface |
| Broker interfaces | `brokers/interfaces.py` | `OrderExecutor`, `MarketDataProvider`, `PositionProvider`, `AccountProvider`, `FullBrokerInterface`; `brokers/adapter.py` `BrokerAdapter` wraps the selected broker | Interface |
| SmartAPI order adapter | `brokers/smartapi/orders.py` | Direct Angel One: login + TOTP, place, cancel, status, positions. Declares LIVE, so refused (Phase 1) | Built, refused |
| Execution service | `execution/service.py` | Orchestrates the pipeline; sole holder of the executor | Implemented (offline, simulated executors only) |
| Kill switch | `execution/kill_switch.py` | `KillSwitch` interface; `InMemoryKillSwitch` latch blocks new orders | Interface + offline latch |
| Settings | `config/settings.py` | Mode, risk limits, session cutoffs from JSON; LIVE refused | Implemented |

### Dependency direction

```
domain  ◀── market_data ◀── risk ◀──┐
   ▲                                │
   ├── orders, positions ◀──────────┤
   ├── strategies (domain ONLY)     │
   ├── brokers (interfaces)  ◀──────┤
   └── config ──▶ risk              │
                               execution  (depends on everything; nothing depends on it)
```

`strategies` imports only `domain`. This is enforced by an AST test
(`tests/unit/test_strategy_isolation.py`).

## 3. Data flow (one tick)

1. `ExecutionService.on_tick(tick)` — ignores other instruments; rejects out-of-order ticks.
2. Builds an immutable `StrategyContext` (time, session, instrument, latest tick, recent candles,
   current position quantity). No callables, no references to services.
3. `strategy.on_tick(ctx)` returns signals. Exceptions or non-`TradingSignal` output → `STRATEGY_ERROR`,
   no order. Signals for another strategy id or instrument are discarded.
4. Signal → `OrderRequest` (MARKET, INTRADAY, `request_id = "REQ-" + signal_id`). ENTRY quantity from
   `size_long_entry`; EXIT quantity = held long quantity.
5. `RiskContext` assembled from: account snapshot, positions + reconciliation status, latest tick,
   realized + unrealized P&L, entries today, used request ids, active orders, UNKNOWN orders, kill switch.
6. `RiskEngine.evaluate` → `RiskDecision`. Rejected → `RISK_REJECTED` with all failure reasons; no order.
7. `OrderManager.create_order(request, decision)` → `Order` (CREATED) → `mark_submitted` (SUBMITTED).
8. `executor.submit_order(order_id, request)` exactly once:
   * `ACCEPTED` → ACKNOWLEDGED + broker id bound.
   * `REJECTED` → REJECTED.
   * `AMBIGUOUS`, exception, or malformed reply → **UNKNOWN**, positions marked unreconciled, no retry.
9. Later, `on_fill(fill)` updates order and position; `resolve_unknown(order_id, evidence)` resolves
   ambiguity.

## 4. Trust boundaries

| Boundary | Direction | Control |
|---|---|---|
| Strategy → service | signals in | Type check, strategy/instrument match, domain validation, full risk evaluation |
| Service → executor | order out | Only after approved `RiskDecision`; executor must declare `SIMULATED` in M1 |
| Executor → service | results in | Non-`SubmissionResult` or exception → UNKNOWN |
| Broker data → domain | ticks, fills, positions, balances | Constructors reject floats, NaN, naive timestamps, negative/zero prices, inconsistent OHLC, crossed quotes, over-fills, conflicting duplicate fills, broker-id rebinding |
| Config file → settings | JSON in | Unknown keys rejected; floats for money rejected; LIVE / unsafe flags rejected; no secrets read |

## 5. Failure handling

| Failure | Behaviour |
|---|---|
| Stale / missing / future-dated / wrong-instrument tick | `market_data` check fails → reject (entries and exits) |
| Account snapshot missing, stale (>60 s) or future-dated | `account_state` fails; dependent checks fail with "cannot evaluate" |
| Positions not reconciled / mismatch | `reconciliation` fails → reject all orders |
| Any order UNKNOWN | `ambiguous_orders` fails → reject all orders until reconciled |
| Submission timeout / transport error / garbage reply | Order → UNKNOWN; no retry; positions → UNRECONCILED |
| Strategy exception | Contained; `STRATEGY_ERROR`; no order |
| A risk check itself raises | That check is recorded as failed → reject |
| Missing mark price for an open position | ENTRY skipped (P&L unknown) |
| Daily loss reached | New ENTRY rejected; EXIT still allowed |
| Kill switch engaged | All new orders rejected (entries and exits) |
| Process crash between SUBMITTED and reply | Order remains SUBMITTED in memory only — **[Future]** persistence + startup reconciliation must treat it as UNKNOWN |

## 6. Deviations from the suggested structure

* `Order` lives in `domain/order.py` (not `orders/`) because the state machine is a domain invariant;
  `orders/` holds the stateful `OrderManager`. All twelve requested domain models remain in `domain/`.
* `MarketDataProvider` is defined in `brokers/interfaces.py` with the other gateway interfaces;
  `market_data/` holds broker-independent quality checks.
* The kill switch lives in `execution/` because it gates the execution path.

## 7. Known limitations (M1)

* All state is in memory; no persistence, no journal, no crash recovery.
* Single strategy and single instrument per `ExecutionService` instance.
* No exchange holiday calendar (`TradingSession.is_trading_day` must be supplied).
* No automatic square-off at `square_off_time`; the time is modelled but nothing acts on it.
* Pipeline only issues MARKET orders; LIMIT/STOP orders are supported by the model and risk engine only.
* No price-band / circuit-limit data; `price_sanity` uses a configurable deviation from last price.
* Trades-per-day counts every ENTRY that reached SUBMITTED (including broker-rejected and UNKNOWN).
* Position reconciliation compares quantities only, not average prices.
* Brokerage/tax estimation is not modelled; charges are only applied when supplied on fills.
