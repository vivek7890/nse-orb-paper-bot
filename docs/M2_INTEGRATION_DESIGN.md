# M2 Integration Design: OpenAlgo as Broker Gateway

> **Superseded (2026-12-07).** The owner dropped OpenAlgo; the bot talks to Angel One SmartAPI directly
> (`brokers/smartapi/`). The OpenAlgo adapter was removed. This document is kept as history only.

**Milestone:** M2.1 (design and documentation only) · **Date:** 2026-11-18 · **Status:** Revision 10, draft for owner review (changes in Section 18). Not accepted or closed

> **Scope of this document.** This is a design. Nothing in it has been implemented. No OpenAlgo
> instance was started, no broker was contacted, no network request was made and no package was
> installed. Every OpenAlgo behaviour below comes from **static reading** of the pinned source in
> `~/openalgo-audit/_source/openalgo` (read-only) and from the M0 audit reports in
> `~/openalgo-audit/`. ⚖️ marks items that need legal review.

**Confidence labels** (same meaning as the M0 audit):

| Label | Meaning |
|---|---|
| **Confirmed** | Read in the pinned source code |
| **Partially confirmed** | Code read, but the real broker behaviour it depends on is not observed |
| **Unverified** | Not read in code, or depends entirely on Angel One / runtime behaviour. **Must be tested in M2.5 before it is relied on** |

---

## 1. Pinned OpenAlgo version: evidence

All evidence below was collected with read-only git commands (`GIT_OPTIONAL_LOCKS=0`, hooks disabled)
on the local clone. **No network access was used, so nothing was re-checked against GitHub.**

| Item | Evidence | Result |
|---|---|---|
| Commit | `git rev-parse HEAD` | `1f25584cf9786287202a15da9d6cc115bf01499b` ✅ matches audit |
| Commit metadata | `git log -1` | 2026-11-17 20:21:29 +0530, author `Marketcalls`, "fix(env): say the FERNET_SALT in .env is in use when only its line could not move (#2465)" ✅ matches audit date |
| Branch | `git rev-parse --abbrev-ref HEAD` | `main` |
| Package version | `pyproject.toml` L3–4 | `name = "openalgoUI"`, `version = "2.0.3.4"` ✅ |
| Nearest tag | `git describe --tags` | `openalgo-alert-channels-nuvama-10-g1f25584cf`, so HEAD is **10 commits after** the latest release tag. **No tag points at HEAD** |
| Working tree | `git diff --stat HEAD`; `git ls-files --others --exclude-standard` | Empty: no modifications and no untracked files. Clone is unmodified ✅ |
| Remote | `git remote -v` | `https://github.com/marketcalls/openalgo.git` |
| Licence | `License.md` (header per M0 audit) | AGPL-3.0 |

**Pinning decision (proposed):**

1. Pin by **commit SHA** `1f25584cf9786287202a15da9d6cc115bf01499b`, not by tag. Tags are named after features, not semver, and no tag marks this commit.
2. In M2.5, build the image **locally from this SHA**: a fresh checkout outside `~/openalgo-audit/`, which stays read-only. Record the resulting image digest in our repository. Do not use a prebuilt image from a registry; its contents are not tied to the audited SHA.
3. Python dependencies are already exact-pinned through OpenAlgo's `uv.lock`.
4. **Upgrade policy:** any SHA change needs (a) a diff review of every file on our call path (allow-listed endpoints in Section 6.5 and their service and broker code), (b) the full conformance suite (M2.5) re-run in Analyzer Mode, and (c) owner approval.

---

## 2. Architecture overview

```
 ┌──────────────────────────── host (Ubuntu 24.04) ─────────────────────────────────────────┐
 │                                                                                           │
 │  Strategy modules / AI research tools          (NO API key, NO network path to OpenAlgo)  │
 │        │  TradingSignal only (in-process, immutable StrategyContext in)                   │
 │        ▼                                                                                  │
 │  ┌─────────────────────────── nse-trading-bot execution service ───────────────────────┐  │
 │  │  ExecutionService ─▶ RiskEngine (17 checks) ─▶ OrderManager (FSM, UNKNOWN)          │  │
 │  │        │                                          │                                 │  │
 │  │        │                     PositionTracker ◀────┤      KillSwitch (persistent)    │  │
 │  │        │                                          │                                 │  │
 │  │        ├──▶ Journal (SQLite, write-ahead)  ◀──────┘      Reconciler                 │  │
 │  │        ▼                                                    │                       │  │
 │  │  OpenAlgoAdapter (only holder of OPENALGO API key) ◀────────┘                       │  │
 │  └────────│────────────────────────────────────────────────────────────────────────────┘  │
 │           │ HTTP POST /api/v1/<allow-listed>  (127.0.0.1 only)                            │
 │           ▼                                                                               │
 │  ┌──────────────────────┐   deny-by-default path allow-list, method/size limits,          │
 │  │ Restricted API proxy │   rate cap, no body logging, own "denied" marker                │
 │  └──────────│───────────┘                                                                 │
 │             │ internal Docker network (no published ports on OpenAlgo itself)              │
 │             ▼                                                                             │
 │  ┌──────────────────────────────────────────────┐                                         │
 │  │ OpenAlgo @1f25584 (unmodified, own compose    │──▶ Angel One SmartAPI (egress-limited)  │
 │  │ project, own volumes, order_mode = auto)      │                                         │
 │  └──────────────────────────────────────────────┘                                         │
 │             ▲ owner-only UI on a separate 127.0.0.1 port (broker login, API key creation)  │
 └──────────────────────────────────────────────────────────────────────────────────────────┘
```

**Principles carried over from M1:**

- Our application is the only strategy, risk, permission and lifecycle authority.
- OpenAlgo is an **untrusted, stateless transport**.
- The **broker's books are the primary evidence** of what exists at Angel. They are subject to the read-quality limits in Section 8.6 and are **never assumed complete**. **Our journal is the record** of what we intended and attempted to send.

---

## 3. Component responsibilities

| Component | Owns | Must never | Status |
|---|---|---|---|
| **Strategy modules** | Producing `TradingSignal`s from an immutable `StrategyContext` | Import anything but `domain` (AST-enforced in M1); see any key, URL, adapter or service object; call the network | Interface exists (M1) |
| **AI tools** (Claude Code, research agents) | Research, code under review, proposals | Hold or read the OpenAlgo API key, broker credentials or OpenAlgo's `.env`/DB volumes; reach OpenAlgo or the proxy | Policy (Section 6) |
| **ExecutionService** | Pipeline orchestration; sole owner of the adapter; trading-state gate (RECOVERING / RECONCILED / HALTED) | Expose the adapter; trade while UNKNOWN orders or unreconciled positions exist | Implemented offline (M1); gate is new (M2.4) |
| **RiskEngine** | Every pre-trade decision (17 checks) | Be bypassed; read OpenAlgo risk settings as authoritative | Implemented (M1) |
| **OrderManager** | Order FSM, single-use `request_id`, UNKNOWN handling | Retry a placement; leave UNKNOWN without an authenticated operator action (Section 8.9) | Implemented in memory (M1); persisted in M2.2 |
| **PositionTracker** | Fill-driven positions, P&L, reconciliation status | Accept the broker position book silently when it disagrees | Implemented (M1) |
| **KillSwitch** | Latching halt, operator reset | Lose state on restart; rely on OpenAlgo `closeposition` / `cancelallorder` | Interface + in-memory (M1); persistent in M2.2; verified flatten in M2.4 |
| **Journal (SQLite)** | Write-ahead record of intents, placement and cancel attempts, instrument slots, events, fills, reconciliations, kill-switch history, daily state | Store secrets | M2.2 |
| **Reconciler** | Comparing the journal with order, trade and position books; building evidence packs for operator resolution of UNKNOWN; startup gate | Resolve UNKNOWN by itself; infer absence of activity from any broker book (Section 8.6) | M2.4 |
| **OpenAlgoAdapter** | HTTP to the allow-listed endpoints; strict parsing into domain objects; response classification | Retry a write; make any decision; log the API key | M2.3 (offline) |
| **Restricted API proxy** | Network-level allow-list in front of OpenAlgo | Log request bodies (they contain the key) | M2.5 |
| **Operator console** | The only channel for authenticated human operator commands (Section 8.9) | Accept an identity supplied in a message; be usable by strategies, AI tools, the adapter or the reconciler | Design only; **prerequisite** before M2.5 (Section 8.9) |
| **OpenAlgo** | Angel authentication, master contracts, symbol mapping, broker REST calls, order-update stream | Be treated as risk, strategy or lifecycle authority; be reachable from anything but the proxy | External, pinned |

---

## 4. Data flows

### 4.1 Entry order (target design)

1. Tick arrives, the strategy returns a signal and `RiskEngine.evaluate` approves it (unchanged from M1).
2. **Gateway mode assertion:** the adapter calls `POST /api/v1/analyzer` and compares `data.mode` with the deployment's expected mode. A mismatch, error or unparseable reply is a **mode safety incident** (Section 6.6): the kill switch engages and no order is sent. The assertion is valid for that order only; there is no caching. It narrows, but does not remove, the mode-change race (Section 6.6).
3. `OrderManager.create_order` creates the order, then `mark_submitted`. **In one SQLite transaction, committed before any network I/O**, the journal acquires the instrument slot (Section 8.1) and writes the order row, the `SUBMITTED` event and the `placement_attempts` row (at most one per order, Section 9).
4. The adapter sends **one** `POST /api/v1/placeorder`.
5. The adapter runs the post-write mode check (Section 6.6). The response is classified (Section 8.2) as ACCEPTED, REJECTED_BEFORE_SEND or UNKNOWN, and the result is journaled.
6. Fills are learned from trade-book observations (primary evidence) and the order-update WebSocket (hint only). See Section 8.4.
7. Positions are reconciled against the position book after every fill change and on a timer.

### 4.2 Startup

The process starts in `RECOVERING`, with entries **and** strategy exits blocked.

1. Load the journal and run crash recovery (Section 9). Interrupted placements become **UNKNOWN**. Interrupted cancels are recorded as `INTERRUPTED`, and the bound order stays CANCEL_PENDING. No UNKNOWN order is resolved automatically.
2. Restore the kill-switch latch and today's daily state: start-of-day equity, realized P&L and entry count.
3. Check the gateway: proxy `ping`, then analyzer-mode assertion.
4. Read the order, trade and position books and classify each read (Section 8.6). Every bound non-terminal order must appear, by broker order id, in a `CONTROLS_PRESENT` order-book read. Absence of other activity cannot be inferred from any broker book, so the gate also needs a valid **operator attestation** (Section 8.6), whether the books are empty or not.
5. Initialise or restore today's account baseline (Section 8.8).
6. Run the reconciler (Section 8.5).
7. Only if no order is UNKNOWN (UNKNOWN orders are resolved only by an authenticated operator, Sections 8.3 and 8.9) **and** every position is `VERIFIED` (Section 8.4) **and** today's baseline is valid does the state become `RECONCILED`, which allows new entries. Otherwise the state is `HALTED_NEEDS_OPERATOR` and the reason is shown.

### 4.3 Market data

Market data is read-only. It comes from OpenAlgo `quotes` (REST) and the market-data WebSocket on 8765 through the proxy.

The REST quote has **no exchange timestamp** (F-M21-04). Our `MarketTick.exchange_timestamp`, and with it the staleness check, cannot be filled honestly from REST quotes. See open question Q3.

---

## 5. Broker adapter interface (proposed changes, design only)

M1's `brokers/interfaces.py` is kept. These additions are **proposals for M2.3**. No M1 code is changed in M2.1.

| Change | Reason |
|---|---|
| `BookRead[T]`, a result type with `read_id`, `book`, `outcome ∈ {RECEIVED, NO_RESPONSE}`, `requested_utc_us`, `requested_jseq`, `received_utc_us` (None unless `RECEIVED`), `received_jseq` (None unless `RECEIVED`), `endpoint_ok`, `controls_present`, `read_class ∈ {ERROR, EMPTY, CONTROLS_MISSING, CONTROLS_PRESENT}`, `items` and `raw_digest`. Every field except `outcome` has the same name, value type and meaning as the Section 9 `book_reads` column of that name. **`outcome` differs:** `BookRead.outcome` is the caller-facing result enum {`RECEIVED`, `NO_RESPONSE`}, while `book_reads.outcome` is the journal lifecycle enum {`PENDING`, `RECEIVED`, `NO_RESPONSE`, `INTERRUPTED`}. Sequence semantics are defined below the table | An empty book from OpenAlgo can mean "error" (F-M21-01), and no read can be shown to be complete. Callers must be forced to deal with both (Section 8.6). The sequence values make each read's place in the journal provable (Sections 8.7, 9) |
| `read_order_book() -> BookRead[BrokerOrderReport]`, `read_trade_book() -> BookRead[BrokerTradeReport]`, `read_position_book() -> BookRead[Position]`, `read_funds() -> BookRead[FundsSnapshot]` | Replace `list_order_reports()` / `get_positions()`, which cannot express "read failed" or "empty but untrusted" |
| New `BrokerTradeReport(broker_order_id, quantity, price, broker_time)` | The trade book has no trade id (F-M21-03). The adapter does **not** derive one; rows are handled as a multiset (Section 8.4) |
| `BrokerOrderReport.filled_quantity` is computed by the adapter **from the trade book**, never from the order book | The order book has no filled-quantity field for Angel (F-ANG-05) |
| `BrokerOrderReport.raw_status: str` kept alongside the mapped status | For audit, and to detect unmapped status strings |
| `cancel_order` → `CancelResult(outcome ∈ {REQUESTED, REFUSED, UNKNOWN})` | A successful cancel response means "Angel accepted the cancel request", not "cancelled" |
| `get_gateway_mode() -> GatewayMode{ANALYZE, LIVE}` (read-only); **no setter exists anywhere** | Mode assertion before every write |
| `BrokerEnvironment` gains `GATEWAY_PAPER` (OpenAlgo Analyzer Mode) | Distinct from in-process `SIMULATED` and from `LIVE`. M1's `ExecutionService` gate is widened only on owner approval (D6) |
| `client_reference` stays optional, but is **always `None` for OpenAlgo** | OpenAlgo neither forwards our `strategy` field to Angel nor exposes Angel's `ordertag` in the REST order book (F-M21-02) |

Interfaces that are **not** added: modify order, smart order, basket, split, close-all, cancel-all, GTT, analyzer toggle.

**`BookRead` sequence semantics** (normative). Each field below has the same name, type and meaning as its Section 9 `book_reads` column. `outcome` is the one deliberate difference; see the first row.

| Field | Type | Allocated | Persisted | Meaning |
|---|---|---|---|---|
| `outcome` | Caller enum {`RECEIVED`, `NO_RESPONSE`} | Set when the read completes (steps 3 and 4) | `book_reads.outcome`, a lifecycle enum {`PENDING`, `RECEIVED`, `NO_RESPONSE`, `INTERRUPTED`} | A returned `BookRead` is always a **completed** read, so its outcome is one of the two terminal results of a live call. `PENDING` and `INTERRUPTED` are journal lifecycle states only (see the last prohibition) |
| `read_id` | INTEGER | In the request transaction (step 1 below) | `book_reads.read_id` | Identity of this one observation attempt |
| `requested_utc_us` | INTEGER, µs since the Unix epoch, UTC | Step 1 | `book_reads.requested_utc_us`, NOT NULL, never updated | Host wall-clock time at which this request was recorded, just before it was sent |
| `requested_jseq` | INTEGER from `journal_sequence` | Step 1 | `book_reads.requested_jseq`, NOT NULL, UNIQUE, never updated | Journal position marking the **start** of this observation |
| `received_utc_us` | INTEGER, µs since the Unix epoch, UTC, or none | Step 3, only if a response arrived | `book_reads.received_utc_us`, NULL unless `outcome = 'RECEIVED'` | Host wall-clock time at which the response was recorded |
| `received_jseq` | INTEGER from `journal_sequence`, or none | Step 3, only if a response arrived | `book_reads.received_jseq`, NULL unless `outcome = 'RECEIVED'`, UNIQUE, and greater than `requested_jseq` | Journal position at which the response was received **and** recorded |

Allocation steps (all journal writes go through the single journal writer, Section 8.1.1 P3, even when the read is made from another thread):

1. **Request record (write-ahead).** In one committed transaction, **before any bytes are sent** to the proxy:
   - allocate `requested_jseq` with the journal sequence allocator (Section 9, "Journal sequence allocation");
   - take `requested_utc_us`;
   - insert the `book_reads` row with `outcome = 'PENDING'`.

   The request is not sent until this commit succeeds. If the commit fails, no request is sent.
2. **Send** exactly one HTTP request for that `read_id`.
3. **Response record.** If an HTTP response (any status, any body) arrives, then in one transaction:
   - allocate a **new** `received_jseq` with the same allocator. It is always greater than `requested_jseq`, because allocation is serialised and monotonic (Section 9);
   - take `received_utc_us`;
   - set `outcome = 'RECEIVED'`, the read class and the digest;
   - insert the derived `order_observations` / `trade_observations` rows.
4. **No response.** On a timeout, connection error or truncated transfer, the row is closed with `outcome = 'NO_RESPONSE'` and `read_class = 'ERROR'`. `received_jseq` and `received_utc_us` stay **NULL**. No observation rows are created.

Prohibitions:

- `requested_jseq` is **never** assigned or changed after the request is sent, and never reconstructed from timestamps.
- `received_jseq` is **never** assigned without a recorded response.
- No **committed** sequence value is ever reused. A value from a rolled-back transaction was never durable and never attached to a sent request (Section 9, "Journal sequence allocation").
- `BookRead` objects returned to callers carry exactly the persisted values.
- **Public vs persisted outcome.** `BookRead.outcome` takes only `RECEIVED` or `NO_RESPONSE`. `PENDING` and `INTERRUPTED` are journal lifecycle states of `book_reads.outcome` and are **never returned as completed `BookRead` results**: `PENDING` exists only while the request is in flight, and `INTERRUPTED` is set only by crash recovery for a read whose process died (Section 9). Code that reads `book_reads` rows directly, such as the reconciler, evidence packs and recovery, handles all four lifecycle values. The two enums are distinct types and are not interchangeable.

---

## 6. Security and permission model

### 6.1 Secrets inventory

| Secret | Holder | Never in |
|---|---|---|
| Angel client code, PIN, TOTP | Owner only; typed into the OpenAlgo UI per login. OpenAlgo does not store PIN or TOTP (Confirmed, M0) | Our repo, our config, our process, any AI tool |
| Angel SmartAPI key/secret (`BROKER_API_KEY` / `BROKER_API_SECRET`) | OpenAlgo `.env` in its own compose project, mode `0600` | Our repo, our process |
| OpenAlgo `APP_KEY`, `API_KEY_PEPPER`, `FERNET_SALT` | OpenAlgo `.env` | Same as above |
| **OpenAlgo API key** | **Our execution service only** | Strategies, AI tools, proxy config, logs, argv, our JSON config, the git repo |

### 6.2 OpenAlgo API key isolation

1. The owner creates the key in the OpenAlgo UI and writes it to a file **outside the repository**. Proposed path: `~/.config/nse-trading-bot/secrets/openalgo_api_key`. Directory `0700`, file `0400`, owned by the OS user that runs the execution service. Owner decision: D2.
2. The execution service learns the file *path* from an environment variable *name*. This extends M1's `OpenAlgoConnectionSpec.api_key_env_var` idea: the variable holds a path, not the key. It reads the file **once at startup** into a `Secret` wrapper whose `repr`/`str` is `***`, then refuses to start if the file is group- or world-readable.
3. The key is never placed in argv, never put in an environment variable inherited by child processes, never logged, and never journaled. The adapter's HTTP layer masks the `apikey` JSON field before any debug logging. **This protects only our own logs.** It has no effect on what OpenAlgo writes internally (Section 6.3).
4. Strategies run in the same process in M2, so isolation is **architectural, not a hard boundary**. The rules: AST import rule (M1), no accessor on `ExecutionService`, and the adapter is name-mangled and private. A process split with separate OS users is proposed as a pre-live hardening step (D3).
5. AI tools: the secrets directory and OpenAlgo's compose directory and volumes must be **outside every workspace an AI tool can read**. A Claude Code deny rule on those paths is recommended (D4).
6. Rotation: the owner regenerates the key in the OpenAlgo UI, replaces the file and restarts the service. M0 SEC-6 says OpenAlgo may cache valid keys for about 1 h. **Unverified** whether rotation invalidates the old key immediately, so it must be tested in M2.5. The full rotation policy is in Section 6.3.

### 6.3 OpenAlgo data stores are secret-bearing (F-M21-07)

**What may hold the key or equivalent secrets:**

| Store | What it may contain | Basis |
|---|---|---|
| OpenAlgo API-log DB (`logs.db`, `api_logs` table) | **The OpenAlgo API key in plaintext.** `async_log_order` serialises `request_data` with no redaction. At least one error path (`restx_api/analyzer.py`, validation-error branch) passes the raw request including `apikey`. Other paths were not checked exhaustively, so more may exist | Partially confirmed |
| Main DB (`openalgo.db`) | Argon2 hash **and a Fernet-encrypted copy** of the API key. Fernet-encrypted broker session tokens. The encryption key derives from `API_KEY_PEPPER` + `FERNET_SALT` in `.env`, so **this DB plus `.env` can recover the API key and a live broker session** | Confirmed (M0, `database/auth_db.py`) |
| `.env` | Pepper, salt, `APP_KEY`, Angel SmartAPI key/secret | Confirmed |
| Application log files (`log/`) and container stdout (Docker `json-file` logs) | Request and response details at INFO/DEBUG. Angel funds logs the raw RMS response (`broker/angel/api/funds.py`, `logger.info(f"Margin Data: …")`). Whether any path logs the API key is **Unverified** | Partially confirmed |
| Other DBs (`latency.db`, `health.db`, `sandbox.db`), DuckDB history | Account activity; sandbox may store requests | Unverified |
| Backups or copies of any of the above | Everything above | — |

**Rules:**

1. **Classification.** Every item above, including every backup, copy, snapshot or export, is treated as secret-bearing, at the same level as the API-key file.
2. **Access.**
   - Host directories for OpenAlgo's `.env`, volumes and logs: `0700`, owned by a dedicated OS user (proposed `openalgo`). They are not readable by the execution-service user, the strategy runtime, or the owner's day-to-day shell user.
   - Docker group membership grants equivalent access, so it is restricted to the owner's admin account.
   - These paths are excluded from every AI tool workspace, with deny rules (D4).
   - They are excluded from cloud sync, unencrypted backups, and from this repository.
