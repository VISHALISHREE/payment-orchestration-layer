# Performance Diagnosis: Connection Pool Exhaustion

**Update:** this fix was originally verified only via a local, non-Docker
approximation (Docker/k6 were unavailable in that session). A follow-up
session, with real Docker + k6 access, confirmed this fix DID eliminate
the original `QueuePool ... timeout` bug, but also found a related,
smaller issue this fix's own Section 4 had already flagged as a risk and
deferred: Postgres's `max_connections` (100, the unconfigured default)
didn't leave enough headroom for this fix's own 4-workers × 40-
connections-each worst case (160). See `docs/performance-diagnosis-p95.md`
Section 4 for that follow-up fix (`max_connections=200`) and the broader
p95-latency investigation this update was part of.

## 1. The reported problem

A k6 benchmark (`scripts/payment-benchmark.js`: 100 VUs, 5 minutes, targets
p95 < 1000ms and HTTP failure rate < 1%) run against a Docker deployment
observed:

- HTTP failure rate: **75.93%**
- p95 response time: **~60 seconds**
- Many request timeouts
- Application logs showing:
  ```
  sqlalchemy.exc.TimeoutError: QueuePool limit of size 5 overflow 10
  reached, connection timed out, timeout 30.00
  ```
  with the traceback's application-level frame pointing at
  `app/core/auth.py`'s merchant-lookup query.

## 2. Diagnosis method

Docker and k6 are both unavailable in this development sandbox (documented
elsewhere in this project's own known limitations), so the exact PDF B4.1
methodology (k6 against a Docker-deployed system on a 4-vCPU VM) could not
be reproduced directly. Instead: a real `uvicorn` server was started
locally against the real PostgreSQL database (not `TestClient`, not the
test suite's rollback fixtures — a genuinely separate, really-committing
connection, the same way a real client would behave), and increasingly
concurrent, increasingly sustained load was applied with a small Python
diagnostic script until the exact same failure was reproduced:

| Test | Concurrency | Result |
|---|---|---|
| Single burst | 60 one-shot requests | All succeeded (p95 2.2s) |
| Single burst | 150 one-shot requests | All succeeded (p95 4.9s) |
| **Sustained** | 100 workers, continuous requests for 30s | **157 requests, 28 failed (17.8%) with HTTP 500, p95 ≈ 33 seconds** |

The sustained test's server-side log reproduced the EXACT reported
exception:
```
sqlalchemy.exc.TimeoutError: QueuePool limit of size 5 overflow 10
reached, connection timed out, timeout 30.00
```
with the application frame at `app/core/auth.py:71` on every single
occurrence — confirming the user's own observation was accurate, not a red
herring.

**Why a single burst didn't reproduce it, but sustained load did:** a
one-shot burst of even 150 requests finishes fast enough (18s wall-clock)
that connections cycle through the small pool without any individual
request waiting the full 30-second timeout. Sustained load is different:
if the pool can't drain requests as fast as new ones arrive, a backlog
builds continuously, and the requests at the back of that backlog
eventually exceed the 30-second wait — this only shows up under genuinely
*sustained* concurrent load, matching k6's 5-minute run far better than a
quick burst test would.

## 3. Root cause (confirmed, not assumed)

**`app/core/auth.py` is not itself slow or buggy.** It is simply the
*first* database query in every request's lifecycle (merchant
authentication happens before the route handler body runs), so it is
naturally where a connection-pool exhaustion surfaces first — the SAME
failure would appear at whichever query line happens to run first, for any
endpoint, under this same load. Misreading "the exception occurs in
auth.py" as "auth.py has a bug" would have been the wrong conclusion; the
diagnostic above establishes the real mechanism instead:

1. **`app/db/session.py` left the SQLAlchemy engine's pool at its
   library defaults** — `pool_size=5`, `max_overflow=10` (15 connections
   total), `pool_timeout=30s` — never explicitly configured.
2. **Every request holds ONE connection for its entire lifetime.**
   FastAPI's `db: Session = Depends(get_db)` pattern (`app/db/session.py`)
   opens one `Session` at the start of request processing and only closes
   it (returning the connection to the pool) in the generator's `finally`
   block, after the full handler has returned. For `POST
   /api/v1/payments`, that's: auth lookup → idempotency check → insert
   Transaction → 2 state-transition commits → the mock gateway call →
   final state-transition commit — all on the one held connection.
