# Implemented console and read-model architecture

The observation console reads local journals and evidence. Authorized operators can manage
observation campaigns, validate configuration and record approvals. Strategy proposals, risk
admission, signing, broadcast and settlement remain outside the console.
See the [2026-12-26 verification record](../verification/CONSOLE_ALIGNMENT_20261226.md).

```mermaid
flowchart LR
  UI[Local ES module console] --> API[FastAPI routes and authorization]
  API --> RW[Bounded read worker: 1 thread / 8 admitted requests]
  RW --> DB[Query-only SQLite connections]
  DB --> V[Per-source version and hash validation]
  V --> R[Readiness evaluated at current time]
  API --> OPS[Authorized observation campaigns and audit]
  RW --> M[Bounded queue/read timing samples]
```

## Backend responsibilities

| Module | Responsibility |
| --- | --- |
| `server/app.py` | Startup/shutdown, middleware, static assets, domain-error translation |
| `server/deps.py` | Typed service ownership in route dependencies |
| `server/read_worker.py` | Bounded admission, thread affinity, cancellation and draining |
| `server/databases.py` | Query-only reads, source-specific validation caches, evidence access |
| `reporting/lp_readiness.py` | Deterministic gate assessment at a supplied time |
| `server/console_contract.py` | API route ownership, capability classification and JSON presentation limits |
| `server/routers_*.py` | HTTP contracts, authorization and service coordination |

The read worker creates and closes SQLite connections on the same dedicated thread. Full reads
and changed-chain validation execute there. At most eight operations are admitted, including queued
work; excess admission fails with `ReadOnlyError(code="busy")` and HTTP 503. A disconnected HTTP
caller cannot prematurely release capacity: accepted work finishes, then releases its slot. Shutdown
drains accepted work and closes its connections. No observation or evidence records are dropped.

The worker retains 256 timing samples. `/api/v1/metrics` exposes queue/read p50/p95/p99 in nanoseconds,
sample count and scope. These bounded local samples include cold and warm reads and are not a live
trading SLO. This does not yet instrument RPC, strategy or landing stages.

Shadow and execution journals have independent validation caches. The server reads health
and decision chains from one SQLite snapshot. It checks sequence, previous digest, canonical
payload, HALT continuity and the exact block, observation time and evidence shared by each
decision and its referenced observation. A recorded acquisition fault can repeat the last block
without new evidence and must latch HALT. SQLite versions detect commits through SQLite.
Stop the server before replacing a database file.

| `/api/v1/status` shadow state | Counts | `halt_latched` |
| --- | --- | --- |
| `verified` with health records | Journal lengths | True for a health HALT or a strategy halt |
| `verified` without observations | Zero | `null` |
| `unconfigured` or `corrupt` | `null` | `null` |

Readiness is assessed separately at the current UTC time, even when the cached manifest has
unchanged bytes. Missing readiness leaves stage and eligibility unknown. A declaration cannot
grant execution authority. Recovery views report the individual recorded facts, including
remaining liquidity and reconciliation flags. They do not infer exposure closure.

The evidence source in `/api/v1/health` reports `readable` for a successful schema probe.
For each requested row, the server checks the evidence key, content, request, raw response
and interpretation against their retained hashes. Only the payload and identifying metadata
are projected. `payload_encoding` is `json` for representable values and `hex` for opaque bytes,
ambiguous JSON, floating-point literals and excessive nesting. The canonical original bytes
stay in the evidence store. Page count and rows share a read transaction, ordered by retrieval
time descending and evidence key ascending. New commits can move offsets between requests.
There is no cross-database snapshot, provider agreement or chain finality guarantee.

## Frontend responsibilities

| File | Responsibility |
| --- | --- |
| `static/index.html` | Semantic pages, inputs, tables and accessible dialog |
| `static/console.css` | Shared appearance, layout and narrow-screen rules |
| `static/core.js` | Transport, formatting, exact integer parsing and rendering |
| `static/tables.js` | Bounded pages, stale-response suppression, evidence dialog |
| `static/decisions.js` | Historical fee bands in pips and gated range proposals |
| `static/readiness.js` | Gate order, evidence expiry and next inspection |
| `static/live-status.js`, `static/spot.js` | Read-only LP and spot projections, including the scope of receipt checks |
| `static/research.js`, `static/batch-research.js` | Local scoring of supplied documents |
| `static/research-desk.js`, `static/radar.js` | Review packages and digest-matched radar snapshots |
| `static/operations.js` | Campaign/configuration editors, run controls and approvals |
| `static/console.js` | Read views, capability discovery, navigation and refresh wiring |

The wheel carries the static assets and the market template in `server/templates/`.
The frontend gate links local static ES modules from the HTML entry and rejects missing
exports, external dependencies and unreachable files. Scripts load from the same origin.
Configuration export requires Web Crypto in a secure context such as loopback or HTTPS.
The browser checks the server document digest and invalidates downloads after edits.

The console requests sequence notifications from `/api/v1/stream?notify_only=true` and
rereads the visible page. The default stream still delivers records. Pending GETs can share
a request. Explicit replacement reads supersede earlier results. The shared client retries
transient network failures and HTTP 502/504 only on local reads. It never retries RPC probes,
writes, HTTP 429 or integrity refusals. A failed integrity check clears the affected table,
chart and related details. The radar only combines sections from the same report digest
(all six `/api/v1/radar/*` routes, including `/api/v1/radar/reth-burn`) and clears expired or
inconsistent data. Missing freshness limits and absent rETH burn telemetry remain visible rather
than synthesized.

