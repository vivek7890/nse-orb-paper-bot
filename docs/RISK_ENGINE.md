# Risk Engine

**Status: Implemented** in `src/trading_bot/risk/`. Tested in `tests/unit/test_risk_engine.py` and
through the pipeline in `tests/unit/test_execution_service.py`. **Not connected to any broker.**

## Contract

```python
decision = RiskEngine(RiskLimits()).evaluate(order_request, risk_context)
decision.approved        # True only if every check passed
decision.checks          # one RiskCheckResult(name, passed, message) per check, always all 17
decision.reasons         # failures if rejected; every check's message if approved
```

* **Deterministic & pure:** no I/O, no clock reads, no internal state. Time comes from `RiskContext.now`.
* **Never short-circuits:** all checks run so the decision explains every problem at once.
* **Fails closed:** if a check raises, it is recorded as failed and the order is rejected.
* **Order creation requires approval:** `OrderManager.create_order` refuses a missing, rejected or
  mismatched `RiskDecision`.

## Default limits (TEST DEFAULTS — not owner-approved)

| Setting | Default | Notes |
|---|---|---|
| `max_risk_per_trade_pct` | 0.005 (0.5 %) | of `min(total_equity, start_of_day_equity)` |
| `max_daily_loss_pct` | 0.01 (1 %) | of start-of-day equity; realized (net of charges) + unrealized |
| `max_open_positions` | 1 | open positions **plus** instruments with active orders |
| `max_trades_per_day` | 3 | ENTRY orders that reached SUBMITTED today |
| `max_tick_age` | 5 s | |
| `max_clock_skew` | 2 s | future-dated data tolerance |
| `max_account_age` | 60 s | |
| `market_order_price_buffer_pct` | 0.5 % | MARKET orders priced at last × 1.005 for risk/capital |
| `max_limit_price_deviation_pct` | 2 % | limit price vs last traded price |
| `max_order_value`, `max_order_quantity` | none | optional hard caps |
| `allowed_exchanges` | {NSE} | |
| `intraday_only` / `allow_overnight` / `allow_leverage` / `allow_derivatives` / `allow_short_selling` | true / false / false / false / false | **Only these values are accepted in M1**; anything else raises `ConfigurationError` |

All values are configurable via `RiskLimits(...)` or the `risk` section of the JSON config
(`examples/config.example.json`). Monetary/percentage values in JSON must be strings (floats are rejected).

## Checks (in evaluation order)

| # | Name | Applies to | Rejects when |
|---|---|---|---|
| 1 | `kill_switch` | all | kill switch engaged |
| 2 | `session` | all | not a trading day; wrong date; ENTRY outside 09:15–entry cutoff (14:45); EXIT outside market hours |
| 3 | `account_state` | all | account snapshot missing, older than `max_account_age`, or future-dated |
| 4 | `reconciliation` | all | position book not RECONCILED with broker |
| 5 | `ambiguous_orders` | all | any order is UNKNOWN |
| 6 | `duplicate_order` | all | `request_id` already used, or an active order exists on the instrument |
| 7 | `instrument` | all | not cash equity (no derivatives) or exchange not allowed |
| 8 | `product` | all | product is not INTRADAY |
| 9 | `direction` | all | ENTRY is not BUY (no shorting); EXIT is not SELL, has no long, or exceeds held quantity |
| 10 | `market_data` | all | tick missing, stale, future-dated, or for another instrument |
| 11 | `price_sanity` | limit orders | limit price deviates > 2 % from last, or cannot be validated |
| 12 | `stop_loss` | ENTRY | stop missing or not below estimated entry price |
| 13 | `risk_per_trade` | ENTRY | `(est. entry − stop) × qty` > risk budget, or account unknown |
| 14 | `daily_loss` | ENTRY | current loss ≥ limit, or current loss + this trade's risk > limit |
| 15 | `open_positions` | ENTRY | already exposed to this instrument (no pyramiding), or exposure count ≥ limit |
| 16 | `trades_per_day` | ENTRY | entries today ≥ limit |
| 17 | `capital` | ENTRY | estimated order value > available cash (no leverage), or exceeds optional caps |

### Why EXIT orders bypass checks 12–17

A position must always be closable — including after the daily loss limit is reached. EXIT orders
can only reduce an existing long (check 9), so they cannot add risk. They are still subject to the kill
switch, session, account, reconciliation, ambiguity, duplicate and market-data checks.

**Owner decision:** whether the kill switch should allow risk-reducing exits. M1 blocks *all* orders when
engaged, which means flattening needs a separate, supervised procedure (not implemented).

## Sizing

`size_long_entry` proposes `floor(min(risk_budget / (entry − stop), cash / entry))`, rounded down to the
lot size. The execution service uses last price × (1 + buffer) as entry. The risk engine independently
re-validates the result.

## Inputs (`RiskContext`)

`now`, `session`, `account`, `positions`, `positions_reconciled`, `latest_tick`, `realized_pnl_today`,
`unrealized_pnl`, `entries_today`, `seen_request_ids`, `active_order_instruments`, `has_unknown_orders`,
`kill_switch_engaged`. In the pipeline these are assembled by `ExecutionService._risk_context` from the
order manager, position tracker, tick cache, account snapshot and kill switch.

## Limitations

* No circuit-limit / price-band data, no liquidity or spread checks, no per-instrument concentration
  rules beyond `max_open_positions`.
* No estimate of brokerage/taxes in the risk budget.
* Daily state (P&L, trade count) lives in memory and resets with the process. A restart mid-day would
  forget earlier losses — **must be fixed (persistence) before any live use.**
* Equity percentages are measured against broker-reported equity; the definition of "equity" for
  Angel One (cash vs. margin vs. collateral) must be confirmed.