3. **Key exposure assumptions.** Anyone who can read `logs.db`, or `openalgo.db` together with `.env`, **must be assumed to hold the API key** and, for the second case, the broker session. Within the allow-list that means they can place and cancel orders. Via the UI routes they can toggle the trading mode (Section 6.6).
4. **Transport exposure.** The key travels in the JSON body over plaintext HTTP on loopback and the internal Docker network. Root on the host, or anyone able to capture traffic on the Docker bridge, can read it. Accepted on a single-owner host. Anything wider needs TLS (out of scope).
5. **Retention.**
   - Whether OpenAlgo has a configurable retention or purge setting for the API-log DB is **Unverified** (Q15).
   - Until that is known, the design assumes logs are kept **indefinitely**, so every key ever used remains on disk.
   - Proposed mitigation (owner procedure, D15): at each key rotation, archive or remove the old OpenAlgo log DBs while OpenAlgo is stopped. This uses OpenAlgo's own configuration and files only; no code is modified. **Whether OpenAlgo tolerates a removed `logs.db` must be checked in M2.5.**
   - Backups of OpenAlgo volumes must be encrypted at rest, stored outside AI-readable and synced paths, and retained no longer than D15 specifies.
6. **Rotation triggers** (D15):
   - on a schedule (proposed monthly);
   - immediately after any suspected exposure: an OpenAlgo DB, log or backup read by anyone other than the owner, a host compromise, or a Docker group change;
   - after any incident investigation that copied OpenAlgo data.

   Rotation is only effective once Q12 confirms the old key stops working. Until then, assume a rotated key may stay valid for up to about 1 h.
7. **What we do not claim:**
   - Our adapter's redaction, the proxy's no-body logging and our journal's exclusion of secrets **do not reduce exposure inside OpenAlgo**.
   - Sending only well-formed requests makes the known error path less likely, but **cannot be relied on**.

### 6.4 Network isolation

| Rule | Detail |
|---|---|
| OpenAlgo publishes **no** ports itself | Upstream `docker-compose.yaml` L9–11 publishes 5000 and 8765 on all interfaces (M0 SEC-5). Our compose override removes these |
| Proxy is the only bridge | It joins OpenAlgo's internal network and publishes `127.0.0.1:<api-port>` (REST) and `127.0.0.1:<ws-port>` (WS) only |
| Owner UI | A separate proxy listener on `127.0.0.1:<ui-port>` serving the OpenAlgo UI, for broker login and key management. The owner reaches it through a local browser or SSH tunnel, never from the internet. It is **not** used by our service. It is **off by default**, opened only for login or maintenance, and its mode-changing routes are denied (Section 6.6) |
| Egress | OpenAlgo egress limited to Angel hosts (`apiconnect.angelone.in`, `tns.angelone.in`, SmartAPI WebSocket host, master-contract download host). Exact host list is **Unverified** |
| Disabled features | MCP server, in-app agent, webhooks / Chartink, hosted strategies / Flow / openscript host, Telegram, WhatsApp, Slack and Discord bots, ngrok, Caddy, cloudflared. Done through config where possible, otherwise denied at the proxy |
| OpenAlgo order mode | `auto`, **not** semi-auto. Semi-auto routing fails open (M0 EX-7), and its queued response shape is not handled by our classifier (Q8) |

### 6.5 Restricted API proxy: allow-list

Default: **deny**. Only `POST`, JSON, body ≤ 8 KiB, on exactly these paths:

| Path | Purpose | Write? |
|---|---|---|
| `/api/v1/ping` | Gateway reachability + key validity | No |
| `/api/v1/analyzer` | Mode assertion (`data.mode`, `data.analyze_mode`) | No |
| `/api/v1/placeorder` | Single order | **Yes** |
| `/api/v1/cancelorder` | Single cancel by broker order id | **Yes** |
| `/api/v1/orderstatus` | One order (reads the whole order book server-side) | No |
| `/api/v1/orderbook` | Reconciliation | No |
| `/api/v1/tradebook` | Fills (primary evidence) | No |
| `/api/v1/positionbook` | Positions (primary evidence) | No |
| `/api/v1/funds` | Account snapshot | No |
| `/api/v1/quotes` | Last price / bid / ask | No |
| `/api/v1/history` | Candles (optional; schema **Unverified**) | No |
| WS `:8765`, actions `authenticate`, `subscribe`, `unsubscribe`, `subscribe_orders`, `ping` | Market-data and order-update **hints** | No |

**Explicitly denied:**

| Endpoint | Reason |
|---|---|
| `/api/v1/analyzer/toggle` | Flips the global Analyzer↔Live switch with the ordinary API key (M0 EX-3, Critical) |
| `/api/v1/closeposition` | Angel `close_all_positions` always reports success (F-ANG-02, Critical) |
| `/api/v1/cancelallorder` | Narrow status filter; SL cancel defect; failed read looks like "nothing open" (F-ANG-03/04) |
| `/api/v1/placesmartorder`, `basketorder`, `splitorder`, `optionsorder`, `optionsmultiorder` | Not needed; multi-order or position-delta semantics outside our FSM |
| `/api/v1/modifyorder` | Deferred: no modify in M2. Revisit with LIMIT orders |
| `/api/v1/placegttorder`, `modifygttorder`, `cancelgttorder`, `gttorderbook` | Resting broker-side triggers are out of scope (Section 8.7) |
| `/api/v1/strategy`, `telegram`, `whatsapp`, `slack`, `discord`, `sip`, `portfolio`, and all other `/api/v1/*` | Not needed |
| Every non-`/api/v1` path (`/mcp*`, `/agent*`, `/strategy/webhook/*`, `/chartink/*`, `/flow*`, UI routes) | Not needed on the API listener. The UI is only on the owner listener |

Other proxy duties:

- **Rate cap:** ≤ 2 write requests per second and ≤ 10 total per second (proposed). This is a backstop below OpenAlgo's `ORDER_RATE_LIMIT` of 10/s.
- **Denied marker:** every proxy-originated denial or error carries header `X-NSE-Gateway: proxy-denied` (or `proxy-error`), so the adapter can tell proxy refusals (definitely not sent) from OpenAlgo responses.
- **Logging:** access log of path, status and latency only. **No bodies.**

The proxy implementation (nginx, or a small proxy we own) is decision D5.

### 6.6 Analyzer Mode threat model

OpenAlgo's Analyzer/Live mode is **one global, mutable flag** (`database/settings_db.py`, `analyze_mode`). It is read on every order (`services/place_order_service.py` L167) and cached in-process for up to 1 h, with the cache invalidated on toggle. The book reads depend on it too: in Analyzer Mode, `orderbook`, `tradebook` and `positionbook` are served from the sandbox (`services/orderbook_service.py` L125–140).

**What a mode change does:**

| Change | Effect | Most relevant phase |
|---|---|---|
| Analyzer → Live | Orders our service believes are paper go to the **real Angel account** | M2.5 and M2.6 (expected mode = Analyzer) |
| Live → Analyzer | Exits go to the sandbox and report success while **real positions stay open**. Books then show sandbox data | Any future live phase |

**Ways the mode can change** (callers of `set_analyze_mode` / `apply_analyze_mode` at `1f25584`, excluding tests):