The same-origin client rejects redirects and omits browser credentials. Only operation
requests can carry the operator token. Local token and batch scoring send the original
JSON bytes without that token. The reader checks the declared size and counts decompressed
bytes while streaming. The limits are 16 MiB for results and 64 KiB for errors. It cancels
oversized responses and rejects invalid UTF-8. A malformed error response retains its HTTP
status without echoing the body.

The JSON reviver reads the original integer token from `context.source` to recover values
outside JavaScript's safe integer range as decimal strings. Browsers without source context
reject unsafe numeric values to avoid displaying a rounded amount. Decision and
evidence details include a backend-generated document to preserve the original integer literals.
Rows and details must agree on identity. Renderers escape dynamic markup and use `textContent`
for documents. Journal pages honor the maximum page size from `/api/v1/meta` and support both
ascending and descending sequence order. See the [service interface](SERVICE_INTEGRATION_INTERFACES.md)
for operation authorization and the distinction between local reads, RPC probes and analysis.

## Design report disposition

The supplied [performance design](../../reports/oasis-performance-design/oasis-performance-design.html)
was reviewed as a proposal. Its Aleph-TX figures were not independently benchmarked here.

| Proposal | Current disposition |
| --- | --- |
| Detect changes before validation | Implemented with connection-local versions and per-source caches |
| Separate blocking reads from control loop | Implemented for the observation database read model |
| Bound work and preserve evidence | Implemented admission rejection; no drop semantics |
| Measure latency stages | Queue/read sample window implemented; broader instrumentation pending |
| Shared verified-head writer cache | Deferred to a separate journal invariant review and benchmark |
| RPC pooling, batching, provider rate control | Deferred; must retain independent two-provider agreement |
| Rust kernels | Conditional on representative CPU profiles and differential acceptance |
| Reorganize all domain packages | Deferred; module movement alone does not improve correctness |

The suggested incremental writer refactor affects journal integrity, restart behavior, HALT latches,
policy checks and competing writers. It should not be labelled low risk merely because strategy
parameters are unchanged. A SQLite version is not a block-pinned strategy snapshot.

## Limits and validation boundaries

Full changed-chain validation is still O(n), cache memory grows with history, and internal journal
records are treated as immutable by callers. Execution summaries still rebuild from events. Launch
aggregate reads and campaign snapshot reads use their existing thread paths; they do not yet share
this worker's admission limit or cache. Operations-journal I/O and response serialization remain on
the control loop and need separate profiling. No cross-database atomic snapshot is claimed.

Representative RPC/replay profiles, writer optimization, sustained shadow economics, complete
adversarial fork validation, license selection and public-release approval remain separate work.
Do not call this refactor a production-ready trader or a complete audit of every domain package.

## Verification on 2026-09-11

- `make check RUNNER='.venv/bin/python -m coverage run'` passed: 1,014 Python tests,
  108 subtests, 70 contract tests, zero contract failures/skips, lint, formatting, types and
  frontend syntax. After final worker startup/shutdown changes, `make python-check` with the
  same coverage runner passed again (1,014 tests, 108 subtests in 32.32 s), as did
  `make frontend-check`. Aggregate Python coverage: 89%.
- `make security-check` passed: no known dependency vulnerabilities, no medium/high Bandit
  findings, and secret checks passed. Bandit still records 44 low-severity findings.
- `make contract-security-check` passed: Slither analyzed 80 contracts with 102 detectors,
  zero results. This does not replace an adversarial fork campaign or independent audit.
- A wheel built with `pip wheel --no-deps --no-build-isolation` retained all six static assets.
- Browser smoke checks against temporary synthetic journals exercised all ten views, linked
  decision evidence, system capability mapping, and a 390-pixel viewport. No console warnings
  or errors were observed. This is not exhaustive accessibility or mutation-flow certification.
- Existing non-failing output includes one websockets deprecation warning and Forge lint/cache
  warnings. No contracts, live configuration, keys or deployment authority were changed.

## Research cockpit extension (2026-09-13)

The [research cockpit design](RESEARCH_COCKPIT.md) adds evidence-first navigation, an ordered
WP0–WP8 presentation model in `static/readiness.js`, and inspection guidance for the first
non-passing gate. It uses the existing read endpoints; no new authority or capital flow is added.
The document records implemented UI boundaries and the next bounded product architecture increments.

## rETH burn research telemetry extension (2026-12-26)

`GET /api/v1/radar/reth-burn` adds a read-only, SHA-256 verified, fail-closed route (56 routes
total across 12 console views, mapped to `research` in `server/console_contract.py`). It serves
normalized rETH burn campaign Phase 1 gate counts, direct-quote replay validation, and split-routing
backtest telemetry embedded under `reth_burn_research` in `radar_report.json`. Legacy v1/v2 bundles
without `reth_burn_research` remain compatible and return `available: false` with null counters.
Every count, wei, and bps field is validated as a strict integer, `execution_eligible` and
`release_permitted` must be `false`, `promotion_evaluated` is `false`, and malformed sections fail
closed with HTTP 503 across all radar routes. `static/radar.js` verifies the digest across all six
radar responses and clears the rETH burn view on error, mismatch, expiry, or out-of-order responses.
