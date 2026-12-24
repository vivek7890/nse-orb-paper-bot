# Security

## M1 posture

| Property | Status |
|---|---|
| Broker connectivity | **None.** No HTTP client, no sockets, no broker SDKs. |
| Credentials | **None read, stored or referenced by value.** (M1. Phase 1: SmartAPI credentials come from the environment or a `chmod 600` env file, held in memory, never logged; see PAPER_TRADING.md.) |
| Live trading | **Refused** at three layers: `AppSettings` (LIVE / `live_trading_enabled`), `ExecutionService` (non-SIMULATED executor), and the SmartAPI order adapter (declares LIVE). |
| Third-party dependencies | **None.** Standard library only → no supply-chain surface. |
| Tests | Network blocked for the entire run (`tests/__init__.py`); a test asserts the guard works. |

## Threat model (for later milestones)

| Threat | Control (implemented / future) |
|---|---|
| Strategy bug places unintended orders | Strategies only return signals; every signal passes 17 risk checks **[implemented]** |
| Duplicate orders from retries / replays | Single-use `request_id`; no retry API; active-order check **[implemented]** |
| Ambiguous submission silently duplicated | UNKNOWN blocks trading until reconciled **[implemented]** |
| Stale / manipulated market data | Freshness, future-timestamp and instrument checks; Decimal-only prices **[implemented]** |
| Broker API returns bad data | Domain constructors validate everything at the boundary **[implemented]**; adapter parsing **[future]** |
| Gateway treated as risk authority | Architecture: gateway receives only pre-approved orders **[design]** |
| Credential leakage | No secrets in config; config loader rejects unknown keys; `.gitignore` excludes `.env`/local config **[implemented]**; secret storage design **[future, owner decision]** |
| Runaway losses | Daily loss limit, per-trade risk, trade count, no leverage **[implemented]**; persistent daily state **[future, required before live]** |
| Operator cannot stop the system | Kill switch interface + in-process latch **[implemented]**; broker-side cancel-all/flatten **[future]** |

## Kill switch

* `KillSwitch` interface: `is_engaged()`, `engage(reason, at)`, `reset(authorised_by, reason, at)`.
* `InMemoryKillSwitch`: latching (repeated engages keep the first reason), reset requires a named person
  and a reason, everything is logged in memory.
* When engaged, the risk engine rejects **all** new orders.
* **Not implemented:** cancelling working orders at the broker, flattening positions, persistence across
  restarts, external triggers (file/signal/HTTP), automatic triggers (e.g. on daily-loss breach).

## Known weaknesses

* Python offers no true encapsulation; the "only ExecutionService reaches the broker" rule is enforced
  by structure and tests, not by the runtime. Code review must keep it.
* All state is in memory. A crash loses order state, P&L and trade counts. **Persistence and startup
  reconciliation are mandatory before any live trading.**
* No audit log written to disk yet (decisions and outcomes exist in memory only).