| # | Path | Auth | Confidence |
|---|---|---|---|
| T1 | REST `POST /api/v1/analyzer/toggle` (also used by OpenAlgo's MCP `analyzer_toggle`) | API key | Confirmed |
| T2 | UI `POST /auth/analyzer-toggle` (React SPA button) | Web session + broker logged in | Confirmed (`blueprints/auth.py` L1301) |
| T3 | UI `POST /settings/analyze-mode/<int:mode>` | Web session | Confirmed (`blueprints/settings.py` L27) |
| T4 | Telegram bot command | Bot link | Confirmed (`services/telegram_bot_service.py` L90–92, L2788–2803) |
| T5 | Direct edit of `openalgo.db` or `docker exec` into the container | Host / Docker access | Design (takes effect after cache expiry or restart) |
| T6 | **Fresh or reset OpenAlgo database: the default is Live** (`Settings(analyze_mode=False)`, "Default to Live Mode") | — | Confirmed (`database/settings_db.py`) |
| T7 | Other callers not found by the search above | — | **Unverified** completeness; re-check on every SHA change |

**Deployment controls that prevent accidental changes:**

| # | Control | Covers |
|---|---|---|
| C1 | T1 denied at the API listener | T1 (hard network control) |
| C2 | The owner UI listener **also denies** `POST /auth/analyzer-toggle`, `POST /settings/analyze-mode/*`, and, as a backstop, any POST whose path contains `analyz`. `GET /auth/analyzer-mode` (display) stays allowed | T2, T3 |
| C3 | Owner UI listener **off by default**. It is started only for the daily broker login or maintenance, then stopped. Our service **blocks new entries while it is open**. This needs our own proxy to report listener state (D5); with nginx it is an owner procedure only | T2, T3, mistakes in the UI generally |
| C4 | Telegram, WhatsApp, Slack and Discord bots unconfigured, and their API paths denied. Startup checklist confirms no bot token in OpenAlgo's `.env` | T4 |
| C5 | Docker and volume access restricted (Section 6.3) | T5 |
| C6 | **Deliberate mode-change procedure** is the only sanctioned path: stop our service → verify flat via operator attestation (Section 8.6) → enable a separate maintenance proxy profile → change mode → restore the normal profile → restart our service configured with the matching expected mode | All |
| C7 | **First-boot rule for M2.5:** OpenAlgo is first started with no broker login, the mode is set to Analyzer by the C6 procedure, and the mode is confirmed **before** Angel is ever logged in. After any DB reset or restore, repeat this before login | T6 |
| C8 | Our service's expected mode is fixed at deployment (`GATEWAY_PAPER` ⇒ `analyze`). There is no runtime setter. Our executor refuses a `LIVE` environment in M2. This governs **our configuration only**. It does not control OpenAlgo's global flag, so on its own it does not prevent a real order if that flag changes (see below) | Configuration drift |
| C9 | Optional funding guard during paper phases: keep the live account's free cash low, so an accidental live order is likely RMS-rejected (D16). It limits damage but **does not prevent** small MIS orders | Analyzer → Live impact |

**Detection (our service):**

- **Pre-write check:** `analyzer` status immediately before every `placeorder` and `cancelorder`.
- **Post-write check:** `analyzer` status immediately after every write. If the post-check differs from the expected mode, a mode safety incident starts (below) and the order becomes **UNKNOWN**, whatever the placement response said. This check runs **after** the order may already have reached Angel. It detects; it does **not** prevent, and it does not eliminate the race.
- **Continuous poll:** every 5 s while any order is non-terminal or any position is open, and every 30 s otherwise. A mismatch, or a failure to establish the mode, starts a mode safety incident.
- **Reconciliation:** after a switch, books come from a different source (sandbox vs live), which may produce missing controls (`CONTROLS_MISSING`) and a halt. This is not guaranteed.

**Residual risk, stated plainly.** The pre- and post-checks **narrow but do not remove** the race.

- The status read and the order are separate HTTP requests, so a change between our check and OpenAlgo's read at L167 is not visible to the pre-check.
- A change and a change back between two polls is not visible at all.
- An order sent in the wrong mode may already be at Angel before we notice. After the fact, reconciliation is the only detector, and it depends on read quality (Section 8.6).

With OpenAlgo's global mutable flag, our design can only make a mode change **unlikely (C1–C8) and visible afterwards**, not impossible. The probability rests on C1–C3 and the owner following C6. A complete fix would need a gateway instance that cannot change mode, which would be an upstream change. That is out of scope; Q16.

**Intended operating mode versus technical guarantee.**

- **Intended mode:** M2.5 and M2.6 are intended to operate **exclusively in Analyzer Mode**. Live orders are out of their scope.
- **Technical guarantee:** **none.** The current architecture does **not** guarantee that a real Angel One order cannot be placed. Analyzer Mode prices from the logged-in Angel session (M0 audit AN-1), so a live broker session exists throughout. If the global flag changes during the submission race, an order our service sends as paper can reach the real account.
- None of these technically prevents a real order: our `LIVE` refusal (C8), the pre- and post-write checks, polling and the paper baseline (D21). C1–C7 make a change less likely. C9 may limit its size.
- **If absolute technical prevention of live orders is a requirement,** the current OpenAlgo architecture has **not demonstrated** that guarantee, and M2.5 cannot claim to satisfy it. Whether to accept this residual risk for M2.5/M2.6, or to require demonstrated isolation first, is owner decision **D23** (unresolved). This design proposes no isolation mechanism beyond C1–C9, and none has been implemented or tested.

**Mode safety incident (critical; fail closed).**

*Triggers:*

- any pre-write, post-write or poll check that returns a mode other than the expected one;
- any mode check that errors, times out, returns an unparseable reply or cannot be made;
- any other evidence of an unexpected mode change, for example sandbox rows appearing where live rows are expected, or the reverse.

*Behaviour:*

1. **Halt.** The kill switch engages persistently. No automatic path sends any placement or cancel: strategy entries and exits, the protective flatten (Sections 8.4 and 8.7), reconciler cancels and cancel retries all stop.
2. **Preserve ambiguity.** Any order whose placement or cancel attempt is not bracketed by two matching mode checks becomes or stays **UNKNOWN**. "Bracketed" means a matching check with a lower `jseq` before the attempt, and another with a higher `jseq` after it. Every pre-write, post-write and poll check is recorded in `gateway_observations` for this purpose (Section 9 canonical time). Nothing is resolved automatically, and slots stay held.
3. **Reconcile with available evidence.** Gateway observations, attempts and classified book reads are collected (Section 8.6). The books follow the *current* flag: sandbox in Analyzer Mode, the real account in Live mode. Neither alone shows where a given order went. **The authoritative check of real exposure is the operator's direct inspection of the Angel One app or web.**
4. **Authenticated operator intervention** (Section 8.9) is required to:
   - establish the current mode through the owner UI (read-only);
   - record what the Angel account shows, as an attestation;
   - resolve every UNKNOWN order;
   - handle any real exposure **directly in Angel One's own app**, not through this system, whose writes depend on the flag in question. This is a recorded exception to D8, made only while the bot is halted;
   - record the incident;
   - reset the kill switch, then restart through C6.
5. **Review.** The incident stays open in `kill_switch_events` and `operator_actions` until the operator closes it. Resuming requires the owner's review (D23).

---

## 7. API operation mapping

All requests are `POST` with a JSON body containing `apikey`. Envelope: `{"status": "success"|"error", ...}`.
**Field-level details for Angel One are taken from the pinned source.** File references are relative to the OpenAlgo root.

| Our operation | OpenAlgo endpoint | Request fields we send | Response fields we use | Interpretation | Confidence |
|---|---|---|---|---|---|
| `health_check` | `ping` | `apikey` | `status` | Up + key valid. Does **not** prove the Angel session is valid | Shape: Unverified |
| `get_gateway_mode` | `analyzer` | `apikey` | `data.mode` (`"analyze"`/`"live"`), `data.analyze_mode` | Must equal the deployment's expected mode | Confirmed (`services/analyzer_service.py` L178–189) |
| `submit_order` | `placeorder` | `strategy` (constant tag, D7), `exchange`=`NSE`, `symbol` (OpenAlgo symbol), `action` `BUY`/`SELL`, `quantity`, `pricetype`=`MARKET`, `product`=`MIS`, `price`=0, `trigger_price`=0, `disclosed_quantity`=0 | `status`, `orderid` | Section 8.2 table | Schema Confirmed (`restx_api/schemas.py` L22–46); status codes Confirmed (`services/place_order_service.py`) |
| `cancel_order` | `cancelorder` | `strategy`, `orderid` | `status`, `orderid` | 200 = cancel **requested**. Anything else = cancel outcome unknown | Confirmed (`broker/angel/api/order_api.py` L465–515; `services/cancel_order_service.py`) |
| `get_order_report` | `orderstatus` | `strategy`, `orderid` | `data.order_status`, `data.price`, `data.quantity` | 404 "not found" is **not** proof of non-existence | Confirmed (`services/orderstatus_service.py` L60–200) |
| `read_order_book` | `orderbook` | `apikey` | `data.orders[]`: `orderid`, `symbol`, `exchange`, `action`, `quantity`, `price` (avg or limit, 2 dp), `trigger_price`, `pricetype`, `product`, `order_status` (raw Angel `status`), `timestamp` (Angel `updatetime`) | **No** filled qty, **no** `ordertag`, **no** order-creation time | Confirmed (`broker/angel/mapping/order_data.py::transform_order_data`) |
| `read_trade_book` | `tradebook` | `apikey` | `data[]`: `orderid`, `symbol`, `exchange`, `product`, `action`, `quantity`, `average_price` (Angel `fillprice`), `trade_value`, `timestamp` (`filltime`) | Source of fills. **No trade id** | Confirmed (`transform_tradebook_data`) |
| `read_position_book` | `positionbook` | `apikey` | `data[]`: `symbol`, `exchange`, `product`, `quantity` (Angel `netqty`), `average_price`, `ltp`, `pnl` | Primary evidence for the net quantity of each **returned** row. Absence of a row is not inferred (Section 8.6) | Confirmed (`transform_positions_data`) |
| `read_funds` | `funds` | `apikey` | `data.availablecash`, `collateral`, `m2mrealized`, `m2munrealized`, `utiliseddebits` (strings, 2 dp) | Cash constraint only, never account equity (Section 8.8; D18). `{}` or zeros may be returned as `success` (F-M21-10) | Fields Confirmed (`broker/angel/api/funds.py`) |
| `get_last_tick` | `quotes` | `symbol`, `exchange` | `data.ltp`, `bid`, `ask`, `volume`, OHLC | **No exchange timestamp** (F-M21-04) | Confirmed (`broker/angel/api/data.py` L274–285) |
| `get_candles` | `history` | `symbol`, `exchange`, interval, dates | candles | Optional in M2 | Schema **Unverified** |
| order-update hint | WS `subscribe_orders` | `authenticate` with key | `orderid`, `order_status`, `filled_quantity`, `pending_quantity`, `average_price`, `rejection_reason` | **Hint only**: best-effort relay, no replay after reconnect. Triggers an early book read | Confirmed (`broker/angel/streaming/angel_order_adapter.py` L90–127; `websocket_proxy/server.py` L1864–1890) |

**Type handling:**

- OpenAlgo schemas use `Float` for `quantity` and prices, and book formatting rounds prices to 2 dp (F-M21-06).
- The adapter sends integers for quantity and decimal strings converted exactly. It parses numbers into `Decimal` via `str()`, never through binary-float arithmetic.
- It rejects non-integral quantities and compares prices to the instrument tick size.

**Symbol mapping:** `Instrument` maps to the OpenAlgo `symbol` + `exchange` pair. The NSE equity symbol format (for example `SBIN` vs `SBIN-EQ`) is **Unverified** and must be confirmed against the master contract in M2.5 (Q2).

**Product and pricetype codes** (M1 `PROVISIONAL_CODE_MAP`) are confirmed against the schema: `MIS`/`CNC`, `MARKET`/`LIMIT`/`SL`/`SL-M`, `BUY`/`SELL`, exchange `NSE`. **M2 uses only `MIS` + `MARKET`.**

---

## 8. Order lifecycle and reconciliation design

### 8.1 Invariants

1. **At most one in-flight order per instrument**, enforced explicitly (Section 8.1.1). It is **not** a consequence of `max_open_positions = 1`, which limits how many instruments carry exposure, not how many orders exist for one instrument.
2. **No write without a committed journal entry first** (write-ahead).
3. **One placement attempt per `order_id`, ever.** Enforced three times: `UNIQUE(order_id)` on `placement_attempts` (Section 9), single-use `request_id`, and no retry method. Cancel attempts are recorded separately and cannot create a second placement.
4. **No new entry while** any order is UNKNOWN, any position is unreconciled, the kill switch is engaged, or the state is not `RECONCILED`.
5. **An OpenAlgo "success" is never a fill.** `orderid` means Angel accepted the request. Fills come only from trade-book observations, or from an operator resolution with evidence (Section 8.4).
6. **Manual trading on the account** (Angel app or web) during bot sessions is prohibited. Any foreign order or position **observed** in a broker book halts the bot (D8). Its absence is never inferred (Section 8.6).

#### 8.1.1 Enforcing one in-flight order per instrument

**Definition.** An order is *in flight* from the moment it is created until **all** of these hold:

- it is in a terminal state (FILLED, REJECTED, CANCELLED, EXPIRED);
- its fill quantity is `VERIFIED` (Section 8.4);
- the position for the instrument has been reconciled after that.

UNKNOWN and CANCEL_PENDING orders are always in flight.

**What M1 provides, and why it is not enough.**

- M1's risk engine rejects an order when `RiskContext.active_order_instruments` already contains the instrument (`duplicate_order` check), and it rejects entries into an exposed instrument (`open_positions` check).
- These are checks on a **snapshot** assembled before `evaluate`. They are kept as defence in depth.
- They do not stop two concurrent evaluations from both passing. They are not persistent across restarts. They do not cover writes that do not pass through `evaluate`: operator flatten, reconciler cancels.

**Required protections** (design for M2.2 and M2.4):

| # | Protection | Detail |
|---|---|---|
| P1 | **Single order-command loop** | Every order-affecting command goes into one queue, processed by one thread: strategy signals, operator exits, kill-switch flatten, reconciler cancels and authenticated operator commands (Section 8.9). The adapter's write methods (`submit_order`, `cancel_order`) assert they run on that thread and raise otherwise. Reads may run on other threads, but their journal records (`BookRead` sequences, Section 5) are written only by the single journal writer (P3) |
| P2 | **Durable instrument slot** | Table `instrument_slots` (canonical definition in Section 9). The slot is inserted in the same `BEGIN IMMEDIATE` transaction as the write-ahead rows, **before** any network I/O. A primary-key conflict means the order is refused locally (never sent). The slot is deleted only in the transaction that records the in-flight conditions above as met. An UNKNOWN order keeps its slot until operator resolution |
| P3 | **Single process** | An exclusive `flock` on a lock file beside the journal, held for the process lifetime. A second instance refuses to start. All journal writes use one connection |
| P4 | **Exits and flatten use the same slot** | A cancel belongs to the order that holds the slot, so it needs no new slot. An exit is a new order: it can be created only after the previous order on that instrument has released the slot. Flatten therefore goes cancel → confirmed terminal → slot released → exit order acquires the slot. There is no bypass for the kill switch |
| P5 | **Restart** | Slots are durable and stay held across a crash. Crash recovery (Section 9) decides each order's state; an interrupted placement becomes UNKNOWN |

**Required tests** (M2.2 for P2/P3/P5, M2.4 for P1/P4):

- Two threads submit entries for the same instrument at the same time: exactly one placement attempt; the other is refused locally; no adapter call.
- A write method called off the command-loop thread raises.
- An entry while the previous order is UNKNOWN, CANCEL_PENDING or PARTIALLY_FILLED is refused by the slot even when the risk snapshot is stale (risk check bypassed in the test).
- An exit and a flatten requested while an entry is partially filled: cancel first, then the exit only after the slot is released.
- Crash after slot acquisition but before send: restart shows UNKNOWN with the slot held.
- A second process start is refused.
- Randomised interleaving test of signals, flatten and reconciler events: an invariant checker asserts at most one in-flight order per instrument at every step.

### 8.2 Placement response classification

| Observation | Classification | Order state | Confidence |
|---|---|---|---|
| HTTP 200, `status=="success"`, non-empty `orderid` matching `^[A-Za-z0-9]+$` | ACCEPTED | ACKNOWLEDGED, broker id bound | Confirmed |
| HTTP 200 with any other body (missing or empty `orderid`, unexpected keys, Action Center "queued" shape) | AMBIGUOUS | **UNKNOWN** + halt | Confirmed (conservative) |
| HTTP 400 with OpenAlgo error envelope (schema / `validate_order_data` failure, before any broker call) | REJECTED_BEFORE_SEND | REJECTED | Confirmed (`place_order_service.py` validation precedes send) |
| HTTP 403 "Invalid openalgo apikey" | REJECTED_BEFORE_SEND | REJECTED + **halt** (credential problem) | Confirmed |
| Proxy denial (`X-NSE-Gateway: proxy-denied`) | REJECTED_BEFORE_SEND | REJECTED + **halt** (design bug) | Design |
| HTTP 429 | AMBIGUOUS **until verified** | UNKNOWN | `BrokerBusyError` is raised before send (Confirmed), but flask-limiter and other 429 sources are not distinguishable by body. Reclassify only after M2.5 tests (Q9) |
| HTTP 500 | AMBIGUOUS | UNKNOWN | **500 covers both** an explicit Angel rejection (`order_api.py` L252–254) **and** an internal exception that may come after send (F-M21-05). If it was a real rejection, the order book may show a `rejected` row. That row is a candidate for the operator, not an automatic resolution (Section 8.3) |
| HTTP 502 / "unanswered" message | AMBIGUOUS | UNKNOWN | Confirmed (F-ANG-01: OpenAlgo drops its `ordertag`) |
| Timeout, connection reset or refused, non-JSON, truncated JSON | AMBIGUOUS | UNKNOWN | Design |

UNKNOWN always: marks positions UNRECONCILED, blocks all new orders (M1 behaviour), schedules the reconciler's evidence collection, and **never** retries. It is left only by an authenticated operator decision (Sections 8.3 and 8.9).

### 8.3 Resolving UNKNOWN orders

**Initial policy: operator-only resolution.** The reconciler **never** resolves an UNKNOWN order by itself, whatever it finds. It collects evidence and lists candidate broker orders; an authenticated operator decides (Section 8.9). **The number of candidates (zero, one or many) never triggers a state transition.** A single candidate is presented to the operator exactly like several. This applies to every source of UNKNOWN: an ambiguous placement response, a post-write mode mismatch (Section 6.6) and crash recovery.

Once an order is bound to a broker order id, later status and fill updates *by that id* are automatic (Section 8.4). The broker order id is a unique key; the attributes below are not.

**Why attribute matching alone is not a safe basis for automatic resolution:**

1. **No client order reference (F-M21-02).**
   - OpenAlgo generates Angel's `ordertag` internally (`oa` + 16 hex, `order_api.py` L193), but it drops the tag from the 502 "unanswered" response and from the REST order book (`transform_order_data`).
   - Our `strategy` field is not forwarded to Angel.
   - So no field we can read links a broker order to our `order_id`.
2. **Attributes are not unique.** `symbol`, `exchange`, `action`, `quantity`, `product` and `pricetype` can be shared by:
   - our own earlier order on the same instrument (same size, same day);
   - a manual order, despite D8;
   - an order sent in the other mode during a mode change (Section 6.6);
   - a broker-generated order, for example an RMS or auto square-off.

   The one-in-flight rule (Section 8.1.1) reduces ambiguity for *our* orders only. It says nothing about orders we did not place.
3. **Broker order timestamps are weak evidence.**
   - The only time field in the REST order book is `timestamp`, which is Angel's `updatetime`. It is the **last update** time, not the creation time; it changes on fill, cancel or modify.
   - Any other Angel time fields are dropped by `transform_order_data`.
   - The format, timezone and precision of `updatetime` (a string; IST and one-second resolution assumed) are **Unverified** (Q5).
   - It comes from the broker's clock; our `placement_attempts.started_utc_us` comes from the host clock, with unknown skew (Q11).
   - So a time window can neither prove that a row was created after our send, nor separate two orders sent seconds apart.
   - The trade book `timestamp` (`filltime`) has the same limitations.
4. **Absence cannot be proven in-band** (Section 8.6). "No candidate" may mean "never placed", "not visible yet" (Q6) or "read failed but looked empty" (F-M21-01).

**Procedure:**

1. UNKNOWN blocks all new orders (M1). The order keeps its instrument slot (Section 8.1.1), positions are marked UNRECONCILED, and the operator is alerted.
2. The reconciler builds an **evidence pack** on a schedule (proposed: 2 s, 5 s, 10 s, then every 15 s) and on any order-update hint, recording the class of every read used (Section 8.6). The pack contains:
   - the `placement_attempts` row: payload digest, `started_utc_us`, `completed_utc_us`, HTTP status, classification, redacted body;
   - pre- and post-write mode checks;
   - every order-book row for the instrument today, with candidates flagged by attribute match;
   - trade-book rows and the position-book row for the instrument;
   - read-quality flags.
3. The operator checks the Angel One app or web order history out-of-band. Whether Angel's own UI shows the `ordertag` is **Unverified** (Q17); if it does, it is the strongest available evidence. The operator then chooses one of:
   - **bind** to broker order id X: the order moves to the observed state, and fills follow from the trade book;
   - **not placed**: the order moves to REJECTED with evidence. Only allowed if the Angel UI shows no matching order **and** no position change for the instrument, and no broker book read contradicts this. An empty broker book is not evidence here;
   - **unresolvable**: the bot stays `HALTED_NEEDS_OPERATOR`, and the position is handled manually.
4. The decision arrives only as an authenticated operator command (Section 8.9). In one transaction, the service:
   - writes the `operator_actions` row;
   - calls M1 `resolve_unknown` with the mandatory evidence text;
   - writes the `order_events` row with `via_reconciliation = 1` and `operator_action_id` referencing that action.

   A free-text name is never accepted as identity.
5. Fills, the position check and the slot release then follow Sections 8.4 and 8.1.1.

**Future automation** is not part of M2 and needs owner approval (D9). Preconditions would include:

- a real client reference visible through the gateway (for example `ordertag` exposed upstream);
- measured order-book visibility latency (Q6);
- read evidence that can establish completeness (Section 8.6, Q19).

### 8.4 Status mapping and partial fills

**What the trade book gives us (F-M21-03).** Per row: `orderid`, `symbol`, `exchange`, `product`, `action`, `quantity`, `average_price` (Angel `fillprice`, rounded to 2 dp), `trade_value`, `timestamp` (`filltime`). There is **no trade id**. For one order, the rows are an **unordered multiset**: two genuine fills with the same quantity, price and second look exactly like one row duplicated.

**What we do not do.** We do not invent identities for individual broker trades. We do not hash rows into "trade ids". We do not deduplicate identical rows on the assumption that they are duplicates; that would silently under-count genuine fills.

**What we record instead.**

- **Observations:** each trade-book read with `endpoint_ok` stores, per in-flight order, the full row multiset and its digest (`trade_observations`, Section 9). These are raw evidence.
- **Cumulative increments:** our domain fill is an *observed increase in the order's cumulative filled quantity*, from `a` to `b`. It is applied as one M1 `OrderFill` with `quantity = b − a`.
  - Its key `fill_id = "INC-{order_id}-{b}"` names **the increment, not a broker trade**. One increment may combine several broker trades, and the key says nothing about how many there were.
  - Replaying the same observation produces the same key, so M1's duplicate-fill rule makes it idempotent.
  - Per-trade charges cannot be attributed. Charges are estimated per order (unchanged M1 limitation).
- **Increment price:** `(Σ qty·price over the new multiset − Σ qty·price over the previously accepted multiset) / (b − a)`. It uses Decimal parsing of the row `average_price` strings, not `trade_value`, which is rounded.

**Acceptance rules.** An increment is applied only if **all** of these hold:

1. The trade-book read is `CONTROLS_PRESENT` for this order: every row previously accepted for it is present (Section 8.6).
2. **Monotonic:** the previously accepted multiset is contained in the new one, i.e. rows were only added. Comparison is order-independent, using the full row tuple.
3. **Bounded:** new total ≤ order quantity.
4. **Corroborated:** a `CONTROLS_PRESENT` position-book read containing the instrument's row, in the same reconciliation cycle, shows the net quantity for the instrument equal to the tracker's quantity plus the increment, signed by side. This is a **necessary consistency check, not proof**: both responses may be incomplete in the same way (see "Fill-quantity verification" below).
5. The order is not already terminal and settled.

**Handling of anomalies:**

| Case | How it shows up | Handling |
|---|---|---|
| Reordered rows | Same multiset, different order | No effect (order-independent comparison) |
| Duplicate-looking rows | Identical tuples | Accepted **only** if rules 3 and 4 hold. If the total exceeds the order quantity, or the position book disagrees, **halt**. Never silently deduplicated |
| Incomplete / lagging read | Previously accepted rows missing, or total lower than accepted | Not applied; the accepted total is never decreased. Re-read. **Halt** if it persists for 3 consecutive reads or 60 s (proposed) |
| Changed rows | An accepted row's quantity, price, time, side or product differs (old tuple gone, new tuple present) | **Halt immediately.** A correction and corrupt data cannot be told apart |
| Position book lags the trade book | Rule 4 fails while rules 1–3 hold | Hold the increment as pending, re-read. **Halt** after 30 s (proposed) |
| `complete` status but total < quantity | Order book vs trade book | Wait and re-read. **Halt** after 60 s (proposed) |
| Rows for an `orderid` not bound to one of our orders | Foreign activity, or a candidate for an UNKNOWN order (Section 8.3) | **Halt** until an operator decides (D8) |
| New rows for a terminal, settled order | Late fill | **Halt** (M1 already raises on fills to terminal orders) |

**Halt means:** `HALTED_NEEDS_OPERATOR`; no new orders; the instrument slot stays held; positions are UNRECONCILED; the evidence pack (observations, position reads, order-book rows) is attached. The operator resolves the case by comparing with Angel's own trade history. Any manual correction is an authenticated operator action (Section 8.9).

**Fill-quantity verification: trade and position books may both be incomplete.** Accepted increments give an *observed* fill quantity. No response can be shown to be complete (Section 8.6), so the trade book and the position book can **both omit the same new activity**: a fill not yet reflected, or a row dropped in transformation. Their agreement is then consistent but wrong. **Agreement between two possibly incomplete responses is never treated as proof of the actual broker position.**

Each order carries a `fill_verification` value (Section 9):

| Value | When | Meaning |
|---|---|---|
| `PROVISIONAL` | Order is non-terminal (ACKNOWLEDGED, PARTIALLY_FILLED, CANCEL_PENDING) or UNKNOWN | More fills may exist or arrive. For a BUY, the observed quantity is a lower bound |
| `VERIFIED` | One of: **(a)** the order-book status for the bound broker order id is `complete`, and the accepted trade-book total equals the order quantity, so the order's own status independently states that the whole quantity filled; **(b)** status `rejected` with no trade rows (a rejected order has zero fills by definition); **(c)** an authenticated operator action records the filled quantity from Angel's own order or trade history (Section 8.9) | Fill quantity established for this order |
| `UNVERIFIED` | Terminal, but none of (a)–(c) applies. In particular any `cancelled` order, with or without trade rows: the order book has no filled-quantity field, so a cancelled order's fill quantity cannot be confirmed in-band. Also EXPIRED, and `rejected` with trade rows (which also halts, Section 8.4 anomalies) | Requires operator evidence |

An instrument's **position status** is `VERIFIED` only when every order on it today is `VERIFIED` **and** a `CONTROLS_PRESENT` position-book read shows its row equal to the tracker. Otherwise it is `PROVISIONAL` (some order is non-terminal) or `UNVERIFIED`. An `UNVERIFIED` instrument marks positions UNRECONCILED (M1), which blocks every risk-checked order.

**Provable lower bound of the long position:** the quantity from `VERIFIED` orders, plus the observed fills of any non-verified BUY (unseen fills can only add to the long), minus the **full** quantity of any non-verified SELL (assume it filled completely). It is capped at the quantity in the latest `CONTROLS_PRESENT` position-book row, if one exists. Selling no more than this cannot create a short position, but it may leave a residual that only the operator can confirm.

**Safe behaviour when fill quantity or position cannot be established:**

| Action | Instrument `PROVISIONAL` | Instrument `UNVERIFIED` |
|---|---|---|
| New entries (any instrument) | Blocked (slot, Section 8.1.1) | Blocked until an authenticated operator action verifies the quantity |
| Strategy exits | Not possible until the working order is terminal (slot). A cancel may be sent | Blocked (positions UNRECONCILED) |
| Synthetic-stop trigger or stale-feed watchdog | Cancel the working order, then the protective flatten path | Protective flatten, selling **at most the provable lower bound** |
| Flatten reported complete | No | Only with an operator attestation (Section 8.6) |
| How the state is left | The order becomes terminal, then `VERIFIED` or `UNVERIFIED` | Authenticated operator action recording the quantity (Section 8.9) |

**Order status mapping** (raw Angel `status` strings, lowercased). The string list comes from general knowledge of Angel and is **Unverified** until M2.5:

| Raw status | Our state |
|---|---|
| `complete` | FILLED **only if** trade-book total equals quantity. Otherwise wait and re-read; halt after a timeout |
| `rejected` | REJECTED (zero fills required) |
| `cancelled` | CANCELLED, with the observed fills from the trade book (can be partial). Fill quantity `UNVERIFIED` until an authenticated operator action records it (see "Fill-quantity verification" above) |
| `open`, `open pending`, `trigger pending`, `validation pending`, `put order req received`, `modify pending`, `modified`, `after market order req received` | ACKNOWLEDGED, or PARTIALLY_FILLED if the trade-book total is > 0 |
| `cancel pending` | CANCEL_PENDING |
| anything else | treat as UNKNOWN-equivalent: halt, record `raw_status` |

EXPIRED cannot be told apart from `cancelled` (F-ANG-06). End-of-day non-fills are recorded as CANCELLED with reason "broker cancelled / expired (indistinguishable)".

**Positions:** after each fill delta, `PositionTracker` is compared with the position book (`symbol`, `product=MIS`, `quantity`). M1 compares quantity only.

### 8.5 Reconciliation (periodic and at startup)

| Check | Pass condition | On failure |
|---|---|---|
| Orders | Every bound non-terminal order appears, by broker order id, in a `CONTROLS_PRESENT` order-book read. A returned row not bound to one of our orders is either a candidate for an UNKNOWN order (Section 8.3) or foreign | Bound order missing → `CONTROLS_MISSING` (Section 8.6). Unbound row observed → HALT until an operator decides (D8). Absence of foreign orders is **not** checked here, because it cannot be inferred (Section 8.6). UNKNOWN orders are never matched automatically |
| Fills | Journaled filled qty == accepted trade-book total per order; each terminal order is `VERIFIED` | Increments only under Section 8.4. An `UNVERIFIED` order → positions UNRECONCILED; operator evidence required (Section 8.4) |
| Positions | For each instrument we hold or traded today, its row is present and its `quantity` equals the tracker. Agreement is consistency, not proof; position status follows Section 8.4. Any other **returned** non-zero row is foreign | Mismatch or missing row → `mark_unreconciled`, all orders blocked, operator. Foreign row → HALT (D8). Absence of other positions is not inferred |
| Gateway mode | Equals expected | Kill switch |
| Read quality | Each of the three reads is `CONTROLS_PRESENT`, or `EMPTY` and covered by a valid attestation | Do not reconcile; stay in current state (fail closed) |

### 8.6 Broker read classification and absence evidence (mitigation for F-M21-01)

**The problem.** Angel reports errors with a boolean `status: false`, as OpenAlgo's own placement code assumes (`order_api.py` L252). The book services only test `status == "error"` (`services/orderbook_service.py` L151; `positionbook_service.py` L126; `tradebook_service.py` L115). The order-book and position mappers turn `data: null` into an empty list (`order_data.py::map_order_data`). So **an Angel-side failure can surface as `success` with no rows**, indistinguishable in-band from a genuinely empty book. Funds has the same property (F-M21-10, Section 8.8).

**Our journal is not independent evidence.** The journal records only what *we* did. It cannot see:

- manual orders (D8);
- orders sent in the wrong mode (Section 6.6);
- broker-generated orders;
- positions carried over from a previous session.

An empty broker response is **never** accepted as evidence of no broker activity on the grounds that the journal also expects zero records. Agreement between an empty read and our own expectation proves nothing.

**Three separate properties of a book read.** They are assessed independently and never conflated:

| Property | What establishes it | What it does **not** establish |
|---|---|---|
| **(1) Endpoint success** | HTTP 200, `status=="success"`, the exact expected shape, and a passing mode check within 5 s | That the broker call behind it succeeded. F-M21-01 shows that a broker failure can produce a successful empty response |
| **(2) Positive-control presence** | The response contains specific records we know independently must exist, and does **not** contradict them: a broker order id we have bound (order book); every trade row previously accepted for one of our orders (trade book); the row for an instrument we traded today (position book, Q18) | That the response contains **every** relevant record. It proves only that the endpoint returned *those* records with real broker data |
| **(3) Dataset completeness** | **Nothing available at `1f25584`.** There is no record count, total, sequence number or pagination indicator in any book response. `transform_order_data` silently skips malformed rows (`broker/angel/mapping/order_data.py` L131, "Skipping this item"). No documented API guarantee of completeness was found (Q19) | — |

**Read classes** (order book, trade book, position book; an `orderstatus` 404 is treated like an empty read):

| Class | Condition | May be used for | May **not** be used for |
|---|---|---|---|
| `ERROR` | (1) fails | Nothing | Anything |
| `EMPTY` | (1) holds, zero rows | Nothing on its own (see the evidence table and fail-closed rules below) | Any conclusion about the absence of orders, trades or positions |
| `CONTROLS_MISSING` | (1) holds, rows present, but one or more positive controls absent or contradicted | Nothing. Treated as `ERROR`. Halt after 3 consecutive reads (proposed) | Anything |
| `CONTROLS_PRESENT` | (1) and (2) hold | (a) The state of the control records themselves, by broker order id. (b) The presence and content of any other returned row. A foreign row is a real observation and halts the bot (D8). (c) Fill increments for our orders under Section 8.4 | **Absence of anything not returned:** no foreign orders, no foreign positions, no unseen trades. Completeness (3) is **never** assumed |
| `COMPLETE` | (1), (2) and (3) | — | **Not assignable in M2**, because no evidence for (3) exists. Reserved in case Q19 finds a defensible guarantee and the owner approves it |

**No controls yet.** When a book has no positive controls yet, for example before our first bound order of the day, property (2) cannot be tested. A non-empty response is then recorded as `CONTROLS_MISSING`. Its rows may still be shown as **observations**: a foreign row seen there is real and halts the bot. Nothing else is concluded from it.

**Absence of activity** (no foreign orders, no unseen trades, no positions, flat account) **is never inferred from a broker book.** Wherever a decision needs absence, the only accepted evidence in M2 is an **operator attestation** (E3 below) combined with broker-session liveness (E2). Without it, the state is recorded as **unverified** and the system fails closed.

**Evidence available for empty reads and absence questions:**

| # | Evidence | Independent of the failure mode? | Accepted in M2? |
|---|---|---|---|
| E1 | Positive control in the same response | Yes, but impossible for an empty response, and does not prove completeness | — |
| E2 | Broker-session liveness: a trusted `funds` read (Section 8.8) within 5 s | Partly. Same session and token, different endpoint. Shows the session worked, not that *this* call did, nor that it was complete | **Necessary, not sufficient** |
| E3 | **Operator attestation:** an authenticated operator (Section 8.9) checks the Angel One app or web (an independent channel; in Analyzer Mode, OpenAlgo's sandbox views, paper only, Section 8.8) and records the account state in scope ("no open orders", "no trades", "no positions", or "positions = …") with time and identity | Yes, as an independent full-account view at that moment | **Yes**, with E2 |
| E4 | Order-update WebSocket connected, with no messages | No. Silence is not evidence | No |
| E5 | A probe order to create a positive control | — | **Never** |

**Attestation lifetime.** An attestation:

- is valid for the current `trading_day` only (Asia/Kolkata date, Section 9);
- is **invalidated by our first write attempt** after it (placement or cancel): any attempt whose `started_jseq` exceeds the attestation's `recorded_jseq` (Section 9);
- is invalidated by any `ERROR` or `CONTROLS_MISSING` read, any observed foreign row, or any mode mismatch.

**Decisions that need absence, and how they are met:**

| Decision | Evidence required |
|---|---|
| Startup gate opens (Section 4.2) | A valid attestation covering open orders and positions, plus E2 |
| Start-of-day equity is captured "while flat" (Section 8.8) | A valid attestation covering positions and open orders, plus E2 |
| UNKNOWN order is "not placed" (Section 8.3) | Operator decision with Angel-UI evidence (this is an attestation) |
| Flatten complete for an instrument (Section 8.7) | Either **(a)** every order on that instrument today is `VERIFIED` (Section 8.4) **and** a `CONTROLS_PRESENT` position-book read shows **that instrument's own row** at quantity 0, or **(b)** an attestation. (a) is evidence about that record only. It says nothing about other instruments |
| Intraday new entries (no foreign activity elsewhere) | **Not provable in-band.** Owner decision D20, see below |

**Intraday foreign activity (D20, unresolved).** During the day, the system detects foreign activity only when it **appears** in a returned row. It cannot prove that there is none. The design does not choose between these options; owner decision D20:

- **(a) strict:** a fresh attestation before every entry;
- **(b)** attestation at session start, plus the D8 procedural prohibition, plus presence-based detection, with the residual risk explicitly accepted by the owner.

Until D20 is decided, M2.4 implements **(a)**, which fails closed.

**Fail closed when the required evidence is unavailable.** An `EMPTY`, `ERROR` or `CONTROLS_MISSING` read is never interpreted as "no orders", "no fills", "flat" or "never placed". Specifically:

- the startup gate stays closed (Section 4.2);
- an UNKNOWN order stays UNKNOWN;
- the accepted fill total is unchanged;
- flatten is **not** reported complete;
- new entries stay blocked;
- the condition is shown to the operator as **unverified**.

**Zero-quantity position rows.** Flatten verification by record depends on Angel keeping closed intraday positions as zero-quantity rows. OpenAlgo's `broker/angel/api/funds.py::_get_realised_unrealised_pnl` relies on this and cites a live-account observation (Partially confirmed; Q18). If the row is absent, flat for that instrument cannot be shown in-band, and E3 is required.

**Verification limit.** In Analyzer Mode the books are served from OpenAlgo's sandbox (Section 6.6), so **M2.5 cannot observe live Angel book behaviour** (F-M21-01, Q1, Q18). Verifying it needs a separately authorised, *read-only* live session. Proposal: a proxy profile with **no write paths at all**, used with the gateway in Live mode (D17).

### 8.7 Cancels, exits, flatten and stop-losses

- **Cancel:** in one transaction, journal `CANCEL_PENDING` and a `cancel_attempts` row (Section 9), then send one `cancelorder`.
  - A 200 response means the cancel was *requested*. The order is CANCELLED only when an order-book read shows the target id with status `cancelled`.
  - A non-200 or transport error leaves the cancel outcome unknown.
  - **A further attempt (at most 3 in total) needs retry evidence.** A `CONTROLS_PRESENT` read alone is **not** enough. The evidence must be all of:
    1. an **order-book** read (`book = 'orders'`) classified `CONTROLS_PRESENT`;
    2. containing a row with the **exact target `broker_order_id`**;
    3. whose raw status is in the provisional open-status list (`open`, `open pending`, `trigger pending`, `validation pending`, `put order req received`, `modify pending`, `modified`; Q4), and whose mapped status is ACKNOWLEDGED or PARTIALLY_FILLED. `cancel pending`, any terminal status and any unmapped status do **not** qualify;
    4. **started after** the previous attempt was recorded complete. The read must have been **requested** (write-ahead `requested_jseq` committed before the request was sent; Section 5) after the previous attempt's completion was recorded. Using canonical time (Section 9), its persisted `requested_jseq` must exceed the previous attempt's `completed_jseq`, **and** its `requested_utc_us` must exceed that attempt's `completed_utc_us`. The read must also have `outcome = 'RECEIVED'`, with `received_jseq > requested_jseq`.
       - Missing, malformed, out-of-range or contradictory values reject the evidence.
       - So does any sequence that was assigned retrospectively, reconstructed from timestamps, or allocated after the response arrived. The schema makes such sequences impossible to store (Section 9).
       - Broker timestamps are never used here;
    5. recorded as an `order_observations` row, created in the same transaction as that read's response record. The new `cancel_attempts` row references it (`retry_evidence_id`), and no other attempt has used it. The ordering proof is the referenced row's `read_id` → `book_reads.requested_jseq`, the original persisted request sequence. The database checks each element (Section 9).
  - **Missing target, ambiguous or non-open status, failed or non-`CONTROLS_PRESENT` read, invalid or incomparable timestamps or sequence values, or any missing evidence element:** no further cancel is sent. The bot goes to `HALTED_NEEDS_OPERATOR` and an authenticated operator decides (Section 8.9). The same applies after the third attempt.
  - A repeat cancel cannot create exposure. The evidence rule exists so that retries are deliberate and auditable.
- **Exit:** a MARKET SELL for `MIS`. The quantity is the position-book row quantity when the instrument's position status is `VERIFIED`; otherwise it is no more than the provable lower bound (Section 8.4). It is placed only after every working order on that instrument is confirmed CANCELLED or FILLED, so a later fill cannot over-sell. It goes through the same placement path and classification as an entry.
- **Flatten:** suspended for automatic paths during a mode safety incident (Section 6.6). Otherwise it is triggered by an authenticated operator (kill switch), or automatically as the **protective flatten** by the stale-feed watchdog or a synthetic-stop trigger (Section 8.4). For each instrument, the cancel-and-verify loop, then exit-and-verify (one slot at a time, Section 8.1.1), until the Section 8.6 flatten condition holds: every order on the instrument is `VERIFIED` and its own row shows quantity 0 in a `CONTROLS_PRESENT` read, or an operator attestation confirms flat. If any order is not `VERIFIED`, flatten sells at most the provable lower bound and needs an attestation to report complete. It reports success **per instrument**, only on verified zero. An empty position book never counts as flat. **`closeposition` and `cancelallorder` are never used.**
- **Stop-losses:** **no resting SL / SL-M orders at Angel and no GTT** until F-ANG-03 (`cancel_order` always `variety: NORMAL`, issue #2317) is fixed upstream, re-audited at a new pinned SHA and verified in a supervised test. Stops are **synthetic**: our service watches the price and sends a MARKET exit. Consequences the owner must accept (D10):
  - There is no stop protection while our process, data feed or OpenAlgo is down.
  - **Mitigations:**
    - a stale-feed watchdog: no fresh tick within `max_tick_age` while a position is open → flatten attempt + alert;
    - small position sizes;
    - Angel's MIS auto square-off as the last resort. Its time and charges are **Unverified**.
  - Gap-through risk: exit fills at market, possibly well below the stop.

### 8.8 Daily equity initialisation and funds reads

**What `funds` returns for Angel at `1f25584`** (`broker/angel/api/funds.py::get_margin_data`; Confirmed): string fields with 2 dp: `availablecash` (OpenAlgo-derived free cash), `collateral`, `m2mrealized`, `m2munrealized`, `utiliseddebits`. There is no total-equity field. In Analyzer Mode, funds come from the sandbox (paper capital), not Angel.

**How funds can fail silently (F-M21-10, Confirmed in code):**

- If Angel's RMS response has no `data`, the function returns `{}`, and `services/funds_service.py` wraps that as `{"status":"success","data":{}}` with HTTP 200.
- Numeric parse errors inside the function are swallowed, which can leave values at `0.00`.
- `m2mrealized` / `m2munrealized` are derived from the position book with errors swallowed, so a failed read gives `0.00` (`_get_realised_unrealised_pnl`).

**Trusted funds read.** All of these must hold, otherwise the read is `UNTRUSTED`:

- HTTP 200 and `status=="success"`;
- **all five** fields present, each parsing as a Decimal string;
- `availablecash > 0`, and not every field zero;
- analyzer-mode check OK within 5 s.

Untrusted funds are never replaced by defaults, zeros or the last known value beyond M1's `max_account_age` (60 s).

**Available cash is not account equity.** `availablecash` is a cash/margin figure. OpenAlgo derives it from Angel's RMS `availablecash` (which, per OpenAlgo's own code comment, is a net-margin figure), `utilisedpayout` and `utiliseddebits`, using a formula confirmed only empirically against one live account (`funds.py` comment). It is not broker-documented as account equity, and it moves with margin blocked by open orders and positions. **This design does not treat `availablecash` and account equity as interchangeable.**

**Start-of-day equity: unresolved (D18).**

> **Open question:** which broker-reported field, or which independently calculated value, will define start-of-day account equity for the daily-loss limit?

Candidates, **none approved**:

- OpenAlgo `availablecash`;
- Angel's raw RMS net figure;
- either of those plus or minus pledge `collateral`;
- a value from Angel's own ledger or statement;
- our own end-of-day equity carried forward and adjusted for recorded deposits and withdrawals.

**Evidence required before D18 can be decided** (outstanding):

1. Angel documentation, or verified observation, of what each RMS field means.
2. A comparison of each candidate against the broker statement on at least one flat day.
3. The owner's explicit choice, including whether pledge collateral counts, the plausibility tolerance, and whether an operator may enter the value manually.

**Consequences while D18 is open:**

- This document specifies **no implementation-ready daily-loss calculation** that depends on start-of-day equity.
- M2.2 provides only storage. `daily_state` records the start-of-day value **together with its `sod_basis` and evidence**, but defines no basis.
- M2.2–M2.4 tests use injected test values.
- **No risk-checked live order may be sent until D18 is decided and approved.** Our code refuses a `LIVE` executor environment throughout M2. That does **not** technically prevent a real order during the Analyzer/Live race (Section 6.6).
- Analyzer-Mode paper tests do **not** depend on D18. They use the separate paper baseline below (D21).

**Values the design does define:**

| Value | Source | Status |
|---|---|---|
| `available_cash` | Latest trusted `availablecash` | Used **only** as the cash constraint for sizing (M1 `size_long_entry`). Never used as equity |
| `start_of_day_equity` (SOD) | Live: basis per **D18 (unresolved)**. Paper: the D21 paper baseline (below). Whatever the basis, it is captured once per trading day, **while verified flat** (Section 8.6: requires an operator attestation) and **before the first entry**, and never re-derived later that day | Timing and evidence rules defined; **basis and calculation outstanding** |
| `total_equity` (intraday) | Proposed structure only: SOD + realized P&L (net of recorded charges) + unrealized P&L at our latest valid ticks, from our ledger, never from funds `m2m*` | **Not approved.** Its meaning depends on the D18 basis |
| Plausibility check of SOD against the previous day's close | Proposed mechanism; tolerance per D18 (live) or D21 (paper) | **Tolerance outstanding.** Until set, every SOD requires operator confirmation |

**Paper baseline (Analyzer Mode only; D21).** Paper tests in M2.5 and M2.6 need a start-of-day value for the risk engine. They use a **paper baseline** defined separately from live D18:

- **Value:** an owner-approved constant `paper_start_of_day_equity` in our configuration (D21). It is recorded each paper day in `daily_state` with `paper = 1` and `sod_basis = 'PAPER_CONFIGURED'`.
- **Independent validation for paper testing:** at the start of each paper day, a trusted sandbox `funds` read must agree with the configured value under the rule set by D21. A mismatch or an untrusted read blocks paper entries for that day. How OpenAlgo's sandbox sets and resets paper capital is **Unverified** (Q20). Intraday paper equity comes from our own ledger.
- **Paper attestations:** in Analyzer Mode, the "flat" and absence attestations of Section 8.6 can only be made against OpenAlgo's sandbox views. Those are **not** independent of OpenAlgo. They are accepted for paper testing only (D21) and never count for live.
- **Scope guard (configuration, not isolation):** the paper baseline is accepted only when our executor environment is `GATEWAY_PAPER` and the expected gateway mode is `analyze` (Section 6.6, C8). The schema rejects a basis on any non-paper row until D18 adds approved live bases (Section 9). A mode mismatch still engages the kill switch.
- **What it does not do:**
  - It does not resolve, approximate or pre-approve live D18, and it is not evidence of which live basis is correct.
  - It does not relax any live safeguard: the LIVE refusal, the Section 6.6 controls and the mode assertions all stay in force.
  - It does not make a live order technically impossible (Section 6.6).
  - Paper P&L is not performance evidence (M0 AN-1).

**Missing or untrusted funds:**

| Situation | Behaviour |
|---|---|
| No trusted funds read, or no attestation of flat, before the first entry | No SOD, so **no entries that day**. Startup gate stays closed (Section 4.2) |
| Restart mid-day, `daily_state` for today present | SOD restored from the journal. A funds read is used only for `available_cash` |
| Restart mid-day, `daily_state` missing and not verifiably flat | **No entries for the rest of the day.** Whether an operator may enter SOD manually is part of D18 (unresolved). Until it is decided, they may not |
| Funds become untrusted intraday | After 60 s the account snapshot is stale. M1's `account_state` check then rejects **all** risk-checked orders, **including strategy exits**. Operator flatten (Section 8.7) does not depend on funds and stays available. Alert |
| Intraday deposit or withdrawal | SOD unchanged for the day. `available_cash` reflects it. Any cross-check against funds `m2m*` is part of D18 (tolerance outstanding) |
| Analyzer Mode | SOD is the D21 paper baseline, flagged `paper` and validated against sandbox funds. It is never compared with live equity and is not valid for any live order. It is not a control that prevents one (Section 6.6) |

M1 deliberately blocks exits when the account snapshot is stale. Whether risk-reducing strategy exits should be exempt is owner decision D19. The default is no change: operator flatten is the path.

### 8.9 Operator authentication and authority (prerequisite; not implemented)

**Status.** Operator authentication is **designed here but not implemented**. It is an explicit **implementation prerequisite** for any phase in which an operator command can change trading state against a gateway (M2.5 onward).

- Until it exists, this design does **not** claim that the operator-only rules are enforced against forgery.
- M2.4 uses an injected test authenticator, in offline tests only.
- The M1 test network guard also blocks Unix-socket connects, so testing the real listener needs a separately authorised test approach.

**Operator commands.** These are the only way to:

- resolve an UNKNOWN order (Section 8.3);
- record an attestation (Section 8.6);
- verify a fill quantity (Section 8.4);
- authorise action on a halted instrument, including a cancel without retry evidence (Section 8.7);
- trigger a flatten manually, or record the attestation that completes a flatten when quantities are not `VERIFIED`. The automatic protective flatten (Section 8.7) needs no operator to start, but its completion follows Section 8.6;
- reset the kill switch;
- enter a start-of-day value, only where D18 or D21 permits.

**Authentication** (proposed; D22):

1. Commands are accepted only on a **local Unix-domain socket** created by the execution service, in a directory with mode `0750` and group `nsebot-operators`. There is no TCP listener.
2. For each connection, the service reads the kernel-supplied peer credentials (`SO_PEERCRED` on Linux: uid, gid, pid).
   - The uid must be in the operator allow-list. That file is owned by the owner and **not writable** by the service user.
   - The operator identity is derived from the uid. It is **never** read from the message.
3. Operators use **dedicated OS accounts** (for example `nsebot-op`), separate from:
   - the account that runs AI tools such as Claude Code;
   - the strategy runtime;
   - the service user.

   AI tools run under accounts that are not in the group or the allow-list (D4, D22).
4. **Second factor** (proposed): each state-changing command carries a TOTP code from a device the owner holds. The TOTP secret is stored like the API key (Section 6.2). This guards against other processes running under the operator account.

**How the identity reaches the handler.**

- Only the socket listener constructs an `AuthenticatedOperatorCommand` (operator id, peer uid, auth method, second-factor result, action, target, evidence). The constructor requires a private capability object held by the listener module.
- The command enters the single order-command loop (Section 8.1.1 P1). The handler re-checks the allow-list, then writes the `operator_actions` row and the resulting state change in one transaction.
- Any identity field inside the payload is rejected.

**Keeping other components out:**

| Component | Control | Strength |
|---|---|---|
| Strategies | Import-only-`domain` AST rule; no reference to the command loop or listener; in-process (Section 6.2 item 4) | Architectural; becomes OS-enforced only with process separation (D3) |
| AI tools | Run as accounts outside the operator group and allow-list; no read access to the TOTP secret or the allow-list's write path (D4) | OS-enforced, plus the second factor |
| Adapter, reconciler, watchdog | Produce evidence packs and requests only. An AST/import test forbids them from importing the listener module or constructing commands | Architectural plus test |
| Any other OS user | Cannot reach the socket directory. Cannot write the journal (mode `0600`, service user) | OS-enforced |

**Role of the database.**

- The Section 9 triggers ensure that every UNKNOWN exit, operator fill verification, attestation and kill-switch reset is **linked** to an append-only `operator_actions` row. Code paths that skip the audit record therefore fail.
- They do **not**, and cannot, authenticate a human. The service process can write any row.
- Authentication rests on the socket permissions, the peer credentials, the allow-list and the second factor. The database makes the result auditable.

**Audit.**

- `operator_actions` is append-only. Each row records operator id, peer uid, auth method, second-factor result, time, action, target, payload digest, evidence and result.
- It is included in the end-of-day backup.
- Residual risk: compromise of the operator account together with the second factor, or of root, defeats these controls.

---

## 9. Persistence and restart recovery (proposal for M2.2)

**Engine:** SQLite through the standard library `sqlite3`, so no dependency. M0 suggested a PostgreSQL journal; this design uses SQLite as the brief requires, because there is a single writer process (decision D11).

**Settings:**

- `journal_mode=WAL`, `synchronous=FULL`, `foreign_keys=ON`.
- One connection owned by the execution service, so there is a single writer.
- `BEGIN IMMEDIATE` for every state change.

**Location:** outside the repo. Proposed: `~/.local/share/nse-trading-bot/journal.sqlite3`, directory `0700`. It contains no secrets.

**Formats.** Money is stored as `TEXT` Decimal strings.

**Canonical time** (applies to every timestamp in this design that is persisted, ordered or compared):

1. **Instants.** Every persisted instant is an `INTEGER` count of **microseconds since the Unix epoch, UTC**, in a column named `*_utc_us`. The source is the host clock (`time.time_ns() // 1000`) at the moment of the event. Every such column has `CHECK (col BETWEEN 1704067200000000 AND 4102444800000000)`, i.e. 2024-01-01 to 2100-01-01 UTC. This rejects zero, seconds-instead-of-microseconds and absurd values.
2. **Ordering of our own events.** Every event that takes part in an ordering rule also carries a `*_jseq` value (named plain `jseq` in `gateway_observations` and `operator_actions`). The complete list of such columns is the "Sequence-bearing column inventory" below. It comes from the single-row `journal_sequence` table, is allocated by the single writer (Section 8.1.1 P3) inside the recording transaction, and is strictly increasing even if the wall clock steps (for example an NTP correction). A sequence value is allocated only **at the moment the event it marks is recorded**, never afterwards. For a book read, `requested_jseq` is allocated in the write-ahead transaction before the request is sent, and `received_jseq` only when a response is recorded (Section 5).
   - Wherever this design requires one of our events to be **strictly later** than another, the comparison uses `jseq`. This covers cancel-retry evidence, attestation invalidation, mode-check bracketing and recovery.
   - Where a rule also needs wall-clock order, it compares `*_utc_us` integers **as well**. A disagreement between the two orders rejects the evidence.
3. **No text comparison.** No ISO-8601 or other text timestamp is compared, sorted or used in a SQL condition. Human-readable times are only *rendered* from `*_utc_us`, in UTC (`Z`) or explicitly in Asia/Kolkata (`+05:30`).
4. **Broker timestamps.** Broker time fields (`updatetime`, `filltime`, and any others) are stored **verbatim** as `broker_time_raw TEXT`, for evidence only.
   - They carry no offset, and their format and zone are **Unverified** (Q5). They are **not** assumed to be UTC or IST.
   - A normalised `broker_time_utc_us` stays NULL until Q5 establishes the format and zone and the owner approves a parse rule.
   - Broker times are never used in triggers or automatic decisions (Section 8.3).
5. **Durations inside one process run** use the monotonic clock: "within 5 s", `max_tick_age`, `max_account_age`, and the hold or halt timers in Section 8.4. They are never evaluated across a restart. After a restart the evidence is acquired again.
6. **Trading day.** `trading_day` is the calendar date in Asia/Kolkata (fixed UTC+05:30, no daylight saving), stored as `TEXT 'YYYY-MM-DD'` and derived from `*_utc_us`. Fixed-width dates in one zone compare correctly as text. It is the only text-compared time value.
7. **Invalid time.** A timestamp or sequence value that is missing, malformed, out of range, of unknown or ambiguous zone, or otherwise incomparable is **rejected**. The row cannot be written (NOT NULL, CHECK, trigger), and any decision that depended on it **fails closed**.

`MarketTick` and the other M1 domain objects already reject naive (zone-less) datetimes; they are converted to `*_utc_us` only at the journal boundary.

**Journal sequence allocation.** There is **one** global sequence, shared by every column in the sequence-bearing column inventory S1–S9 below. That covers every `*_jseq` column and the plain `jseq` columns S8 and S9.

1. **Atomic allocation operation.** The allocator runs only inside an open `BEGIN IMMEDIATE` transaction on the single journal connection; that transaction holds SQLite's write lock for its whole duration. Within it, the allocator:
   1. reads `v = next_jseq` from the single row of `journal_sequence`;
   2. executes `UPDATE journal_sequence SET next_jseq = v + 1 WHERE next_jseq = v`, and asserts that exactly one row changed;
   3. inserts `(v, table_name, column_name, allocated_utc_us)` into `jseq_allocations`.

   It returns `v`. No other code path writes `next_jseq` or `jseq_allocations` (an AST/grep test enforces this in M2.2).
2. **Same transaction as the journal write.** The value is used by the row that it marks (for example `book_reads.requested_jseq`) **in the same transaction**. One `COMMIT` makes the counter step, the registry row and the using row durable together (`synchronous=FULL`, WAL). If the transaction rolls back, all three are undone.
3. **Never reused.**
   - A value is *used* only once committed. Committed values are never issued again, because the committed counter is always greater than every committed value.
   - A value allocated in a transaction that rolled back, or that was in flight during a crash, was never durable, never left that transaction, and was never attached to any external action. The write-ahead rule (Section 5 step 1) sends no request until the commit succeeds. Such a value may later be issued once, to a different event, after which it is committed exactly once.
   - Gaps are allowed; duplicates are not.
   - **Startup check:** `next_jseq` must be greater than the largest value in `jseq_allocations` and in every column of the sequence-bearing column inventory, including the plain `jseq` columns. Otherwise the service refuses to start, which protects against a restored or edited journal.
4. **Concurrent reads.** Only the journal writer thread owns the connection (Section 8.1.1 P3). Command-loop events and read threads all submit journal operations to it through one queue, and each operation is its own `BEGIN IMMEDIATE` transaction. Allocations are therefore serialised: two reads started "at the same time" get distinct `requested_jseq` values, ordered by when their write-ahead transactions committed. The process lock (P3) excludes a second writer process.
5. **Timing.**
   - `requested_jseq` is allocated in the write-ahead transaction that commits **before** the request is sent.
   - `received_jseq` is allocated in the response transaction **after** the response arrives. Serialised monotonic allocation therefore guarantees `received_jseq > requested_jseq`.
   - Other events, such as another read's request, may receive values in between. This does not affect any rule, because every rule compares specific recorded values (Sections 5, 8.7 and 9).
6. **Database-enforced vs service-level guarantees.**
   - **Global uniqueness is database-enforced**, by three things together. A per-column `UNIQUE` constraint only covers one column, so it is not enough on its own.
     - `jseq_allocations.jseq` is the `PRIMARY KEY`, so each value is registered at most once.
     - Each value is registered with exactly one `(table_name, column_name)` owner.
     - `BEFORE INSERT` / `BEFORE UPDATE` owner triggers exist for **every column in the sequence-bearing column inventory**, by explicit list rather than by name pattern, so the plain `jseq` columns are covered. Each trigger requires the new non-NULL value to have a `jseq_allocations` row whose `table_name` and `column_name` equal **that exact table and column**. The per-column `UNIQUE` stops the same value appearing twice in one column.

     Together, a value registered to one column is rejected in every other sequence-bearing column, because its owner does not match. It also cannot appear twice in its own column. So a value can occur in only one column of one row anywhere in the journal.
   - **Monotonic order is a service-level invariant**, not enforced by any constraint. It rests on the single writer, the serialised `BEGIN IMMEDIATE` allocation and the startup check. M2.2 tests (below) verify it.
7. **M2.2 tests for the sequence.** Listed under "Required direct constraint tests" below.

**Sequence-bearing column inventory** (normative and complete; any schema change that adds a sequence column must add it here, with its owner trigger and tests):

| # | Table | Column | Nullability | Owner trigger on |
|---|---|---|---|---|
| S1 | `placement_attempts` | `started_jseq` | NOT NULL | INSERT, UPDATE |
| S2 | `placement_attempts` | `completed_jseq` | NULL until completion, then set once (L2) and immutable | INSERT, UPDATE |
| S3 | `cancel_attempts` | `started_jseq` | NOT NULL | INSERT, UPDATE |
| S4 | `cancel_attempts` | `completed_jseq` | NULL until completion, then set once (L4) and immutable | INSERT, UPDATE |
| S5 | `book_reads` | `requested_jseq` | NOT NULL | INSERT, UPDATE |
| S6 | `book_reads` | `received_jseq` | NULL unless `outcome = 'RECEIVED'`; set once (L6) and immutable | INSERT, UPDATE |
| S7 | `attestations` | `recorded_jseq` | NOT NULL | INSERT, UPDATE |
| S8 | `gateway_observations` | `jseq` (plain name) | NOT NULL | INSERT, UPDATE |
| S9 | `operator_actions` | `jseq` (plain name) | NOT NULL | INSERT, UPDATE |

Related columns that are **not** sequence-bearing usage columns:

- `jseq_allocations.jseq` is the registry key itself; it is protected by its primary key and append-only triggers.
- `journal_sequence.next_jseq` is the counter, which only the allocator writes.

**Owner-trigger rule (S1–S9).** For each column, `BEFORE INSERT` and `BEFORE UPDATE OF <column>` triggers abort when the new value is not NULL and `NOT EXISTS (SELECT 1 FROM jseq_allocations WHERE jseq = NEW.<column> AND table_name = '<table>' AND column_name = '<column>')`. They also abort when the new value is NULL in a column marked NOT NULL. The `NOT NULL` declaration itself rejects that too; the trigger is a second guard. Each trigger is written NULL-safely (see the NULL-safety rule under Constraints).

**Separate invariants.** Ownership validation alone does **not** give immutability: a value that passes the owner check could still be cleared, or replaced by another valid allocation registered to the same column. Nor does it fix the initial state: a correctly registered value could be inserted too early. The design therefore states and enforces four invariants separately. **INSERT-time validation (I-INIT) and UPDATE-time lifecycle validation (L2, L4, L6 under I-IMM) are separate requirements with separate triggers.**

| Invariant | Statement | Enforced by |
|---|---|---|
| **I-OWN** (ownership) | Every non-NULL value in S1–S9 is registered in `jseq_allocations` to exactly that table and column, and each registered value has one owner | Owner triggers (above), `jseq_allocations` primary key, per-column `UNIQUE` |
| **I-IMM** (immutability) | Once a value is assigned in S1–S9, it is never cleared, replaced or reassigned for the lifetime of its row. The only permitted change to a sequence column is the single NULL → value step of a nullable column (S2, S4, S6), under its lifecycle condition (L2, L4, L6) | Immutability triggers and lifecycle CHECKs (below) |
| **I-INIT** (initial state) | Deferred sequence fields S2, S4 and S6, and every field that belongs only to completion or receipt, are NULL on every `INSERT`, and `book_reads.outcome` starts as `PENDING`. They can become non-NULL only through L2, L4 or L6 | `BEFORE INSERT` initial-state triggers (below). Database-enforced, not prose and not the startup check |
| **I-USE** (no orphan, no reuse) | Every committed registry row is used by exactly one row in its owner column, and stays used. No value is used twice | Runtime: the writer's pre-commit verification, I-IMM, append-only registry, and no deletion of sequence-bearing rows. Startup: the integrity check (below) |

**Immutability rule (I-IMM, S1–S9).** For each column in S1–S9 there is a `BEFORE UPDATE OF <column>` trigger, separate from the owner trigger. It aborts when `OLD.<column> IS NOT NULL AND NEW.<column> IS NOT OLD.<column>`.

- This covers **clearing** (value → NULL) and **replacing** (value → any other value), including another valid allocation registered to the same column, which the owner trigger alone would accept.
- `IS NOT` makes the comparison NULL-safe.
- For the always-non-NULL columns (S1, S3, S5, S7, S8, S9), the original allocation can therefore never change after `INSERT`.
- For S2, S4 and S6, the only accepted change is NULL → value, and only under the lifecycle conditions below. A second trigger on those three columns aborts a NULL → value change that does not meet its condition.

**Permitted NULL → value transitions:**

| Rule | Column | Permitted only when | Enforcement |
|---|---|---|---|
| **L2** | `placement_attempts.completed_jseq` | The single completion update: `OLD.completed_jseq IS NULL AND OLD.completed_utc_us IS NULL`, and the same `UPDATE` sets `completed_utc_us`, `completed_jseq` and `classification` all non-NULL. This covers normal completion and crash recovery's `INTERRUPTED` completion | Lifecycle trigger, plus the all-or-none CHECK `(completed_utc_us IS NULL AND completed_jseq IS NULL AND classification IS NULL) OR (completed_utc_us IS NOT NULL AND completed_jseq IS NOT NULL AND classification IS NOT NULL)`, plus `CHECK (completed_jseq IS NULL OR completed_jseq > started_jseq)` |
| **L4** | `cancel_attempts.completed_jseq` | Same as L2, for the cancel attempt (classification `REQUESTED`, `REFUSED`, `UNKNOWN` or `INTERRUPTED`) | The same pattern of trigger and CHECKs on `cancel_attempts` |
| **L6** | `book_reads.received_jseq` | Only the `PENDING` → `RECEIVED` update, which sets `received_jseq` and `received_utc_us` together. The existing outcome all-or-none CHECK requires both for `RECEIVED` and neither otherwise, and `received_jseq > requested_jseq` | The existing `book_reads` transition trigger and CHECKs, plus the I-IMM trigger |

The all-or-none CHECKs mean a row can never hold `completed_jseq` while `completed_utc_us` is NULL. That closes the gap where the completion sequence could have been set alone and later cleared or replaced while the completion timestamp was still NULL.

**Initial-state rule (I-INIT, INSERT-time).** A `BEFORE INSERT` trigger on each of these three tables aborts the insert unless every listed condition holds. Conditions are written NULL-safely: any non-NULL value in a column that must be NULL, or any other `outcome`, rejects. The ownership trigger (I-OWN) would accept a correctly registered value in S2, S4 or S6. **I-INIT rejects it anyway**, so a deferred sequence can never be inserted early, even a valid one.

| Rule | Table | Required on `INSERT` | Only later route to a value |
|---|---|---|---|
| **INIT-2** | `placement_attempts` | `completed_jseq` (S2), `completed_utc_us`, `classification`, `http_status`, `body_redacted` and `mode_post` all `IS NULL`. `started_jseq`, `started_utc_us`, `mode_pre` and `payload_digest` are NOT NULL | L2: the single completion `UPDATE`, including recovery's `INTERRUPTED` completion |
| **INIT-4** | `cancel_attempts` | `completed_jseq` (S4), `completed_utc_us`, `classification`, `http_status` and `body_redacted` all `IS NULL`. `started_jseq` and `started_utc_us` are NOT NULL | L4: the single completion `UPDATE`, including recovery's `INTERRUPTED` completion |
| **INIT-6** | `book_reads` | `outcome IS 'PENDING'`; `received_jseq` (S6), `received_utc_us`, `read_class`, `endpoint_ok`, `controls_present` and `raw_digest` all `IS NULL`. `requested_jseq` and `requested_utc_us` are NOT NULL | L6: `PENDING` → `RECEIVED`. `NO_RESPONSE` and `INTERRUPTED` set only the non-sequence closing fields; S6 stays NULL |

These triggers act only on `INSERT`. They do not affect the `UPDATE` paths L2, L4 and L6, which keep their own lifecycle triggers and CHECKs. The write-ahead flows already insert rows in exactly these initial states: placement and cancel attempts before sending, book reads before requesting (Section 5). No legitimate path inserts a row that is already complete.

**Runtime orphan prevention (I-USE).**

1. Values come only from the allocator. The allocator registers the value and the caller writes it to its owner column in the **same** transaction.
2. Before `COMMIT`, the journal writer's transaction wrapper verifies that every value allocated in the transaction now appears in its registered owner column. If any does not, it executes `ROLLBACK` instead. This check is service-level, but runs on every transaction.
3. After commit, I-IMM stops a used value from being cleared or replaced, and the registry is append-only.
4. Rows that carry sequence values are never deleted: `BEFORE DELETE` → abort on `placement_attempts`, `cancel_attempts`, `book_reads`, `attestations`, `gateway_observations` and `operator_actions`.

So an allocation cannot become orphaned at runtime through any permitted path. The startup check below is a second line of detection, not the primary control.

**Startup integrity check (service level).** Every `jseq_allocations` row must be used exactly once, in its owning table and column. A registry row that is unused is an **orphan**. One whose `table_name` / `column_name` does not match the column that actually holds the value has **wrong owner metadata**. Every non-NULL value in S1–S9 must be registered to that column. Any discrepancy refuses start. This check detects corruption from outside the service, for example a restored or hand-edited journal. Runtime prevention is above.

**Canonical schema.** This table is the **only** schema definition in this document. Other sections refer to these tables by name and do not redefine them. There is no other table for attempts; placements and cancels are recorded only in `placement_attempts` and `cancel_attempts`.

| Table | Columns and keys | Purpose |
|---|---|---|
| `schema_meta` | `version` | Migrations forward-only; refuse to start on unknown version |
| `journal_sequence` | single row (`CHECK (id = 1)`): `id` PK; `next_jseq` INTEGER NOT NULL | Counter for the single global sequence. Advanced only by the allocator, inside the recording transaction ("Journal sequence allocation") |
| `jseq_allocations` | `jseq` INTEGER **PRIMARY KEY**; `table_name` NOT NULL; `column_name` NOT NULL; `allocated_utc_us` NOT NULL | Registry of every committed sequence value and its single owning column. Makes global uniqueness database-enforced. Append-only |
| `orders` | `order_id` PK; `request_id` UNIQUE NOT NULL; `broker_order_id` UNIQUE NULL; `instrument_id`; `side`; `intent`; `quantity`; `order_type`; `product`; `status`; `filled_qty`; `avg_price`; `strategy_id`; `decision_id` REFERENCES `risk_decisions`; `fill_verification` (`PROVISIONAL`/`VERIFIED`/`UNVERIFIED`); `fill_verified_by` NULL (`ORDER_COMPLETE_MATCH`/`REJECTED_NO_FILLS`/`OPERATOR`); `fill_verified_action_id` NULL REFERENCES `operator_actions`; `created_utc_us`; `updated_utc_us` | Current order state (projection of `order_events`); fill verification per Section 8.4 |
| `order_events` | `seq` PK; `order_id` REFERENCES `orders`; `from_status`; `to_status`; `at_utc_us`; `reason`; `via_reconciliation`; `evidence`; `operator_action_id` NULL REFERENCES `operator_actions` (required when the event leaves UNKNOWN) | **Append-only** FSM history |
| `placement_attempts` | `placement_attempt_id` PK; `order_id` **UNIQUE NOT NULL** REFERENCES `orders`; `payload_digest`; `mode_pre`; `started_utc_us`; `started_jseq`; `completed_utc_us` NULL; `completed_jseq` NULL; `http_status` NULL; `body_redacted` NULL; `classification` NULL; `mode_post` NULL | One row per placement attempt, with its own identity. `UNIQUE(order_id)` enforces **at most one placement per order** |
| `cancel_attempts` | `cancel_attempt_id` PK; `order_id` NOT NULL REFERENCES `orders`; `attempt_no`; `retry_evidence_id` NULL UNIQUE REFERENCES `order_observations`; `started_utc_us`; `started_jseq`; `completed_utc_us` NULL; `completed_jseq` NULL; `http_status` NULL; `body_redacted` NULL; `classification` NULL | One row per cancel attempt, with its own identity; up to 3 per order |
| `instrument_slots` | `instrument_id` PK; `order_id` UNIQUE NOT NULL REFERENCES `orders`; `acquired_utc_us` | One in-flight order per instrument (Section 8.1.1) |
| `book_reads` | `read_id` PK; `book` (`orders`/`trades`/`positions`/`funds`); `outcome` TEXT **NOT NULL** (`PENDING`/`RECEIVED`/`NO_RESPONSE`/`INTERRUPTED`); `requested_utc_us` NOT NULL; `requested_jseq` NOT NULL UNIQUE; `received_utc_us` NULL; `received_jseq` NULL UNIQUE; `endpoint_ok` NULL (property 1); `controls_present` NULL (property 2); `read_class` NULL (`ERROR` / `EMPTY` / `CONTROLS_MISSING` / `CONTROLS_PRESENT`); `raw_digest` NULL | Read evidence (Section 8.6), written ahead of the request (Section 5 `BookRead` semantics). There is no completeness column, because property 3 cannot be established (Q19) |
| `order_observations` | `order_observation_id` PK; `read_id` NOT NULL REFERENCES `book_reads` (whose `outcome` must be `RECEIVED`); `order_id` NOT NULL REFERENCES `orders`; `broker_order_id` NOT NULL; `raw_status`; `mapped_status`; `broker_time_raw` NULL; `broker_time_utc_us` NULL (stays NULL until Q5); `row_digest` | One of our bound orders as seen in one order-book read. Evidence for status updates and cancel retries (Section 8.7). Append-only |
| `attestations` | `attestation_id` PK; `trading_day`; `operator_action_id` NOT NULL REFERENCES `operator_actions`; `paper`; `at_utc_us`; `recorded_jseq`; `scope`; `evidence`; `invalidated_utc_us` NULL; `invalidated_by` NULL | Operator attestations, E3 (Section 8.6) |
| `trade_observations` | `observation_id` PK; `read_id` NOT NULL REFERENCES `book_reads` (whose `outcome` must be `RECEIVED`); `order_id` REFERENCES `orders`; `rows_json`; `multiset_digest`; `total_qty`; `accepted` | Raw trade-book evidence (Section 8.4) |
| `fills` | `fill_id` PK (`INC-<order_id>-<cumulative_qty>`); `order_id` REFERENCES `orders`; `cumulative_qty`; `quantity` CHECK > 0; `price`; `observation_id` NULL REFERENCES `trade_observations`; `operator_action_id` NULL REFERENCES `operator_actions`; `at_utc_us`; **UNIQUE(`order_id`, `cumulative_qty`)**; CHECK exactly one of `observation_id`, `operator_action_id` is set | Cumulative increments, not broker trades (Section 8.4). Idempotent |
| `risk_decisions` | `decision_id` PK; `request_id`; `approved`; `checks_json`; `at_utc_us` | Audit |
| `reconciliation_runs` | `run_id` PK; `at_utc_us`; `trigger`; `result`; `details_json` | Includes read classes used |
| `kill_switch_events` | `seq` PK; `action` (`engage`/`reset`); `reason`; `source` (component or operator); `operator_action_id` NULL REFERENCES `operator_actions` (required for `reset`); `at_utc_us` | Latch state = last event; survives restart |
| `daily_state` | `trading_day` PK; `start_of_day_equity` NULL; `sod_basis` NULL (`PAPER_CONFIGURED` for paper rows; no live value defined until D18); `sod_source` (`funds_read` / `operator`) NULL; `sod_evidence` NULL; `paper`; `entries_submitted`; `realized_pnl`; `charges` | Daily counters and baseline (Section 8.8). `start_of_day_equity` cannot be set without `sod_basis` (CHECK) |
| `gateway_observations` | `observation_id` PK; `at_utc_us`; `jseq`; `mode`; `ping_ok`; `ui_listener_open`; `latency_ms` | Mode-assertion audit (Section 6.6) |
| `operator_actions` | `operator_action_id` PK; `operator_id` NOT NULL (from the allow-list, Section 8.9); `peer_uid`; `auth_method`; `second_factor_ok`; `at_utc_us`; `jseq`; `action_type`; `target_order_id` NULL; `target_instrument_id` NULL; `payload_digest`; `evidence` NOT NULL; `result` | Append-only audit of every authenticated operator command (Section 8.9). It records the authentication result; it does not perform authentication |

**Why placements and cancels are separate tables.** If one table held both, the one-placement rule would need a conditional constraint shared with an unbounded cancel history. With two tables:

- the placement rule is a plain `UNIQUE(order_id)`, which is easy to audit;
- cancels get their own bounded, numbered history.

A further placement for the same exposure is always a **new order**, with a new `order_id` and `request_id`. No table or API supports re-placing an existing order. Allowing a second placement for one `order_id` would need a separately approved retry policy and a schema change; none is proposed.

**Constraints** (to be implemented in M2.2 as SQLite DDL; each one has a direct test that the database rejects the violation):

| Invariant | Mechanism |
|---|---|
| Each placement attempt has its own identity; at most one per order | `placement_attempts.placement_attempt_id` PK; `UNIQUE(order_id)` |
| A placement record is never removed or rewritten | `BEFORE DELETE` trigger → `RAISE(ABORT)`. `BEFORE UPDATE` trigger → abort unless `OLD.completed_utc_us IS NULL` and only the completion columns (`completed_utc_us`, `completed_jseq`, `http_status`, `body_redacted`, `classification`, `mode_post`) change. Completion is one `UPDATE` that sets `completed_utc_us`, `completed_jseq` and `classification` together (all-or-none CHECK, rule L2). `started_jseq` and `completed_jseq` are additionally protected by the I-IMM triggers, so neither can be cleared or replaced even while `completed_utc_us` is NULL |
| Placement classification is one of the defined values | `CHECK (classification IS NULL OR classification IN ('ACCEPTED','REJECTED_BEFORE_SEND','AMBIGUOUS','INTERRUPTED'))`. `INTERRUPTED` is set only by crash recovery |
| Each cancel attempt has its own identity; at most 3 per order, numbered without gaps | `cancel_attempt_id` PK; `CHECK (attempt_no BETWEEN 1 AND 3)`; `UNIQUE (order_id, attempt_no)`; `BEFORE INSERT` trigger requires `attempt_no = 1 + COALESCE(MAX(attempt_no), 0)` for that order |
| At most one outstanding cancel per order | Partial unique index `ON cancel_attempts(order_id) WHERE completed_utc_us IS NULL` |
| A resend is justified by linked evidence that the exact target order was still open | `CHECK (attempt_no = 1 OR retry_evidence_id IS NOT NULL)`; `retry_evidence_id` UNIQUE. A `BEFORE INSERT` trigger for `attempt_no > 1` requires all of: the referenced `order_observations` row has `order_id = NEW.order_id` and `broker_order_id` equal to `orders.broker_order_id`; its `mapped_status IN ('ACKNOWLEDGED','PARTIALLY_FILLED')` and its `raw_status` is in the provisional open-status list (Section 8.7); its `book_reads` row (reached through the observation's `read_id`) has `book = 'orders'`, `outcome = 'RECEIVED'`, `read_class = 'CONTROLS_PRESENT'` and `received_jseq > requested_jseq`; the previous attempt is completed; and the read was **requested after** that completion was recorded: the persisted `book_reads.requested_jseq > previous.completed_jseq` **and** `book_reads.requested_utc_us > previous.completed_utc_us`. All these values must be NOT NULL and in range. If any is missing or invalid, or the orderings disagree, the insert is **rejected**. Because `requested_jseq` can only be written by the write-ahead insert (constraints below), no retrospective or reconstructed request sequence can satisfy this trigger |
| Only a placed, broker-bound order can be cancelled | `BEFORE INSERT` trigger on `cancel_attempts`: requires a `placement_attempts` row with `classification = 'ACCEPTED'` for the order, or an operator binding event, and `orders.broker_order_id IS NOT NULL` |
| Cancel classification is one of the defined values | `CHECK (classification IS NULL OR classification IN ('REQUESTED','REFUSED','UNKNOWN','INTERRUPTED'))`. `INTERRUPTED` is set only by crash recovery |
| Cancel records are append-only after completion | `BEFORE DELETE` → abort; `BEFORE UPDATE` → abort if `OLD.completed_utc_us IS NOT NULL`. Completion is one `UPDATE` setting `completed_utc_us`, `completed_jseq` and `classification` together (all-or-none CHECK, rule L4). `started_jseq` and `completed_jseq` are protected by the I-IMM triggers |
| Sequence values are immutable (I-IMM) | For each of S1–S9: `BEFORE UPDATE OF <column>` → abort when `OLD.<column> IS NOT NULL AND NEW.<column> IS NOT OLD.<column>`. For S2, S4 and S6 a NULL → value change is accepted only under L2, L4 or L6 (lifecycle triggers and all-or-none CHECKs). These triggers are separate from the owner triggers (I-OWN) |
| Sequence-bearing rows are never deleted (I-USE) | `BEFORE DELETE` → abort on `attestations` and `gateway_observations`. The other four tables that carry S1–S9 already abort deletes |
| Deferred fields start empty (I-INIT) | `BEFORE INSERT` triggers INIT-2 on `placement_attempts`, INIT-4 on `cancel_attempts` and INIT-6 on `book_reads` ("Initial-state rule"), each NULL-safe. Separate from the owner, immutability and lifecycle triggers |
| Unique broker binding and idempotency key | `orders.broker_order_id` UNIQUE (NULLs allowed); `orders.request_id` UNIQUE |
| One in-flight order per instrument | `instrument_slots` PK on `instrument_id`; `order_id` UNIQUE |
| Fill increments cannot repeat | `fills.fill_id` PK; UNIQUE(`order_id`, `cumulative_qty`) |
| Leaving UNKNOWN is linked to a recorded operator action | `BEFORE INSERT` trigger on `order_events`: if `from_status = 'UNKNOWN'`, require an `operator_action_id` referencing an `operator_actions` row with `action_type = 'RESOLVE_UNKNOWN'` and `target_order_id = NEW.order_id`, plus non-empty `evidence`. A partial unique index stops one action being reused for two events. **This links the transition to an audit record; it does not authenticate anyone** (Section 8.9) |
| Operator fill verification is linked | `CHECK (fill_verified_by IS NOT 'OPERATOR' OR fill_verified_action_id IS NOT NULL)` |
| Kill-switch reset is linked | `CHECK (action <> 'reset' OR operator_action_id IS NOT NULL)` |
| Operator actions and order observations are append-only | `BEFORE UPDATE` / `BEFORE DELETE` triggers on `operator_actions` and `order_observations` → abort |
| Order event history is append-only | `BEFORE UPDATE` / `BEFORE DELETE` triggers on `order_events` → abort |
| `book_reads` request fields are write-ahead and immutable | The `BEFORE INSERT` trigger INIT-6 (I-INIT) requires `outcome = 'PENDING'`, non-NULL `requested_jseq` and `requested_utc_us`, and NULL `received_*`, `read_class`, `endpoint_ok`, `controls_present`, `raw_digest`. `BEFORE UPDATE` trigger → abort if `requested_jseq`, `requested_utc_us`, `book` or `read_id` change. It also aborts unless `OLD.outcome = 'PENDING'` and `NEW.outcome IN ('RECEIVED','NO_RESPONSE','INTERRUPTED')`, so a closed read can never be reopened or rewritten. Written NULL-safely: the trigger's `WHEN` clause is `NEW.outcome IS NULL OR OLD.outcome IS NOT 'PENDING' OR NEW.outcome NOT IN ('RECEIVED','NO_RESPONSE','INTERRUPTED')`, and changes to the request fields are detected with `IS NOT`, so a change to NULL is caught. An `UPDATE` to a NULL outcome therefore aborts. `BEFORE DELETE` → abort |
| `book_reads` response fields exist only with a response | `outcome TEXT NOT NULL`, with `CHECK (outcome IS NOT NULL AND outcome IN ('PENDING','RECEIVED','NO_RESPONSE','INTERRUPTED'))`. The explicit `IS NOT NULL` matters: SQLite **passes** a `CHECK` whose expression evaluates to NULL, so `outcome IN (...)` alone would admit NULL. `NOT NULL` and this CHECK both reject NULL on `INSERT` and on `UPDATE`. `CHECK ((outcome = 'RECEIVED' AND received_jseq IS NOT NULL AND received_utc_us IS NOT NULL) OR (outcome IN ('PENDING','NO_RESPONSE','INTERRUPTED') AND received_jseq IS NULL AND received_utc_us IS NULL))`. This requires both response fields when `RECEIVED` and forbids **either** of them otherwise. SQLite evaluates `CHECK` constraints on `UPDATE` as well as `INSERT`, so the `PENDING` → terminal transition cannot bypass it. `CHECK (received_jseq IS NULL OR received_jseq > requested_jseq)`. `CHECK (outcome <> 'PENDING' OR read_class IS NULL)`. `CHECK (outcome IN ('PENDING','RECEIVED') OR read_class = 'ERROR')`. `CHECK (read_class <> 'CONTROLS_PRESENT' OR outcome = 'RECEIVED')` |
| Observations only from recorded responses | `BEFORE INSERT` triggers on `order_observations` and `trade_observations`: the referenced `book_reads.outcome = 'RECEIVED'`, and `read_id` cannot be changed afterwards |
| NULL-safe predicates | Every `CHECK` and trigger condition in this schema is written so that a NULL operand **rejects**. SQLite passes a `CHECK` that evaluates to NULL, and does not fire a trigger whose `WHEN` evaluates to NULL. Columns that must not be NULL are declared `NOT NULL`. Conditions use `IS` / `IS NOT`, or an explicit `IS NULL` branch, where an operand can be NULL. M2.2 includes a NULL-injection test for each such column ("Required direct constraint tests") |
| Canonical time | Every `*_utc_us` column: `INTEGER`, range CHECK (see Canonical time); NOT NULL unless the schema marks it NULL. Every sequence-bearing column S1–S9 (the inventory, including the plain `jseq` columns S8 and S9): `INTEGER`, `UNIQUE` within its column (per-column only), and owner triggers on `INSERT` and `UPDATE` require each non-NULL value to be registered in `jseq_allocations` with that exact table and column (I-OWN). Separate immutability triggers forbid clearing or replacing an assigned value (I-IMM). **Global uniqueness** comes from `jseq_allocations.jseq` being a primary key together with those triggers. **Monotonic order** is a service-level invariant ("Journal sequence allocation"). `jseq_allocations` is append-only (`BEFORE UPDATE` / `BEFORE DELETE` → abort). No text timestamp column takes part in any constraint |
| SOD has a declared basis; no live basis exists yet | `CHECK (start_of_day_equity IS NULL OR (sod_basis IS NOT NULL AND sod_evidence IS NOT NULL))`. `CHECK (paper = 1 OR sod_basis IS NULL)` until a migration approved under D18 adds live bases. `CHECK (paper = 0 OR sod_basis IS NULL OR sod_basis = 'PAPER_CONFIGURED')` |

**Required direct constraint tests (M2.2)** for `book_reads` and the journal sequence. Each test writes directly to a temporary database and asserts acceptance or rejection.

- `INSERT` of a `PENDING` row with either response field set → rejected.
- `UPDATE` `PENDING` → `RECEIVED` with both response fields set and `received_jseq > requested_jseq` → accepted. With only `received_jseq`, only `received_utc_us`, or neither set → each rejected.
- `UPDATE` `PENDING` → `NO_RESPONSE` and `PENDING` → `INTERRUPTED` with neither response field → accepted. With `received_jseq` only, `received_utc_us` only, or both → each rejected.
- `UPDATE` of any closed read (`RECEIVED`, `NO_RESPONSE`, `INTERRUPTED`) to any other outcome or field value → rejected. `UPDATE` changing `requested_jseq` or `requested_utc_us` → rejected. `DELETE` → rejected.
- An outcome value outside the four states → rejected.
- `INSERT` of a `book_reads` row with `outcome` NULL → rejected (both `NOT NULL` and the domain CHECK).
- `UPDATE` of a `PENDING` row setting `outcome` to NULL → rejected. This holds with and without response fields, and is checked against both the CHECKs and the transition trigger.
- All the response-field combinations above are re-run after the NULL-outcome tests and must give the same results: `RECEIVED` needs both fields; `PENDING`, `NO_RESPONSE` and `INTERRUPTED` need neither.
- Observation insert against a non-`RECEIVED` read → rejected.
- **Global sequence:**
  - allocations made for **every** inventory column S1–S9 are all distinct. The query `SELECT COUNT(*) = COUNT(DISTINCT v)` over the `UNION ALL` of all nine columns, including `gateway_observations.jseq` and `operator_actions.jseq`, must hold;
  - **plain `jseq` columns:**
    - a valid allocation registered to `gateway_observations.jseq` and inserted there → accepted, and the same for `operator_actions.jseq`;
    - an unregistered value inserted into, or updated into, `gateway_observations.jseq` → rejected, and the same for `operator_actions.jseq`;
    - a value registered to `operator_actions.jseq` used in `gateway_observations.jseq`, and the reverse → rejected;
    - a value registered to `book_reads.requested_jseq` used in either plain column, and a plain-column value used in any `_jseq` column → rejected;
  - **cross-column, per inventory column:** for each of S1–S9, a value registered to a different inventory column → rejected on `INSERT` and on `UPDATE`. A value already used in one inventory column, inserted into any other → rejected. The test matrix covers all ordered pairs of S1–S9;
  - a NOT NULL inventory column (S1, S3, S5, S7, S8, S9) set to NULL on `INSERT` or `UPDATE` → rejected;
  - inserting into one table a value already registered to another table or column → rejected by the trigger;
  - inserting a value not present in `jseq_allocations` into **any** inventory column → rejected;
  - a duplicate `jseq_allocations` insert → rejected (primary key).
- **Sequence immutability, lifecycle and registry integrity (S1–S9).** Each item is a direct attempt against a temporary database, with the expected result:
  1. **Valid initial allocation (INSERT):** for each always-non-NULL column S1, S3, S5, S7, S8 and S9, insert a row with a value freshly registered to that exact column → accepted.
  2. **Valid initial NULL (INSERT):** insert `placement_attempts` with `completed_jseq`, `completed_utc_us` and `classification` all NULL → accepted (S2). The same for `cancel_attempts` (S4). Insert `book_reads` as `PENDING` with `received_jseq` and `received_utc_us` NULL → accepted (S6).
  2b. **Premature completion on INSERT (I-INIT):** each row below uses only **valid** allocations, freshly registered to the exact owner columns. A rejection therefore proves the initial-state rule, not the ownership check:
     - `placement_attempts` with `completed_jseq` (registered to `placement_attempts.completed_jseq`), `completed_utc_us` and `classification = 'ACCEPTED'` all set → rejected. Repeat with only `completed_jseq` set, only `completed_utc_us` set, only `classification` set, and only `http_status`, `body_redacted` or `mode_post` set → each rejected.
     - `cancel_attempts` with `completed_jseq` (registered to `cancel_attempts.completed_jseq`), `completed_utc_us` and `classification = 'REQUESTED'` all set → rejected. Repeat with each completion-only field set alone → each rejected.
     - `book_reads`:
       - with `outcome = 'RECEIVED'`, `received_jseq` (registered to `book_reads.received_jseq`) and `received_utc_us` → rejected;
       - with `outcome = 'PENDING'` and only `received_jseq` set → rejected;
       - with `outcome = 'PENDING'` and only `received_utc_us` set → rejected;
       - with `outcome = 'NO_RESPONSE'` or `'INTERRUPTED'` and both response fields NULL → rejected (initial outcome must be `PENDING`);
       - with `outcome = 'PENDING'` and any of `read_class`, `endpoint_ok`, `controls_present` or `raw_digest` set → rejected.
     - After each rejection, the allocation used is still unused. The writer's pre-commit verification rolls the whole transaction back, so no orphan is committed (I-USE).
  3. **Valid NULL → value (UPDATE):**
     - S2: one `UPDATE` setting `completed_utc_us`, a `completed_jseq` registered to `placement_attempts.completed_jseq` and greater than `started_jseq`, and `classification` → accepted. Repeat with `classification = 'INTERRUPTED'` (the recovery path) → accepted.
     - S4: the same for `cancel_attempts` → accepted.
     - S6: `PENDING` → `RECEIVED` setting both `received_jseq` (registered to `book_reads.received_jseq`, greater than `requested_jseq`) and `received_utc_us` → accepted.
  4. **Partial completion (UPDATE):**
     - S2 and S4: set `completed_jseq` alone, with `completed_utc_us` and `classification` still NULL → rejected (all-or-none CHECK). Set `completed_utc_us` and `classification` without `completed_jseq` → rejected.
     - S6: set `received_jseq` without moving to `RECEIVED`, or without `received_utc_us` → rejected.
  5. **Clearing (UPDATE):** for every column S1–S9, starting from a row where it holds a valid value, set it to NULL → rejected. This includes S2 and S4 on a completed row, and S6 on a `RECEIVED` row.
  6. **Same-owner replacement (UPDATE):** for every column S1–S9, register a **second** value to the same table and column (so it passes the owner check), then update the assigned value to it → rejected by I-IMM. S3 is tested explicitly.
  7. **Cross-column reuse (INSERT and UPDATE):** for every ordered pair of S1–S9, use a value registered to the other column → rejected (owner trigger). This also covers changing a NULL S2, S4 or S6 to such a value.
  8. **Unregistered value (INSERT and UPDATE):** for every column S1–S9, use a value with no registry row → rejected. This includes the NULL → value step of S2, S4 and S6.
  9. **Orphan detection:**
     - **Runtime:** a transaction that allocates a value and does not write it to its owner column is rolled back by the writer's pre-commit verification; afterwards the counter, registry and tables are unchanged.
     - **Startup:** a journal fixture built with the triggers removed (to simulate outside corruption) holds an unused registry row → the startup check refuses to start.
  10. **Wrong owner metadata:** a fixture whose registry row names a different table or column than the one actually holding the value → the startup check refuses to start. At runtime, the equivalent write is rejected by the owner trigger (item 7).
  11. **Lifecycle regression:** with every I-INIT, I-OWN, I-IMM, L2, L4, L6 and delete trigger installed, all of these still succeed end-to-end:
      - placement write-ahead → completion (`ACCEPTED`, `REJECTED_BEFORE_SEND`, `AMBIGUOUS`);
      - recovery completion (`INTERRUPTED`);
      - cancel attempts 1–3 with retry evidence;
      - book read `PENDING` → `RECEIVED`, `NO_RESPONSE` or `INTERRUPTED`;
      - attestation insert and invalidation (only `invalidated_utc_us` / `invalidated_by` change; `recorded_jseq` unchanged);
      - gateway-observation and operator-action inserts.
  12. **Deletes:** `DELETE` of a row in any of the six sequence-bearing tables → rejected.
- **Rollback:** an allocation in a rolled-back transaction leaves no registry row and an unchanged counter. The next committed value is greater than every committed value.
- **Crash:** the process is killed inside an allocating transaction. After restart, the counter is greater than the maximum committed value, and the startup check passes. With a journal edited so that `next_jseq` is not greater than that maximum, the startup check refuses to start.
- **Concurrency:** many threads issue reads concurrently through the single writer. Every `requested_jseq` is distinct, values increase in commit order, and for every read `received_jseq > requested_jseq`.
- **Static check:** no code outside the allocator writes `next_jseq` or `jseq_allocations`. No code writes any column of the **complete inventory S1–S9**, including the plain `jseq` columns in `gateway_observations` and `operator_actions`, with a value not returned by the allocator. The check is driven by the inventory table, not by the `_jseq` suffix.
- **Inventory completeness check:** a schema-introspection test lists every column whose name is `jseq` or ends in `_jseq`. It requires that set to equal S1–S9 plus the two excluded columns (`jseq_allocations.jseq`, `journal_sequence.next_jseq`), and that each of S1–S9 has its `INSERT` and `UPDATE` owner triggers.

**Atomicity.** Completing a `placement_attempts` row and the resulting order transition (ACKNOWLEDGED, REJECTED or UNKNOWN) happen in **one transaction**. A crash therefore cannot leave a placement completed while the order is still `SUBMITTED`. The same applies to `cancel_attempts` and CANCEL_PENDING.

**Crash recovery** (runs at startup, before Section 4.2 step 3). It uses only the tables above, and handles placements and cancels separately.

| Journal state found | Recovery action | What it does **not** claim |
|---|---|---|
| Order in `CREATED` with no `placement_attempts` row | → CANCELLED ("abandoned before send", allowed by M1). Slot released. No network I/O happened, because the attempt row is written before any send | — |
| `placement_attempts.completed_utc_us IS NULL` (crash after write-ahead, before or during send) | Attempt completed as `classification='INTERRUPTED'`; order → **UNKNOWN**; slot held | It does not assume the request was or was not sent. The order stays UNKNOWN until an **operator** resolves it with broker evidence (Section 8.3) |
| Placement completed `AMBIGUOUS`, order UNKNOWN | Unchanged: stays **UNKNOWN**, slot held | No automatic re-check outcome |
| Placement `REJECTED_BEFORE_SEND`, order REJECTED | Unchanged | — |
| Placement `ACCEPTED` (broker id bound), order ACKNOWLEDGED or PARTIALLY_FILLED | State kept. Re-read by **broker order id** in Section 4.2 | Its state is not "confirmed" until a `CONTROLS_PRESENT` order-book read shows that id |
| `cancel_attempts.completed_utc_us IS NULL` | Attempt completed as `classification='INTERRUPTED'`; the order stays **CANCEL_PENDING**, because it is bound and its state is observable by broker id; slot held | It does not assume the cancel was or was not sent. A further cancel needs linked retry evidence (Section 8.7), within the 3-attempt limit. Otherwise the operator decides |
| Order CANCEL_PENDING with all cancel attempts completed | State kept; re-read by broker id | — |
| Order UNKNOWN for any earlier reason | Stays UNKNOWN; slot held | — |
| `book_reads.outcome = 'PENDING'` (crash after the write-ahead request record, before the response was recorded) | Closed as `outcome = 'INTERRUPTED'`, `read_class = 'ERROR'`. The original `requested_jseq` and `requested_utc_us` are preserved. `received_jseq` and `received_utc_us` stay NULL. No observation rows are created. The read can never serve as cancel-retry or any other evidence | It does not claim the request was or was not served, or what the book contained. No observation, response time or sequence is fabricated |
| Any order's `fill_verification` | Kept as stored. `PROVISIONAL` stays `PROVISIONAL` until the order is terminal and Section 8.4 applies | Recovery does not verify fill quantities |

After these steps:

1. The kill switch stays engaged if it was engaged at crash time.
2. An attestation stays valid only if no placement or cancel attempt has a `started_jseq` greater than its `recorded_jseq` (Section 8.6).
3. `daily_state` follows Section 8.8. Start-of-day equity is never guessed.
4. Journal corruption (`PRAGMA integrity_check` fails) → refuse to start.
5. The startup gate (Section 4.2) stays closed while:
   - any order is UNKNOWN;
   - any bound non-terminal order has not been observed in a `CONTROLS_PRESENT` read;
   - the absence conditions in Section 8.6 lack a valid attestation.

**What crash recovery cannot guarantee:**

- that an interrupted placement did or did not reach Angel;
- that a broker order matching its attributes is ours;
- that no other activity happened while we were down.

Each of these is left to operator review of broker evidence.

**Backups:** use the SQLite online backup API at end of day. Retention is decision D11.

---

## 10. Failure scenarios

| # | Scenario | Detection | Behaviour |
|---|---|---|---|
| 1 | `placeorder` timeout / reset | Transport exception | UNKNOWN, halt entries, reconcile (Section 8.3); no retry |
| 2 | `placeorder` HTTP 500 | Status code | UNKNOWN (may be a rejection or a post-send failure) |
| 3 | `placeorder` 502 "unanswered" | Status / message | UNKNOWN |
| 4 | Late acknowledgement: order appears minutes later | Reconciler flags a candidate | Stays UNKNOWN until the operator binds it (Section 8.3); then the observed state |
| 5 | Order never reached Angel | Zero candidates | Stays UNKNOWN; operator confirms via the Angel UI (Section 8.3, D9) |
| 6 | Partial fill, then remainder cancelled at EOD | Trade-book delta; status `cancelled` | PARTIALLY_FILLED → CANCELLED with the observed partial fills. Fill quantity is `UNVERIFIED` (Section 8.4): positions UNRECONCILED, entries and strategy exits blocked, protective sells capped at the provable lower bound, until an authenticated operator action records the quantity |
| 7 | Book read returns success + empty during Angel error (F-M21-01) | `EMPTY` class; no positive control | Never trusted without attestation (Section 8.6); no conclusions drawn; gate stays closed |
| 8 | Angel session expired (daily, about 03:30 IST or earlier) | Errors or untrusted empties; `ping` may still pass | Halt entries; alert owner to log in through the UI; reconcile after |
| 9 | Analyzer↔Live mismatch, unexpected mode change, or mode cannot be established | Pre-write, post-write or periodic mode check | **Mode safety incident** (Section 6.6). All automatic writes are halted; unbracketed orders become UNKNOWN; the operator checks the real Angel account directly. A real order may already have been sent. A change and change-back between checks may go undetected (residual; D23) |
| 10 | Proxy or OpenAlgo down | Connection refused before send | No `placeorder` in flight → REJECTED_BEFORE_SEND **only if** connect fails (no bytes sent). Otherwise UNKNOWN |
| 11 | Our process crashes after send, before reply | `placement_attempts.completed_utc_us IS NULL` | UNKNOWN on restart; slot held |
| 12 | Our process down with an open position | Watchdog on restart; no stop protection meanwhile | Startup reconcile; operator; Angel MIS auto square-off as last resort |
| 13 | Data feed stale with an open position | Tick age > `max_tick_age` | Flatten attempt + alert; entries blocked |
| 14 | Cancel request lost | Non-200 / transport | Cancel outcome unknown; resend only with linked retry evidence (Section 8.7), ≤ 3 attempts; otherwise operator |
| 15 | Exit rejected (e.g. circuit limit, RMS) | Order book `rejected` | Position remains; alert; retry only with a new `order_id` after a fresh risk decision and operator policy (D12) |
| 16 | Foreign order or position (manual trade) **observed** in a returned row | Reconciler | HALT_NEEDS_OPERATOR. Unobserved foreign activity cannot be detected in-band (Section 8.6, D20) |
| 17 | Over-fill, trade-book decrease, changed or missing trade rows | Section 8.4 acceptance rules | HALT_NEEDS_OPERATOR; increments not applied |
| 18 | Duplicate WS order-update or missed WS update | — | No effect: WS is only a hint; books are the primary evidence |
| 19 | Unmapped raw status string | Mapper | HALT; record `raw_status` |
| 20 | API key leaked | — | Rotate (Sections 6.2, 6.3); review OpenAlgo logs; the proxy limits its blast radius to the allow-list |
| 21 | Journal disk full / corrupt | SQLite error / integrity check | Refuse new orders (write-ahead fails before send); refuse start if corrupt |
| 22 | Clock skew between host and broker | Book timestamps vs `placement_attempts.started_utc_us` | Broker timestamps are stored verbatim, not normalised until Q5, and used as operator evidence only, never for automatic matching (Section 8.3). NTP required on host (Q11) |
| 32 | Host clock steps backwards, or a timestamp/sequence value is missing, malformed or out of range | Canonical-time CHECKs and triggers (Section 9) | Ordering of our events uses `jseq`, so it is unaffected by clock steps. A `jseq` / `utc_us` disagreement or an invalid value rejects the evidence or row. Cancel retries do not proceed; the operator decides |
| 33 | Crash or timeout during a book read | `book_reads.outcome` left `PENDING` (crash) or closed `NO_RESPONSE` (timeout) | Crash: recovery marks it `INTERRUPTED` (Section 9). Either way `received_*` stays NULL, no observation exists, and the read is never evidence. A new read with a new `requested_jseq` is needed |
| 23 | OpenAlgo upgrade changes behaviour | Pinned SHA; conformance suite | No upgrade without re-audit + owner approval |
| 24 | Two order commands for one instrument at the same time | Slot primary-key conflict (Section 8.1.1) | Second refused locally; never sent |
| 25 | Funds read returns `success` with `{}` or zeros (F-M21-10) | Trusted-funds rule (Section 8.8) | Untrusted; no start-of-day equity → no entries; stale snapshot after 60 s blocks risk-checked orders |
| 26 | OpenAlgo database reset or restored (defaults to Live) | First-boot rule C7 | Our service stays stopped until the mode is set to Analyzer and confirmed before broker login |
| 27 | Owner UI listener left open | Proxy status (D5) | New entries blocked until it is closed |
| 28 | Crash during a cancel | `cancel_attempts.completed_utc_us IS NULL` | Attempt marked `INTERRUPTED`; order stays CANCEL_PENDING; further cancel only with linked retry evidence (Section 8.7) |
| 29 | Book read returns rows but the dataset may be incomplete (malformed rows skipped, no completeness indicator) | Always; property (3) cannot be established | Returned rows used as observations only; absence never inferred; decisions needing absence require attestation (Section 8.6) |
| 30 | Trade book and position book both omit the same new fill | Not detectable in-band | Order stays `PROVISIONAL` or becomes `UNVERIFIED` (Section 8.4); entries blocked; exits limited to the provable lower bound; flatten complete only with attestation |
| 31 | Operator command with a forged identity (from a strategy, AI tool or automated component) | Peer credentials, allow-list, second factor, capability-guarded constructor (Section 8.9) | Rejected and logged. **Not enforced until Section 8.9 is implemented** (prerequisite) |

---

## 11. AGPL-3.0 review requirements (⚖️ not a legal conclusion)

This section lists questions for qualified counsel. **It does not conclude anything.**

Current design posture, which reflects M0 recommendations:

- OpenAlgo is run unmodified at a pinned SHA, as a separate process or container.
- Our code talks to it only over HTTP and WebSocket.
- Our code never imports OpenAlgo modules and is not offered to third parties.

Questions for counsel:

| # | Question |
|---|---|
| L1 | Does HTTP/WebSocket-only interaction between our separate program and unmodified OpenAlgo keep our code outside AGPL obligations? |
| L2 | Does building a container image locally from the unmodified source, used only by the owner, count as "conveying"? |
| L3 | Does a compose override (port mapping, environment) count as a modification of OpenAlgo? (The design avoids changing any OpenAlgo file.) |
| L4 | What are the obligations if OpenAlgo is ever reachable by anyone other than the owner (AGPL §13)? The design forbids this |
| L5 | Is it acceptable for our offline test mock (M2.3) to reproduce OpenAlgo's REST field names and status codes from the audit? The design writes the mock from our own documentation, without copying code |
| L6 | Licence and provenance of the vendored `broker/angel/streaming/smartWebSocketV2.py` (M0: unverified) |
| L7 | If we contribute a fix upstream (e.g. #2317), what are the contribution terms? |
| L8 | Separately from the licence: SEBI retail-algo obligations for API orders through Angel (static IP, Algo-ID, OPS thresholds), and the placeholder client-IP headers (M0 F-ANG-10) |

---

## 12. New findings from M2.1 source verification

Read-only static findings at `1f25584`. They are **not** in the M0 reports.

| ID | Finding | Location | Severity | Confidence |
|---|---|---|---|---|
| F-M21-01 | Book services treat only `status == "error"` as failure. Angel errors use boolean `status: false`. Mappers turn missing or null `data` into an empty list, so **a failed read can come back as `success` with zero orders or positions** | `services/orderbook_service.py` L151; `services/positionbook_service.py` L126; `services/tradebook_service.py` L115; `broker/angel/mapping/order_data.py::map_order_data`, `map_trade_data` | **High** (for reconciliation and flatten) | Confirmed (code); Angel's exact error envelope Partially confirmed |
| F-M21-02 | Our `strategy` field is not forwarded to Angel. Angel's `ordertag` (generated by OpenAlgo) is not in the REST order book. **No client reference is available for correlation** | `broker/angel/api/order_api.py` L190–211; `transform_order_data` | High | Confirmed |
| F-M21-03 | The trade book has **no trade/fill id** | `transform_tradebook_data` | Medium | Confirmed |
| F-M21-04 | REST quotes carry **no exchange timestamp** | `broker/angel/api/data.py` L274–285 | Medium | Confirmed |
| F-M21-05 | `placeorder` HTTP 500 covers both an explicit Angel rejection and internal exceptions that may happen after send | `order_api.py` L252–254; `place_order_service.py` (exception branch) | Medium | Confirmed |
| F-M21-06 | Quantity and prices are floats in schemas; book prices are rounded to 2 dp | `restx_api/schemas.py` L28–41; `services/orderbook_service.py::format_order_data` | Low | Confirmed |
| F-M21-07 | API log stores `request_data` unredacted; at least one error path passes the raw request including `apikey`. Together with the Fernet-encrypted key in `openalgo.db` plus `.env`, OpenAlgo's stores and backups must be treated as secret-bearing (Section 6.3) | `database/apilog_db.py` L61–86; `restx_api/analyzer.py` (validation-error branch) | **High** (key exposure; no retention known) | Partially confirmed |
| F-M21-08 | Angel `cancel_order` has no exception handling, so a transport error becomes HTTP 500 "internal error" and the cancel outcome is ambiguous | `order_api.py` L495–504; `services/cancel_order_service.py` | Medium | Confirmed |
| F-M21-09 | The order-update WebSocket relay is best-effort (`gather(..., return_exceptions=True)`) and has no replay | `websocket_proxy/server.py` L1864–1890 | Low (as long as it is used only as a hint) | Confirmed |
| F-M21-10 | Angel `funds` returns `{}` when RMS has no `data`, and the service wraps it as HTTP 200 `success`. Parse errors and position-book errors are swallowed into `0.00` | `broker/angel/api/funds.py::get_margin_data`, `_get_realised_unrealised_pnl`; `services/funds_service.py` L75–77 | **High** (equity baseline) | Confirmed |
| F-M21-11 | The mode can also be changed by two UI routes and the Telegram bot, not only the REST toggle. **A fresh database defaults to Live** | `blueprints/auth.py` L1301; `blueprints/settings.py` L27; `services/telegram_bot_service.py` L90–92; `database/settings_db.py` | **High** | Confirmed |

---

## 13. Broker capability matrix (Angel One via OpenAlgo @ `1f25584`)

| Capability | Available | Our M2 use | Confidence |
|---|---|---|---|
| Login (client code + PIN + TOTP, per session, via UI) | Yes | Owner, manually | Confirmed (code) |
| Session expiry detection | No (daily expiry; no adapter detection) | Our halt-on-errors + owner re-login | Confirmed (absence) |
| Place MARKET / LIMIT, MIS / CNC | Yes | MARKET + MIS only | Confirmed (code); broker acceptance Unverified |
| Place SL / SL-M | Yes | **Not used** | Confirmed |
| Cancel NORMAL-variety order | Yes | Yes | Partially confirmed |
| Cancel SL / SL-M order | **Defective** (F-ANG-03, #2317) | **Not used** | Partially confirmed |
| Modify | Yes | Not used (M2) | Confirmed (code) |
| Client order reference / idempotency key | **No** (F-M21-02) | Attribute candidates listed for operator review only; never automatic (Section 8.3) | Confirmed |
| Ambiguity handling in OpenAlgo | Single immediate tag lookup, then 502 without tag | We treat it as UNKNOWN | Confirmed |
| Order book: status | Raw Angel strings | Mapped (Section 8.4) | Confirmed (code); string list **Unverified** |
| Order book: filled / pending qty | **No** | Use the trade book | Confirmed |
| Trade book with fill price/time | Yes, **no trade id** | Observed cumulative increments, no fabricated trade identities (Section 8.4) | Confirmed |
| Position book (net qty, avg) | Yes | Primary evidence for returned rows; not assumed complete | Confirmed |
| Funds | Yes: `availablecash`, `collateral`, `m2mrealized`, `m2munrealized`, `utiliseddebits` (strings). Failure can look like success (F-M21-10) | `available_cash` only, via trusted reads. Live SOD equity basis unresolved (D18); paper baseline per D21 (Section 8.8) | Fields Confirmed (code); semantics Partially confirmed |
| Quotes (LTP, bid/ask) | Yes, **no exchange timestamp** | Q3 | Confirmed |
| Historical candles | Yes | Optional | Partially confirmed |
| Market-data WebSocket | Yes | Possible tick source with timestamps | Partially confirmed; timestamp field **Unverified** |
| Order-update WebSocket (filled/pending qty) | Yes | Hint only | Confirmed (code); runtime **Unverified** |
| Distinguish EXPIRED | No | Recorded as CANCELLED | Confirmed |
| Empty vs failed book read | **Not distinguishable in-band** (F-M21-01) | Positive controls; operator attestation; fail closed (Section 8.6) | Confirmed (code) |
| Book completeness indicator (record count, pagination, sequence) | **None found**; malformed order rows are silently skipped (`order_data.py` L131) | Completeness never assumed (Section 8.6) | Confirmed (code); API guarantee **Unverified** (Q19) |
| Closed intraday position kept as zero-quantity row | Relied on by OpenAlgo's own funds code | Flatten verification (Section 8.6) | Partially confirmed (Q18) |
| Global mode flag changeable by API, UI, Telegram | Yes; default Live | Denied or controlled (Section 6.6) | Confirmed |
| Close all / cancel all | Exists, **unsafe** | **Denied** | Confirmed |
| Analyzer↔Live toggle via API key | Exists, **unsafe** | **Denied** | Confirmed |
| Rate limits (Angel) | Unknown; OpenAlgo 10 orders/s | Proxy cap of 2 writes/s | Angel: **Unverified** |
| Static IP / Algo-ID compliance | Not handled; placeholder headers | Owner/legal (L8) | **Unverified** |
| MIS auto square-off time and charges | Broker-side | Last-resort only | **Unverified** |
| Market-order protection / conversion at Angel | Unknown | Q10 | **Unverified** |

---

## 14. Open technical questions

All of these are to be answered in M2.5 unless noted otherwise.

| # | Question |
|---|---|
| Q1 | Exact Angel error envelope(s) for expired token, rate limit and RMS rejection, and whether book reads really return `success` + empty on error (F-M21-01) |
| Q2 | OpenAlgo symbol format for NSE cash equities, and the master-contract refresh time and failure behaviour |
| Q3 | Source of exchange-timestamped ticks: does the market-data WebSocket carry an exchange timestamp through the proxy? If not, do we accept receipt-time staleness (weaker) or block trading? |
| Q4 | Exact raw order-status strings Angel returns, including transitional and AMO states |
| Q5 | Format, timezone and precision of `updatetime` and `filltime`; relation to order creation; host/broker clock skew. Informs operator evidence only; not used for automatic matching (Section 8.3) |
| Q6 | How long after a lost placement response does the order appear in the order book? (Calibrates D9) |
| Q7 | Meaning of each Angel RMS field and of OpenAlgo's derived `availablecash`; which candidate value matches account equity on the broker statement. This is the evidence needed for D18 (Section 8.8) |
| Q8 | Response shape when the Action Center (semi-auto) is on. Should a startup check assert `order_mode == auto`, and is there an API to read it? |
| Q9 | Sources of 429 and whether each one guarantees not-sent |
| Q10 | Angel's handling of MARKET orders (protection or conversion to limit), freeze quantities, circuit-limit rejections |
| Q11 | Host time-sync requirement (NTP) and acceptable skew |
| Q12 | Whether API-key rotation takes effect immediately (M0 SEC-6) |
| Q13 | Behaviour of `orderbook` / `tradebook` in Analyzer Mode versus live. Conformance tests in Analyzer cover plumbing only |
| Q14 | Docker egress restriction method on this host, and Angel's host list |
| Q15 | Does OpenAlgo offer retention or purge settings for `logs.db` and other log stores? Does it tolerate a removed or rotated `logs.db`? |
| Q16 | Is there any upstream way to make a gateway instance unable to change mode, for example a configuration lock? (Section 6.6) |
| Q17 | Does the Angel One app or web show the `ordertag` for API orders? (Operator evidence, Section 8.3) |
| Q18 | Does Angel keep closed intraday positions as zero-quantity rows all day? How do live books behave on errors? Needs a read-only live session (D17); Analyzer Mode cannot answer this |
| Q19 | Does Angel or OpenAlgo provide any guarantee or indicator that a book response is complete (record count, pagination, sequence)? Without one, completeness is never assumed (Section 8.6) |
| Q20 | How does OpenAlgo's sandbox set, reset and report paper capital in `funds`? (Paper-baseline validation, D21) |

---

## 15. Owner decisions required

| # | Decision | Proposed default |
|---|---|---|
| D1 | Accept pinning to commit `1f25584` (not a tag), built locally | Accept |
| D2 | API-key file location and OS user | `~/.config/nse-trading-bot/secrets/openalgo_api_key`, `0400`, service user |
| D3 | Separate OS user / process for strategies before live | Required before live; not in M2 |
| D4 | Claude Code (and other AI tools) deny rules for secret and OpenAlgo paths | Yes |
| D5 | Proxy implementation: nginx vs our own small stdlib proxy | Our own (≈150 lines, testable, header marker). nginx acceptable |
| D6 | Add `BrokerEnvironment.GATEWAY_PAPER` and allow it in `ExecutionService` (M2.3/M2.5 code change) | Yes, Analyzer only; a `LIVE` executor stays refused. This is a configuration control, not a technical guarantee against the mode race (Section 6.6) |
| D7 | The constant `strategy` tag sent to OpenAlgo | `nse-trading-bot` |
| D8 | Prohibit manual trading on the Angel account while the bot runs; foreign orders halt the bot | Yes |
| D9 | Can **any** UNKNOWN (with or without candidates) ever be resolved automatically, and under which preconditions (Section 8.3)? | No: operator-only for all UNKNOWN in M2 |
| D10 | Accept synthetic stops, with no protection while our process is down, until #2317 is fixed and verified | Required decision before any paper soak |
| D11 | SQLite for the journal (vs PostgreSQL 16), file location, backup retention | SQLite; `~/.local/share/nse-trading-bot/`; 30 days |
| D12 | Exit-rejection policy: automatic re-attempt with a new `order_id`, or operator only | Operator only in M2 |
| D13 | Market-data source for risk decisions (Q3) | WebSocket with exchange timestamp if available; else block |
| D14 | Engage counsel on Section 11 (L1–L8) before any live use | Yes |
| D15 | OpenAlgo data-store policy: rotation schedule, log purge at rotation, backup encryption and retention (Section 6.3) | Monthly rotation plus on any suspected exposure; purge at rotation; encrypted backups kept 30 days |
| D16 | Funding guard during paper phases (Section 6.6, C9) | Owner's choice; not a substitute for C1–C8 |
| D17 | Authorise a later read-only live session (proxy profile with no write paths) to answer Q1 and Q18 | Before M2.6 ends, separately authorised |
| D18 | **Which broker-reported field, or which independently calculated value, defines start-of-day account equity?** Also: whether pledge `collateral` counts, the SOD plausibility tolerance, any m2m cross-check tolerance, and whether an operator may enter SOD manually | **None proposed. Unresolved.** Evidence outstanding (Section 8.8, Q7). Blocks any risk-checked **live** order. Does **not** block Analyzer-Mode paper tests, which use D21 |
| D19 | Should strategy exits be exempt from a stale account snapshot? (M1 blocks them) | No change; operator flatten is the path |
| D20 | Intraday entries when absence of foreign activity cannot be proven: (a) a fresh attestation before every entry, or (b) session-start attestation plus D8 plus presence-based detection, with the residual risk accepted (Section 8.6) | **Unresolved.** M2.4 implements (a) until decided |
| D21 | Paper baseline for Analyzer Mode: the `paper_start_of_day_equity` value, its validation rule against sandbox funds, and acceptance of sandbox-view attestations for paper only (Section 8.8) | **Unresolved.** Required before risk-checked paper orders in M2.5 and M2.6. Has no bearing on D18 |
| D22 | Operator authentication: dedicated operator OS account(s), allow-list ownership, second factor (TOTP) yes or no (Section 8.9) | Proposed: dedicated account + TOTP. **Unresolved.** Implementation is a prerequisite for M2.5 |
| D23 | Analyzer/Live race (Section 6.6): accept the residual risk that a real Angel order may be placed during M2.5/M2.6 if the global flag changes, with C1–C9 and the incident procedure; **or** require technical isolation demonstrated before any logged-in Angel session is used | **No default proposed. Unresolved.** Required before M2.5 uses a logged-in Angel session |

---

## 16. Implementation boundaries: M2.2 to M2.6

Each milestone needs **separate, explicit owner authorisation**. None of them is authorised now.

None of them is **intended** to send live orders. However, OpenAlgo's Analyzer/Live mode is a global, changeable flag, so the design **cannot technically guarantee** that no real order reaches Angel during M2.5 or M2.6 (Section 6.6, D23). Live trading remains prohibited.

| Milestone | In scope | Explicitly out of scope | Exit criteria |
|---|---|---|---|
| **M2.2 Persistence and recovery (offline)** | SQLite journal (Section 9) with every listed constraint and trigger; write-ahead placement and cancel attempts; instrument slots and single-process lock (8.1.1 P2/P3/P5); attestations, book-read, order- and trade-observation and operator-action tables; persistent kill switch; `daily_state` storage only (no SOD basis, D18); crash recovery per Section 9 (interrupted placement → UNKNOWN; interrupted cancel → `INTERRUPTED`; interrupted book read → `INTERRUPTED`, never an observation); write-ahead `book_reads` with immutable request sequences; the global journal sequence allocator with the `jseq_allocations` registry; `RECOVERING` gate; tests with temp DBs | Any HTTP, OpenAlgo, broker, credentials | All M1 tests pass; a constraint-violation test per invariant, including every "Required direct constraint tests" item in Section 9 (`book_reads` response-field nullability and the global journal sequence); crash-at-every-step tests; slot tests; no network (guard) |
| **M2.3 OpenAlgo adapter vs offline contract fake** | Adapter (Sections 5, 7, 8.2), strict parsers, `BookRead` with the Section 5 sequence semantics (write-ahead request record before send; response record only on a response). Its caller-facing `outcome` is only `RECEIVED` or `NO_RESPONSE`, distinct from the four-state `book_reads.outcome` lifecycle, `Secret` wrapper, injected transport (no sockets); fault-injection fakes written from this document | Real OpenAlgo; real HTTP; installing an HTTP library (stdlib only) | Every row of Sections 8.2 and 10 covered by a test; key never appears in logs (test) |
| **M2.4 Reconciler, cancel and flatten (offline)** | Sections 8.1.1 (P1/P4), 8.3–8.9: evidence packs and operator-only UNKNOWN resolution, read classification and attestation, cumulative increments with anomaly halts, verified cancel and flatten, synthetic stops, stale-feed watchdog, funds trust; start-of-day capture rules with injected test values only (live basis blocked on D18); fill-quantity verification and lower-bound exits (Section 8.4); cancel-retry evidence (Section 8.7); operator-command authorisation with an injected test authenticator (Section 8.9); D20 option (a); startup gate, mode pre/post/poll checks | Real broker; resting SL; `closeposition` / `cancelallorder`; any automatic UNKNOWN resolution | Simulated scenarios 1–33 pass; flatten never reports success without verified zero; no code path resolves UNKNOWN, verifies a fill quantity or resets the kill switch without an `operator_actions` record from the (test) authenticator |
| **M2.5 Network-isolated OpenAlgo deployment, intended for Analyzer Mode only** | Build from pinned SHA; compose override (no published ports); proxy (Section 6.5) with deny tests; egress limits; owner logs in to Angel; key file; **conformance suite in Analyzer Mode**; first-boot rule C7; UI-listener controls C2/C3; answer Q2–Q17 and Q20 where possible (Analyzer books are sandbox, so Q1/Q18 stay open). Risk-checked **paper** orders only after D21 is approved; D18 is not required. Live orders are **out of scope and not intended**, but are **not technically impossible**: see the Section 6.6 residual risk and incident procedure. **Prerequisites:** D23 decided before a logged-in Angel session is used; operator authentication (Section 8.9, D22) implemented and tested before the gateway is connected | **Live mode**, analyzer toggle, real orders, AI access to keys, internet exposure | Proxy deny tests pass; mode checks and the mode-incident procedure exercised **without** changing the mode (fault injection plus tabletop review); conformance report; open questions updated |
| **M2.6 Paper soak (intended Analyzer Mode only) and live-readiness review** | Multi-week supervised soak through the full stack in Analyzer Mode, using the D21 paper baseline. This is intended paper-only operation with the Section 6.6 residual mode-switch risk, not guaranteed isolation; daily reconciliation reports; incident log; go/no-go package for a live micro-pilot (M3) | Live orders; changing risk limits without owner approval; treating Analyzer P&L as performance evidence (M0 AN-1) | Owner review of soak results, unresolved risks and counsel feedback |

**Before any live order (M3, not designed here):** owner-approved risk limits; D3, D8, D10, D14, D18, D20, D22 and D23 resolved (D21 is paper-only and does not count); #2317 status re-checked; a supervised micro-pilot plan.

---

## 17. M1 impact

- **No blocking issue found in M1.** M1's FSM, UNKNOWN handling, single-use request ids, duplicate-fill rule and risk gate fit this design.
- **Non-blocking gaps** for later milestones:
  - `list_order_reports()` / `get_positions()` cannot express failed or untrusted reads (Section 5).
  - `BrokerEnvironment` lacks a gateway-paper value.
  - `MarketTick.exchange_timestamp` cannot be filled from REST quotes (Q3).
  - Reconciliation compares quantity only.
  - `OpenAlgoConnectionSpec.base_url` default `http://127.0.0.1:5000` should point at the proxy port in M2.5.
  - M1's `duplicate_order` / `open_positions` checks evaluate a snapshot. They are not a concurrency guarantee (Section 8.1.1).
  - `ReconciliationResolution` has no operator-identity field. M2.4 adds a reference to the authenticated `operator_actions` row (Section 8.9). Free text is never treated as identity.
- **No M1 code was changed in any M2.1 revision.**

---

## 18. Revision history

### Revision 2 (2026-11-18): owner review corrections

| # | Section(s) | Correction | Reasoning |
|---|---|---|---|
| 1 | 8.6 (rewritten); 4.2; 8.7; 13; failure row 7 | Withdrew "an empty read is OK if the journal expects zero". Added four read classes, **positive controls**, an evidence table (E1–E5) and operator attestation (E3 with E2) as the only basis for trusting an empty read. Everything else fails closed | The journal only knows our own actions. It cannot vouch for manual, wrong-mode or broker-generated activity, so agreeing with it is not independent evidence |
| 2 | 8.3 (rewritten); failure rows 4–5; D9; Q5, Q17 | **Operator-only resolution** for every UNKNOWN. The reconciler only builds evidence packs. Documented the absence of a client reference and the limits of `updatetime` / `filltime` | Attributes are not unique. Broker timestamps are last-update times on an unsynchronised clock, with unverified format. Absence cannot be proven in-band |
| 3 | 9 (schema, constraints, recovery); 4.1; 8.1 | Replaced `submissions` with `placement_attempts` (PK `order_id`) and `cancel_attempts` (≤ 3, numbered without gaps, one outstanding, resend needs a trusted read). Added append-only triggers and other uniqueness constraints | Multiple cancels must be recordable without weakening the one-placement invariant |
| 4 | 8.1, new 8.1.1; 9; 16; failure row 24 | One in-flight order per instrument is now an **explicit** invariant: a single command loop, a durable instrument slot, a single-process lock, exits and flatten through the same slot, and a test list | `max_open_positions` limits instruments, not orders. M1's snapshot checks are not atomic |
| 5 | 6.2; new 6.3; 12 (F-M21-07 raised to High); D15; Q15 | OpenAlgo DBs, logs, container logs and backups classified as secret-bearing. Documented key exposure (plaintext in `logs.db`; recoverable from `openalgo.db` + `.env`), access restrictions, retention and rotation. Removed any implication that our redaction protects OpenAlgo's logs | Our controls do not reach inside OpenAlgo |
| 6 | New 6.6; 4.1; 6.4; 12 (F-M21-11); D16; Q16; failure rows 9, 26, 27 | Analyzer threat model: all mode-change paths (API, two UI routes, Telegram, DB, **default Live on a fresh DB**), deployment controls C1–C9, pre/post/poll detection, and an explicit statement that the race is narrowed, **not removed** | Revision 1 understated the UI path and implied the per-order check closed the gap |
| 7 | 8.4 (rewritten); 8.5; 9; 13; failure row 17 | Trade rows treated as an unordered multiset. **No fabricated trade identities.** Fills recorded as observed cumulative increments with explicit acceptance rules (monotonic, bounded, position-book corroboration) and halt conditions for duplicate-looking, reordered, incomplete and changed rows | Without a trade id, duplicates and genuine identical fills cannot be told apart. The design must not guess |
| 8 | New 8.8; 4.2; 7; 9; 12 (F-M21-10); 13; D18, D19; Q7; failure row 25 | Defined trusted funds reads, start-of-day equity (once per day, while verified flat, plausibility-checked), intraday equity from our ledger, and behaviour for missing or untrusted funds, mid-day restarts, deposits and Analyzer Mode | `funds` can return `success` with `{}` or zeros. Start-of-day equity drives the daily-loss limit and must never be guessed |

**New source checks in this revision** (read-only, at `1f25584`):

- the UI toggle routes (`blueprints/auth.py` L1301, `blueprints/settings.py` L27);
- the Telegram mode setter;
- the Live default in `database/settings_db.py`;
- funds failure handling in `broker/angel/api/funds.py` and `services/funds_service.py`;
- M1's `duplicate_order` / `open_positions` checks in `src/trading_bot/risk/engine.py`.

**Unresolved risks after revision 2:**

- **Mode-change race (Section 6.6):** reduced, not eliminated, while OpenAlgo has a global mutable flag (Q16).
- **Empty-book ambiguity (F-M21-01):** handled by failing closed and by operator attestation. That makes operations depend on the operator, and live behaviour cannot be verified in Analyzer Mode (Q1, Q18, D17).
- **Operator-only UNKNOWN resolution:** halts can last as long as the operator takes to respond. No automation until preconditions exist (D9).
- **Trade-book duplicates:** an identical duplicate row within the order quantity is caught only through position-book corroboration. If both books were wrong consistently, it would go undetected.
- **OpenAlgo log retention (Q15):** unknown. API keys may stay on disk indefinitely, so rotation and purge depend on owner procedure (D15).
- **Funds semantics** (`availablecash` as the equity basis, Q7/D18) are partially confirmed only.
- **Synthetic stops** give no protection while our process is down (D10). Unchanged.
- All **Unverified** items in Sections 7, 13 and 14 still need M2.5 or later verification.

**Implementation status:** none. No source code, SQLite, adapter, proxy or reconciler was written. No network access, package installation, credential access or broker connection. OpenAlgo and its audit reports were only read.

### Revision 3 (2026-11-18): consistency corrections

Revision 2 entries above are kept as history. **Where they conflict with Revision 3, Revision 3 applies.** In particular:

- the Revision 2 read classes `NON_EMPTY_COMPLETE` / `NON_EMPTY_INCOMPLETE` are replaced;
- the Revision 2 key `placement_attempts` PK = `order_id` is replaced;
- the Revision 2 start-of-day value of `availablecash` is withdrawn.

| # | Section(s) | Correction | Reasoning |
|---|---|---|---|
| 1 | 8.2, 8.3, 8.5, 3, 4.2, 8.1, 8.1.1, 9 (constraint), 10 (rows 4, 22), 13 | Candidate count can never trigger a transition. The 500-row wording "resolves quickly through the order book" is removed. Leaving UNKNOWN requires an operator, enforced by a trigger on `order_events`. No time-window matching | Attribute matching cannot identify our order. Only an operator with broker evidence can |
| 2 | 8.6, 4.2, 8.5 | The journal-consistency rule is removed from the body text. Empty reads are never accepted because the journal expects zero. Absence needs operator attestation plus session liveness; otherwise the state is unverified and the system fails closed | The journal cannot see activity we did not cause |
| 3 | 9 (single canonical table list), 4.1, 8.1, 8.1.1, 8.3 | One definition per table. `placement_attempts` has its own `placement_attempt_id` and `UNIQUE(order_id)`; `cancel_attempts` has `cancel_attempt_id`. The inline `instrument_slots` definition in 8.1.1 now refers to Section 9. `order_events.resolved_by` folded into its table. `sent_at` references replaced by `started_at` | Removes duplicate and stale definitions; every attempt has an identity; the one-placement invariant is kept |
| 4 | 9 (crash recovery), 4.2, 8.1.1 P5, 10 (row 28) | Recovery handles placements and cancels separately: an interrupted placement becomes UNKNOWN; an interrupted cancel is marked `INTERRUPTED` while the bound order stays CANCEL_PENDING. Placement completion and the order transition are atomic. A list of what recovery cannot guarantee is added | Revision 2 turned every bound CANCEL_PENDING order into UNKNOWN, and did not state its limits |
| 5 | 8.6 (three properties, new read classes), 5, 8.4, 8.5, 8.7, 9 (`book_reads`), 10 (rows 16, 29), 13, Q19, D20 | Endpoint success, positive-control presence and completeness are separated. `NON_EMPTY_COMPLETE` is replaced by `CONTROLS_PRESENT`, which never implies completeness; `COMPLETE` is not assignable in M2. Absence is never inferred from a broker book. Intraday absence of foreign activity becomes owner decision D20 | No completeness indicator exists, and malformed rows are silently dropped (`order_data.py` L131) |
| 6 | 8.8, 9 (`daily_state.sod_basis` + CHECK), 15 (D18), Q7, 16 | `availablecash` withdrawn as the equity basis. D18 restated as the exact open question, with candidates, outstanding evidence and no default. No implementation-ready daily-loss calculation. D18 blocks any risk-checked order through the gateway | Cash and equity are different. The derivation of `availablecash` is empirical, not broker-documented |
| 7 | 2, 3, 4.1, 6.5, 6.6, 7, 10, 13, 16, 17 | Wording that called broker books "truth" changed to "primary evidence, never assumed complete". The capability-matrix "correlate by attributes" is removed. M2.2–M2.6 scope updated for D18, D20 and the recovery rules | Cross-document consistency |

**New source check in this revision** (read-only, at `1f25584`): `broker/angel/mapping/order_data.py` L131 silently skips malformed order rows; no count or pagination field was found in the Angel order API code.

**Unresolved after revision 3:**

- **Owner decisions:** D18 (start-of-day equity basis) and D20 (intraday foreign-activity policy) are open, as are all other D-items in Section 15, which have proposed defaults but are not approved.
- **Mode-change race (Section 6.6):** reduced, not eliminated.
- **Dataset completeness:** cannot be established (Q19). Correctness rests on operator attestations and presence-based detection.
- **Operator dependence:** every UNKNOWN and every absence decision needs an operator.
- **Not observable in Analyzer Mode:** live book behaviour (Q1, Q18) needs a separately authorised read-only live session (D17).
- **Synthetic stops:** no protection while our process is down (D10).
- **Trade-book duplicates:** detected only through position-book corroboration.

**Implementation status:** none. Documentation only. No source code, database, adapter, proxy or reconciler. No network, installation, credential or broker activity.

### Revision 4 (2026-11-18): safety and milestone consistency

Earlier entries are history. **Where they conflict with Revision 4, Revision 4 applies.** In particular:

- Revision 3's statement that a database trigger "enforces" operator-only resolution is withdrawn. The trigger only *links* the transition to an audit record; authentication is Section 8.9 and is not yet implemented.
- Revision 3's statement that D18 "blocks any risk-checked order through the gateway" now applies to **live** orders only.
- `order_events.resolved_by` and `cancel_attempts.preceding_read_id` are replaced by `operator_action_id` and `retry_evidence_id`.

| # | Section(s) | Correction | Reasoning |
|---|---|---|---|
| 1 | 8.8 (new paper-baseline block), 9 (`daily_state` CHECKs), 13, 14 (Q20), 15 (D18 scoped to live; new D21), 16 (M2.5, M2.6, M3 line) | Paper baseline (D21) for Analyzer Mode, with its own validation, scope guard and explicit limits. Live D18 stays unresolved and still blocks live risk-checked orders. The paper baseline neither implies D18 nor relaxes any live safeguard. The schema forbids a basis on non-paper rows until a D18 migration | M2.5 and M2.6 paper tests must not depend on, or pretend to settle, the live equity question |
| 2 | 8.7, 9 (new `order_observations`; `cancel_attempts.retry_evidence_id`; trigger), 10 (rows 14, 28) | Cancel retries need an order-book `CONTROLS_PRESENT` read containing the exact `broker_order_id` with an open status, newer than the previous attempt, linked to the attempt and single-use. Anything less blocks the retry and requires the operator | A read that contains *some* controls says nothing about the target order's current state |
| 3 | New 8.9; 3 (new "Operator console" row); 4.2; 8.2; 8.3; 8.6 (E3); 9 (`operator_actions`; `operator_action_id` links; triggers); 10 (row 31); 15 (D22); 16; 17 | Operator authentication specified: Unix socket with peer credentials, an allow-list not writable by the service, dedicated operator OS accounts separate from AI tools, an optional TOTP second factor, and a capability-guarded command constructor. It is marked as an **unimplemented prerequisite** for M2.5. The database role is stated as linking and auditing, not authenticating | A non-null text field or trigger cannot authenticate a human |
| 4 | 8.4 (new fill-quantity verification, position status, provable lower bound, safe-behaviour table), 8.1.1, 4.2, 8.5, 8.6 (flatten row), 8.7 (exit, flatten), 9 (`orders.fill_verification`), 10 (row 30), 16 | Both books omitting the same activity is addressed explicitly. Agreement is consistency, not proof. An order is `VERIFIED` only by its own `complete` status with a matching total, by `rejected` with no fills, or by an authenticated operator action. Otherwise entries are blocked, strategy exits are blocked when `UNVERIFIED`, protective sells are capped at the provable lower bound, and flatten completion needs an attestation | No completeness guarantee exists, so fill and position quantities must not be assumed |
| 5 | Whole document | Re-read; term searches (Section 18 report) | Consistency |

**Unresolved after revision 4:**

- **D18** (live equity basis), **D20** (intraday foreign-activity policy), **D21** (paper baseline) and **D22** (operator authentication) are open.
- **All other D-items** have proposed defaults that are not approved.
- **Operator authentication** is designed but not implemented; it is a prerequisite for M2.5.
- **Cancelled orders** can never be fill-verified in-band, so every cancelled order needs an operator action.
- **Sandbox paper capital** behaviour is unverified (Q20).
- All earlier residual risks remain: the mode-change race, completeness (Q19), operator dependence and synthetic stops (D10).

**Implementation status:** none. Documentation only.

### Revision 5 (2026-11-18): mode-race honesty and canonical time

Earlier entries are history. **Where they conflict with Revision 5, Revision 5 applies.** In particular:

- Revision 4's M2.5 wording "no live order is possible" is withdrawn.
- Timestamp column names in earlier entries (`started_at`, `completed_at`, `at`) are superseded by the canonical `*_utc_us` / `*_jseq` columns.

| # | Section(s) | Correction | Reasoning |
|---|---|---|---|
| 1 | 6.6 (C8 wording; detection bullets; new "Intended operating mode versus technical guarantee"; new "Mode safety incident"), 4.1, 8.7 (flatten suspended during an incident), 8.8 (LIVE-refusal and paper-baseline wording), 10 (row 9), 15 (D6 wording; new D23), 16 (preamble; M2.5 and M2.6 titles, scope, prerequisites and exit criteria; M3 line) | Intended mode (Analyzer only) is separated from technical guarantee (none). Every "live order impossible" claim is removed or qualified. A detected mismatch, unexpected change or failure to establish the mode is a critical incident: halt all automatic writes, keep unbracketed orders UNKNOWN, reconcile with available evidence, check the real account directly in Angel's app, and require an authenticated operator. The post-write check is described as detection only. New D23 (unresolved): accept the residual risk or require demonstrated isolation | The global flag can change between our check and OpenAlgo's submission; no implemented mechanism prevents a real order |
| 2 | 9 (new "Canonical time" rules; `journal_sequence` table; `*_utc_us` / `*_jseq` columns; broker `broker_time_raw`; canonical-time constraint row; cancel-retry trigger), 5 (`BookRead` times), 8.3, 8.6 (attestation invalidation and trading day), 8.7 (retry evidence item 4 and its rejection rule), 9 recovery rule 2, 10 (row 22; new row 32), 16 (scenarios 1–32) | Instants are INTEGER microseconds since the Unix epoch in UTC, range-checked. Strict ordering of our own events uses a single-writer `jseq`, with UTC as a second check that must agree. There is no text comparison of timestamps. Broker times are stored verbatim and not assumed to be UTC or IST. Durations use the monotonic clock within one run. `trading_day` is an Asia/Kolkata date. Missing, malformed, out-of-range or contradictory times are rejected, and cancel retries do not proceed | Text comparison of ISO-8601 values with different offsets does not establish chronological order |
| 3 | Whole document | Consistency review (see the final report) | — |

**Unresolved after revision 5:** D18, D20, D21, D22 and the new D23 are open; all other D-items have proposed defaults that are not approved. M2.2–M2.6 are not authorised. Live trading remains prohibited. Residual risks from Revision 4 stand. The Analyzer/Live race is now stated as having **no technical guarantee**.

**Implementation status:** none. Documentation only.

### Revision 6 (2026-11-18): `BookRead` / `book_reads` contract

| # | Section(s) | Correction | Reasoning |
|---|---|---|---|
| 1 | 5 (`BookRead[T]` row; new "`BookRead` sequence semantics" table and allocation steps) | `BookRead` now carries `read_id`, `book`, `outcome`, `requested_jseq` and `received_jseq`, with types and meanings identical to `book_reads`. `requested_jseq` is allocated and committed in a write-ahead transaction **before** the request is sent and never changed. `received_jseq` is allocated only when a response is recorded, is distinct from and greater than `requested_jseq`, and is never fabricated for an absent response | Section 5 and Section 9 disagreed. The cancel-retry rule depends on the request sequence |
| 2 | 9 (canonical time rule 2; `book_reads` row with `outcome` and nullability; `order_observations` / `trade_observations` parents; new constraints; cancel-retry trigger; crash recovery row), 8.7 (retry evidence items 4 and 5), 8.1.1 P1, 10 (new row 33), 16 (M2.2, M2.3, M2.4 exit) | Write-ahead and immutability constraints on request fields. Response fields exist only with a recorded response. Observations only come from `RECEIVED` reads. Cancel-retry evidence uses the persisted `requested_jseq` of the observation's original read, and a retrospective sequence cannot satisfy the trigger. Recovery closes a `PENDING` read as `INTERRUPTED` and fabricates nothing | Ordering proofs must rest on sequences recorded at the moment of the event |

All Revision 5 decisions are unchanged: the Analyzer/Live findings and incident procedure; D18 and D20–D23, all unresolved; UNKNOWN handling; incomplete-book handling; fill verification; exit and flatten rules; operator authentication; canonical UTC microseconds; and the M2.2–M2.6 boundaries (not authorised). Live trading remains prohibited.

**Implementation status:** none. Documentation only.

### Revision 7 (2026-11-18): response nullability, global sequence and outcome types

Earlier entries are history. Revision 6's statement that `BookRead` fields have "types and meanings identical to `book_reads`" is superseded for `outcome`; all other fields remain identical.

| # | Section(s) | Correction | Reasoning |
|---|---|---|---|
| 1 | 9 (`book_reads` response-field constraint; new "Required direct constraint tests"), 16 (M2.2 exit criteria) | The equality-based CHECK is replaced by an explicit disjunction: `RECEIVED` requires both response fields, and `PENDING`, `NO_RESPONSE` and `INTERRUPTED` forbid both. An outcome-domain CHECK is added. The doc notes that SQLite CHECKs also apply on `UPDATE`, so the transition cannot bypass them. Direct accept and reject tests are listed | The previous expression allowed one response field to be set on a non-`RECEIVED` row |
| 2 | 9 (new "Journal sequence allocation"; `journal_sequence` row; new `jseq_allocations` table; canonical-time constraint row; tests), 5 (allocation steps reference the allocator), 16 (M2.2 scope) | Atomic allocation inside `BEGIN IMMEDIATE`, in the same transaction as the using row. Values are never reused once committed. A startup check guards the counter. Allocation is serialised through the single writer, which gives the request/response timing guarantee. **Global uniqueness** is database-enforced by a registry primary key plus owner-matching triggers. **Monotonic order** is stated as a service-level invariant with tests. The claim that per-table `UNIQUE` gave uniqueness is removed | Per-column `UNIQUE` does not establish uniqueness across tables |
| 3 | 5 (`BookRead` row, semantics header, new `outcome` row, prohibition bullet), 16 (M2.3 scope) | The caller-facing `BookRead.outcome` {`RECEIVED`, `NO_RESPONSE`} is distinguished from the persisted lifecycle `book_reads.outcome` {`PENDING`, `RECEIVED`, `NO_RESPONSE`, `INTERRUPTED`}. `PENDING` and `INTERRUPTED` are never returned as completed results. The "identical types" claim is removed | The two enums differ, and the document said they were identical |

Unchanged: the Revision 5 and 6 safety decisions, including the Analyzer/Live race and D23; D18 and D20–D22 (all unresolved); operator-only UNKNOWN handling; incomplete-book and fill-verification rules; cancel-retry evidence; operator authentication; canonical UTC microseconds; and the M2.2–M2.6 boundaries (not authorised). Live trading remains prohibited.

**Implementation status:** none. Documentation only.

### Revision 8 (2026-11-18): NULL outcome and plain `jseq` columns

| # | Section(s) | Correction | Reasoning |
|---|---|---|---|
| 1 | 9 (`book_reads` row: `outcome` NOT NULL; outcome-domain CHECK with explicit `IS NOT NULL`; NULL-safe transition trigger; new "NULL-safe predicates" constraint row; NULL-outcome tests) | `outcome` is declared NOT NULL. The domain CHECK rejects NULL explicitly. The update trigger's `WHEN` clause treats a NULL new outcome as an abort. The response-field all-or-none CHECK is unchanged, and its tests are re-run after the NULL tests | SQLite passes a CHECK that evaluates to NULL, and skips a trigger whose `WHEN` is NULL, so `outcome IN (...)` alone admitted NULL |
| 2 | 9 (new "Sequence-bearing column inventory" S1–S9; owner-trigger rule; startup integrity check; Journal sequence allocation rules 2, 3 and 6; canonical-time constraint row; tests; static check; inventory completeness check) | One complete inventory, including the plain `gateway_observations.jseq` and `operator_actions.jseq`. Owner triggers on `INSERT` and `UPDATE` exist for each listed column, by explicit list rather than name pattern. A value is valid only in the exact column it is registered to. The tests cover plain columns, unregistered values, cross-column reuse across all pairs, NULL injection, and schema completeness | The `*_jseq` name pattern missed the two plain `jseq` columns |

Unchanged: all Revision 5–7 safety decisions, including operator-only UNKNOWN resolution; incomplete-book handling; fill verification and conservative exits; cancel-retry evidence; write-ahead request recording; crash recovery; the Analyzer/Live race disclosure and D23; operator authentication; canonical UTC microseconds and sequence ordering; and D18 and D20–D23 (all unresolved). M2.2–M2.6 are not authorised. Live trading remains prohibited.

**Implementation status:** none. Documentation only.

### Revision 9 (2026-11-18): sequence immutability

| # | Section(s) | Correction | Reasoning |
|---|---|---|---|
| 1 | 9: inventory (S2, S4, S6 nullability); new "Three separate invariants" (I-OWN, I-IMM, I-USE); new "Immutability rule"; new "Permitted NULL → value transitions" (L2, L4, L6); new "Runtime orphan prevention"; startup integrity check (orphan and wrong-owner definitions); placement and cancel constraint rows (single all-or-none completion); new constraint rows for I-IMM and deletes; canonical-time constraint row; new test group "Sequence immutability, lifecycle and registry integrity" | An assigned sequence value can never be cleared, replaced or reassigned, including by another valid allocation for the same column. NULL → value is permitted only for S2, S4 and S6, in their documented single completion or receipt step. Completion sequence, timestamp and classification are set together, so a lone completion sequence cannot exist. Orphans are prevented at runtime by the writer's pre-commit verification, immutability, an append-only registry and no deletes; the startup check remains as detection. Ownership and immutability are separate invariants with separate triggers. Direct accept and reject tests cover INSERT and UPDATE for all nine columns | Owner validation alone allowed clearing, or same-owner replacement, of an assigned value. That could orphan an allocation or change an event's recorded identity |

Unchanged: the nine-column inventory; I-OWN owner triggers; the global registry; all Revision 5–8 safety decisions (Analyzer/Live race and D23, operator-only UNKNOWN, incomplete-book handling, fill verification and conservative exits, cancel-retry evidence, write-ahead requests, interrupted-read and crash recovery, operator authentication, canonical time and sequence ordering); and D18 and D20–D23 (all unresolved). M2.2–M2.6 are not authorised. Live trading remains prohibited. No SQL, trigger or test has been executed; this is design text only.

**Implementation status:** none. Documentation only.

### Revision 10 (2026-11-18): initial NULL state for deferred sequence fields

| # | Section(s) | Correction | Reasoning |
|---|---|---|---|
| 1 | 9: "Separate invariants" (new I-INIT row; INSERT-time and UPDATE-time stated as separate); new "Initial-state rule" (INIT-2, INIT-4, INIT-6); new constraint row "Deferred fields start empty"; the `book_reads` request-fields row (INSERT condition is trigger INIT-6); tests (new item 2b; item 11 includes I-INIT) | S2, S4 and S6, with every completion-only or response-only field, must be NULL on `INSERT`, and `book_reads.outcome` must start `PENDING`. This is enforced by `BEFORE INSERT` triggers separate from the ownership, immutability and lifecycle triggers. Negative INSERT tests use valid registered allocations, so rejection is attributable to I-INIT | The ownership trigger accepted a correctly registered deferred value at insert, which bypassed L2, L4 and L6 |

Unchanged: L2, L4 and L6 (including `INTERRUPTED` recovery completions); I-OWN, I-IMM and I-USE; the startup integrity check; all tests from Revisions 7–9; all Revision 5–9 safety decisions; D18 and D20–D23 unresolved; D1–D17 and D19 proposed defaults only. M2.1 is not accepted by this revision. M2.2–M2.6 are not authorised. Live trading remains prohibited. No SQL, trigger or test has been executed.

**Implementation status:** none. Documentation only.