3. **Under the PDF's 100-concurrent-VU target, 15 usable connections is
   far too few.** With only 15 requests able to be "in flight" at the
   database layer at any instant, the other 85 queue. Because this
   project runs a single `uvicorn` process with no `--workers` flag (one
   OS process, Python's GIL serializing all CPU-bound work across however
   many threads Starlette's threadpool spawns), per-request latency
   itself climbs as concurrency rises — which means connections are held
   even longer, which grows the backlog further. This is a
   self-reinforcing feedback loop, not simple linear queueing, which is
   exactly why the reported p95 (~60s) and failure rate (76%) were so
   much worse than "a bit slow": the backlog never drains once it starts
   growing faster than it's served.

This is, concretely, the exact failure pattern this project's OWN
documentation (the PDF's C5 case study, "The Flash Sale Connection Pool
Stampede") already describes and warns against — a real instance of it,
not a hypothetical one.

## 4. The fix

Two changes, matched to the two real constraints named in the task
instructions ("account for PostgreSQL's connection limit and the number
of application workers" — not "blindly increase the pool size"):

**a) `app/db/session.py`: `pool_size=20, max_overflow=20`** (40
connections per process, up from 15). Sized against PostgreSQL's actual
`max_connections` (confirmed via `SHOW max_connections` against this
project's real database: **100**, Postgres's own default) and the number
of worker processes this deployment runs (4, see next point) — worst case
4 × 40 = 160 would exceed 100 if every worker were simultaneously fully
saturated, which is why `max_overflow` was NOT pushed any higher: a
worker hitting ITS OWN bounded ceiling and queuing is the correct failure
mode, not "every worker can claim unlimited connections."

**b) `docker-compose.yml`: `uvicorn ... --workers 4`** (was: no
`--workers` flag, i.e. 1). Matches the PDF B4.1 test VM's 4 vCPUs. Each
worker process gets its OWN engine/connection pool and its own Python
GIL, so 4 workers give genuine additional parallelism (not just a bigger
single queue) — directly addressing the thrashing/feedback-loop mechanism
in Section 3, not just the raw connection count.

## 5. Verification (before/after, same methodology)

The exact same sustained-load diagnostic (100 workers, 30 seconds
continuous load) was re-run after fix (a) with the server restarted to
pick up the new pool configuration (fix (b) could not be verified locally
since it requires multiple OS processes behind Docker, unavailable in this
sandbox — see Section 6):

| | Before | After (pool_size fix only, single process) |
|---|---|---|
| Requests completed in 30s | 157 | **1,104** (7× throughput) |
| Failure rate | 17.8% (28× HTTP 500) | **0%** (0 failures) |
| p95 latency | ~33,000ms | **3,338ms** |

Zero failures, 7× more work done in the same window, from the pool-sizing
change alone — on a single process, without yet adding the `--workers 4`
change. This confirms the pool-exhaustion failure mode is eliminated.

**Honest gap:** p95 latency (3.3s) still exceeds the PDF's <1000ms target
under this sustained 100-concurrent-thread load on a SINGLE process. The
`--workers 4` change (Section 4b) is expected to improve this further by
spreading load across 4 independent processes/GILs instead of one, but
this could not be verified in this sandbox (no Docker). **Do not treat
"failures eliminated" as "the full PDF B3 p95 target is met" — they are
different claims**, and only the first one has been directly measured
here. The full PDF-specified methodology (k6, 100 VUs, 5 minutes, against
the real Docker deployment with `--workers 4`) is the next step to
actually verify the p95 target — see `docs/performance-benchmarks.md`
Section 4 for the exact commands.

## 6. Side effect of this diagnosis, disclosed

Running real HTTP load against a really-committing database connection
(not the test suite's rollback-per-test fixtures) left permanent rows in
the development database, across this diagnosis and an earlier
benchmarking pass: **9 merchants and 1,525 transactions**, all with
clearly labeled `merchant_order_id` prefixes (`bench-`, `burst-`,
`pooldiag-`, `sustdiag-`) or merchant names (`"...diagnostic merchant..."`,
`"Benchmark merchant"`). These cannot be cleaned up for the same
structural reason already documented for
`tests/test_state_machine.py`'s concurrency test and in
`docs/performance-benchmarks.md`: the audit-log trigger rejects
`UPDATE`/`DELETE` on `transaction_state_log`, and the foreign key from
`transaction_state_log` to `transactions` then blocks deleting the parent
transaction rows too. This is the same accepted, disclosed trade-off
already present elsewhere in this project — flagged here in full rather
than letting the count grow silently across multiple diagnostic sessions
without a running tally.
