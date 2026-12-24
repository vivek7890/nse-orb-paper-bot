# Broker Integration

**Status (Phase 1, 2026-12-07):** interfaces plus the direct SmartAPI adapter below. Only the files on the
allow-list in `tests/unit/test_strategy_isolation.py` may import networking modules.

## Interfaces (`src/trading_bot/brokers/interfaces.py`)

| Interface | Methods | Used by |
|---|---|---|
| `OrderExecutor` | `environment`, `submit_order(order_id, request)`, `cancel_order(order_id, broker_order_id)`, `get_order_report(broker_order_id)`, `list_order_reports()` | `ExecutionService` only |
| `MarketDataProvider` | `get_last_tick(instrument)`, `get_candles(instrument, start, end, interval_minutes)` | future data feed |
| `PositionProvider` | `get_positions()` | future reconciliation job |
| `AccountProvider` | `get_account_balance()` | future account refresh |
| `FullBrokerInterface` | all of the above + `name`, `health_check()` (was `BrokerAdapter`) | not used |

Supporting types: `BrokerEnvironment` (SIMULATED / LIVE), `SubmissionOutcome`
(ACCEPTED / REJECTED / AMBIGUOUS), `SubmissionResult`, `BrokerOrderReport`.

### Executor contract

* `submit_order` sends **exactly once** and never retries internally.
* Timeouts, connection errors, HTTP 5xx, unparseable or partial responses → `AMBIGUOUS` (or raise; the
  service maps exceptions to UNKNOWN as well).
* `REJECTED` only when the broker definitively refused the order.
* `ACCEPTED` must carry the broker order id.
* The executor declares its `environment`; `ExecutionService` refuses anything but `SIMULATED` in M1.

### Who can reach the broker

`ExecutionService` stores the executor in a name-mangled private attribute and exposes no accessor.
Strategies receive only an immutable `StrategyContext`. The `strategies` package may import only
`domain` (AST-enforced). Python cannot make this a hard security boundary — it is an architectural
invariant enforced by tests and review (see SECURITY.md).

## BrokerAdapter (`brokers/adapter.py`): the only way to reach a broker

`BrokerAdapter(broker_name, env, instruments)` builds the selected adapter and delegates `place_order` /
`submit_order`, `cancel_order`, `order_book` / `list_order_reports`, `get_order_status`, `position_book` /
`get_positions`, `health_check`, `login`, `logout` (same signatures as `OrderExecutor` / `PositionProvider`).
`broker_name` is `angel_one` or `fivepaisa`.

* Selection: `BROKER` env var (or env file), else `"broker"` in the config, else `angel_one`. `angelone` is
  accepted for `angel_one`. Unknown name → `ValueError`; `zerodha` / `upstox` → `NotImplementedError` (TODO).
* Only `brokers/adapter.py` imports `AngelOneAdapter` / `FivePaisaAdapter`; only `app/cli.py`, `runners/main.py`
  and the dashboard import `BrokerAdapter` (tests enforce both).
* `environment` is the wrapped adapter's (`LIVE`), so `ExecutionService` refuses it. `runners/main.py` builds it
  once at startup (no login) and never hands it to the bot; paper orders are filled by `PaperExecutor`. Missing
  credentials for the selected broker are reported (log, dashboard), not fatal, in paper mode.
* The dashboard is a separate process: it shows the broker the running bot recorded in `state.json`
  (`broker`, `broker_note`), or the configured one when the bot is offline.

## AngelOneAdapter (`brokers/smartapi/orders.py`) **[built, refused: declares LIVE]**

