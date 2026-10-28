# Performance Benchmarks

PDF Section B3 / Day 14 deliverable ("Run performance benchmarks against
the targets in B3... Optimise any endpoints that fail to meet performance
targets").

**Update:** Docker and k6 later became available in a subsequent session,
and the REAL PDF-specified benchmark (k6, 100 VUs, 5 minutes, against the
live Docker Compose stack) was run directly — see
`docs/performance-diagnosis-p95.md` for that full investigation and its
results (failure rate target met: 0.00%; p95 improved 33% via four
verified fixes but still above the 1000ms target: 1.14s). That document
supersedes the local approximation below as the authoritative benchmark
record; Sections 1-4 here are kept for historical context (how the
connection-pool bug was first diagnosed and fixed before Docker/k6 were
available).

**Honesty note (historical, see update above):** at the time this section
was first written, neither k6/Artillery nor a working Docker daemon were
available in that session's sandboxed environment. What follows is a
**local, non-Docker, single-process approximation** run directly against
`uvicorn` on localhost, using Python's `httpx` and `ThreadPoolExecutor` —
real numbers, genuinely measured, but not a substitute for the PDF's
specified k6-against-Docker methodology.

## 1. Method

```
uvicorn app.main:app --host 127.0.0.1 --port 8099   # real server, real Postgres
```
A merchant was created directly in the database (`hashlib.sha256` of a
known raw key, matching `app/core/auth.py`'s scheme) and used to
authenticate real HTTP requests via `httpx.Client` against the running
server — not `TestClient` (which bypasses the real network/ASGI stack) and
not the rollback-per-test fixture (this needed a really-committing
connection to behave like a genuine client).

## 2. Results

| Metric | PDF Target | Measured | Verdict |
|---|---|---|---|
| Payment Initiation (P95), sequential, 30 requests | < 500ms | **49.6ms** | PASS |
| Idempotency Check (P95), cached replay, 30 requests | < 10ms | **23.7ms** | **FAIL** (see note) |
| Concurrent handling, 50 requests / 20 workers | 100 req/sec sustained, 5 min | **11.3 req/sec**, P95 484.9ms | **NOT MET** — far short of the sustained-throughput target |

**Idempotency check note:** 23.7ms is the full HTTP round-trip (network +
ASGI + the real `idempotency_service.begin()` DB query + response
serialization), not an isolated measurement of just the idempotency
lookup itself — the PDF's own description ("Time to detect and return
cached response") is ambiguous about whether it means the isolated check
or the full response. Measured end-to-end, as any real client would
experience it, it does not meet the 10ms target. This is reported as a
genuine miss, not reframed to look like a pass.

**Concurrency note:** 20 concurrent workers already pushed P95 latency
from ~50ms to ~485ms — a clear sign of resource contention, consistent
with a finding already flagged in this project's own gap audit:
`app/db/session.py`'s `create_engine(DATABASE_URL, pool_pre_ping=True)`
uses SQLAlchemy's untuned default connection pool (`pool_size=5`), not a
value sized for the PDF's 100 req/sec target. This single, concrete
measurement is independent confirmation of that earlier, code-review-only
finding — the connection pool is a genuine bottleneck, not just a
theoretical one.

## 3. Side effect of this benchmark, disclosed

Running this benchmark against a really-committing connection (not the
test suite's rollback-per-test fixture) created one permanent "Benchmark
merchant" row and 81 permanent transaction rows (`merchant_order_id`
prefixed `bench-`/`burst-`) in the development database. These cannot be
cleaned up for the same reason documented for
`tests/test_state_machine.py`'s concurrency test: the audit-log trigger
rejects `UPDATE`/`DELETE` on `transaction_state_log`, and the
`transactions` → `transaction_state_log` foreign key then blocks deleting
the parent transaction rows too. The idempotency keys for these were
deleted (no FK-blocking audit trail on that table); the transactions and
merchant remain, clearly labeled. This is the same disclosed trade-off
already accepted elsewhere in this project, not a new category of issue —
flagged here rather than silently left unexplained if these rows are
later noticed in the database.

## 4. Commands to run the REAL PDF-specified benchmark

This was later actually run (see `docs/performance-diagnosis-p95.md`) —
these are the exact commands, now using the tracked script rather than an
inline one-off:

```bash
docker compose up --build -d
# Create a merchant and get a raw API key -- see README.md's "API usage
# examples" section for the one-liner.
MERCHANT_KEY="<raw key>" k6 run scripts/payment-benchmark.js
```

The fix that was actually needed (raising `pool_size`/`max_overflow` on
`create_engine()` in `app/db/session.py`, plus three further fixes found
once Docker/k6 became available) is implemented and verified — see
`docs/performance-diagnosis-p95.md` for the full before/after numbers and
what honestly remains unmet.