Direct to Angel One SmartAPI; there is no gateway. (An OpenAlgo gateway adapter existed briefly and was
removed on 2026-12-07 at the owner's request; M2_INTEGRATION_DESIGN.md is kept as history only.)

| Concern | How |
|---|---|
| Login + TOTP | `AngelOneAdapter.login()` → `loginByPassword` with client code, PIN and a 6-digit RFC 6238 TOTP generated locally from `ANGEL_TOTP_SECRET` (`smartapi/totp.py`, stdlib). Tokens held in memory only. `logout()`, or `with broker:` for both. |
| Place | `submit_order` / `place_order`: one `placeOrder` POST, never repeated, never re-logs-in. Our order id goes in `ordertag` (≤ 20 chars) for reconciliation. Transport errors, 5xx, generic errors and a reply without `orderid` → `AMBIGUOUS` (UNKNOWN). |
| Cancel | `cancel_order` → `cancelOrder` with the variety the order was placed with. Acceptance is confirmed via status. |
| Status | `get_order_report` / `get_order_status` / `list_order_reports` → `getOrderBook` (GET). Angel status strings map via `ANGEL_STATUS`; any unknown string → UNKNOWN. |
| Positions | `get_positions` → `getPosition`; positions in other instruments go to `unmanaged_positions`; malformed rows raise (never "flat"). |
| Order book / position book | `order_book()` = `list_order_reports()`, `position_book()` = `get_positions()`. |
| Session | Read calls re-login once on an expired session (≤ 1/min); `health_check()`; optional `ANGEL_PUBLIC_IP` for the `X-ClientPublicIP` header. |
| Symbols | `tradingsymbol` is `<SYMBOL>-EQ` with the numeric `symboltoken` from the instrument master. |

HTTP is our own stdlib client, not the SDK (owner decision 2026-12-07): SDK 1.5.5 `SmartConnect` calls api.ipify.org at import
and then sends a hard-coded public IP, logs request headers including the JWT to `./logs/` on network errors, and its
`placeOrder` returns None for both rejections and garbled replies. Wire format is from that SDK; order-book and position response fields are
from Angel's docs and have not been seen on a live account.

## FivePaisaAdapter (`brokers/fivepaisa/`) **[built, refused: declares LIVE]**

Selected with `BROKER=fivepaisa` (or `"broker": "fivepaisa"` in the config) through `BrokerAdapter`. Same contract and rules as AngelOneAdapter.

### 5paisa market data (`market_data/fivepaisa_feed.py`)

`MARKET_DATA_BROKER=fivepaisa` (or BROKER=fivepaisa with MARKET_DATA_BROKER unset) streams ticks from
5paisa instead of Angel One. With BROKER=fivepaisa and PAPER_TRADE=true only the six `FIVEPAISA_*`
variables are needed; no Angel One account at all (`brokers/credentials.py`).

| Concern | How |
|---|---|
| Transport | Own `FivePaisaFeed` on `websocket-client`, TLS verified, reconnect with backoff (1 s → 30 s). py5paisa is a protocol reference only. |
| URL | `wss://{a,b,}openfeed.5paisa.com/feeds/api/chat?Value1=<access token>\|<client code>`; host from the token's `RedirectServer` claim. The URL carries the token, so it is never logged (errors log only type + HTTP status). |
| Subscribe | `{"Method":"MarketFeedV3","Operation":"Subscribe","ClientCode":..,"MarketFeedData":[{"Exch":"N","ExchType":"C","ScripCode":<NSE token>}]}` |
| Ticks | JSON list; `Token`, `LastRate`, `TotalQty` (cumulative volume), `BidRate`, `OffRate`, `TickDt` (`/Date(ms)/`, read as UTC). **Unconfirmed on a live account.** Unparseable items are dropped and counted. |
| Candles | Unchanged: ticks go into `StreamingQuoteSource` and the existing `CandleBuilder`; the ORB strategy sees identical candles (a test replays a full paper day through the 5paisa wire format and gets the same trade). |
| Warm-up history | `GET https://openapi.5paisa.com/V2/historical/N/C/<scrip>/1m?from=..&end=..` (`FivePaisaHistory`). |
| REST snapshot quotes | Not implemented: `feed.source` must be `websocket` with 5paisa data (refused otherwise). |
| Tokens | Still from Angel One's **public** instrument master (no credentials); NSE token = 5paisa ScripCode. |
| If `TickDt` is really IST | Every tick looks 5.5 h off; the quality gate (5 s stale / 2 s future) blocks all orders: no trades, not bad trades. `check` prints tick ages. |

| Concern | How |
|---|---|
| Login + TOTP | `TOTPLogin` (client code, 6-digit TOTP from `FIVEPAISA_TOTP_SECRET`, PIN) → `RequestToken` → `GetAccessToken` (user id, encryption key) → bearer token, memory only. No logout endpoint exists; `logout()` drops the token. |
| Daily-token login | Without `FIVEPAISA_TOTP_SECRET`, `FIVEPAISA_ACCESS_TOKEN` is used as the bearer token, no login call. It must be the API access token from `GetAccessToken`: get it with `python -m trading_bot.brokers.fivepaisa.get_token` (5paisa OAuth: `dev-openapi.5paisa.com/WebVendorLogin/VLogin/Index?VendorKey=<FIVEPAISA_CLIENT_ID, the API key>&ResponseURL=..&state=..` → browser redirect to `http://127.0.0.1:8765/callback?RequestToken=..&state=..` (valid ~30 s; by default nothing listens there, you paste the address; `--callback` catches it with a one-shot local server) → `GetAccessToken` with user key, encryption key, user id). The xstream.5paisa.com `JwtToken` cookie is a website session token and is rejected. Refused at start if it is not a JWT or its `exp` has passed; if 5paisa rejects it mid-day the bot stops with "paste today's token" instead of re-logging in. TOTP wins when both are set; one of the two is required. |
| Place | `V1/PlaceOrderRequest`: `Exchange N`, `ExchangeType C`, `ScripCode` = NSE token, `IsIntraday true` (MIS only), `Price 0` for MARKET, `StopLossPrice` for STOP_LIMIT; STOP_MARKET and non-intraday refused locally. Our order id → `RemoteOrderID`. Sent once. `Status 0` + `BrokerOrderID` → ACCEPTED; other failure replies → REJECTED unless they read like a timeout; transport errors, 5xx, unreadable replies, success without id → AMBIGUOUS. |
| Cancel | `V1/CancelOrderRequest` by `ExchOrderID` (looked up from the order book; not sent if the order has none yet). |
| Order book | `V3/OrderBook` → `OrderBookDetail`; `OrderStatus` via `FIVEPAISA_STATUS`, unknown → UNKNOWN. |
| Positions | `V2/NetPositionNetWise` → `NetPositionDetail`; malformed rows raise. |

Own stdlib HTTP client with verified TLS, not the py5paisa SDK (owner decision 2026-12-07). py5paisa 0.7.21.2
sets `verify=False` on every request, catches every exception and returns `None` (rejected vs. timed-out
orders are indistinguishable), builds requests in a module-level dict that is never cleared, prints the
login request token, and pins `pyjwt==2.3.0`. Routes and fields are taken from its source; response field
names are unverified until `python -m trading_bot check` runs with `"broker": "fivepaisa"`.

### Future adapters

`TODO(ZerodhaAdapter)` and `TODO(UpstoxAdapter)` with a checklist are in `brokers/__init__.py`; register new
brokers in `brokers/adapter.py` (`BROKERS`, `_build`) and `config.settings.BROKERS`.

### Open questions

* Behaviour of Angel One auto square-off for MIS and how it appears in the order book.
* Order-status polling cadence vs. Angel's rate limits (order book is rate-limited per second).
* Static-IP registration requirements for order APIs.
