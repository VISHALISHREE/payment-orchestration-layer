# Webhook Queue Architecture

PDF Section A8.3 (Dead Letter Queue pattern) and A5.2 (webhook processing
pipeline). Covers: durable ingestion, the claim/process worker, retries,
DLQ, worker startup/shutdown/restart policy, crash recovery (processing
leases), and known limitations.

## 1. Why a queue, not synchronous processing

The original implementation processed a webhook fully inline during the
HTTP request: verify signature → parse → dedup → cross-check → apply
state transition → return 200. That's simple, but it means webhook
processing time is directly on the gateway's critical path, and a slow or
failing downstream step (a stuck state-machine lock, a brief DB hiccup)
risks the gateway timing out and redelivering — compounding load exactly
when the system is already struggling. PDF A8.3's Dead Letter Queue
pattern decouples **accepting** a webhook from **processing** it: the API
layer's only job is to verify and durably record the event; a separate
worker processes it asynchronously, with bounded retries and a DLQ for
events that can never succeed.

## 2. Architecture

```
POST /api/v1/webhooks/{gateway}          app/worker.py (separate process)
  │                                              │
  ▼                                              ▼
verify signature (raw body bytes)      loop: claim_next_webhook()
  │ fail → 401, nothing written                  │
  ▼                                        found? → process_claimed_webhook()
parse + validate payload shape                  │        │
  │ fail → 400/422, nothing written              │        ├─ success → COMPLETED
  ▼                                              │        ├─ validation failure
INSERT INTO webhook_queue                        │        │   (bad payload, amount/
  (status=PENDING), COMMIT                       │        │    currency mismatch) → DLQ
  │                                              │        ├─ no matching transaction
  ▼                                              │        │   → FAILED (retry later)
200 {"status": "queued", ...}                    │        └─ unexpected exception
                                                   │            (caught in app/worker.py)
                                                   │            → FAILED (retry later)
                                             not found? → sleep 1s, poll again
```

- **`app/api/webhooks.py`** (`_handle_webhook`): signature verification,
  payload shape validation, and the durable queue insert. This is ALL
  that happens before the 200 is returned — no transaction lookup, no
  dedup check, no state transition. The insert's `db.commit()` happens
  BEFORE the response is sent, so a crash between commit and response can
  never lose an accepted event (worst case: the gateway doesn't see the
  200 and redelivers, which the worker's own deduplication already
  handles safely).
- **`app/services/webhook_queue.py`**: the claim/process logic —
  `claim_next_webhook()`, `process_claimed_webhook()`,
  `mark_webhook_completed()`, `mark_webhook_failed()`.
- **`app/worker.py`**: the standalone process that polls and drives the
  above in a loop. See Section 5 for why this is its own process.
- **`app/models/webhook_queue.py`**: maps the `webhook_queue` table
  (defined in the original baseline migration, `729c4f4a4d44` — PDF A8.3's
  own example schema, created at project start but left unused until this
  work wired it up).

## 3. Claiming: `SELECT ... FOR UPDATE SKIP LOCKED`

```python
select(WebhookQueue)
    .where(
        WebhookQueue.status.in_(("PENDING", "FAILED")),
        WebhookQueue.retry_count < WebhookQueue.max_retries,
        or_(WebhookQueue.next_retry_at.is_(None), WebhookQueue.next_retry_at <= now),
    )
    .order_by(WebhookQueue.created_at, WebhookQueue.id)
    .with_for_update(skip_locked=True)
    .limit(1)
```

`SKIP LOCKED` means a second (or third, or Nth) concurrent claimant never
blocks waiting for a row another worker already has locked — it simply
moves on to the next eligible row. This is what makes running more than
one worker instance safe (not required at this project's scale — one
`worker` service replica — but safe if scaled up). Verified with a real
multi-connection concurrency test, not just reasoned about:
`tests/test_webhook_queue.py::test_concurrent_claims_never_return_the_same_item_twice`
races 6 threads, each with its own database connection, against 6 queued
items, and asserts all 6 claims are for distinct rows.

`DLQ` status is excluded from `CLAIMABLE_STATUSES` — a DLQ'd event is
never automatically retried again (Section 4). `retry_count < max_retries`
is a second, redundant-but-harmless safety check (an item is also moved
to `DLQ` explicitly once retries are exhausted — see below).

## 4. Retries and the Dead Letter Queue

Two different failure categories, handled differently — this is the
direct implementation of the task constraint "do not retry permanent
validation failures indefinitely":

| Failure | Behavior |
|---|---|
| **Permanent / validation** (queued payload is structurally invalid; webhook amount/currency doesn't match the transaction — PDF C4 "Webhook Replay Fraud") | Moved to `DLQ` immediately, `retry_count` set to `max_retries`, no further retry ever attempted. |
| **Transient** (no matching transaction found yet — the webhook may simply have arrived before the synchronous payment-creation response finished, FS-06; or an unexpected exception during processing — a DB hiccup, a bug) | `status=FAILED`, `retry_count += 1`, `next_retry_at` set via exponential backoff (`2^retry_count` seconds, capped at 300s). Once `retry_count >= max_retries` (default 3), moved to `DLQ` instead of scheduling another retry. |

A webhook that fails validation for ONE event never blocks any OTHER
queued event — `claim_next_webhook()` always selects the next eligible
row regardless of what state any other row is in.

**An unresolved transaction is never silently marked successful.** If
`process_claimed_webhook()` can't find a matching transaction by
`(gateway, gateway_reference)`, the item is marked `FAILED` and retried
later — never marked `COMPLETED` just because the ambiguity needs to go
away. This mirrors the project's broader non-negotiable rule: an unknown
outcome stays unresolved until something ACTUALLY resolves it, never
assumed.

Test coverage for this section:
`tests/test_webhook_queue.py` — `test_first_failure_schedules_backoff_and_stays_failed`,
`test_backoff_delay_grows_and_is_capped_at_five_minutes`,
`test_exhausted_retries_move_to_dlq_not_retried_further`,
`test_claim_skips_item_whose_backoff_has_not_elapsed`,
`test_claim_picks_up_item_once_backoff_has_elapsed`,
`test_transient_failure_during_processing_is_caught_by_the_worker_and_scheduled_for_retry`,
`test_transient_failure_then_later_successful_retry`.

## 5. Worker startup, shutdown, and why it's a separate process

**The worker is its OWN Docker Compose service (`worker`), not code
running inside the `app` service.** This was a deliberate fix, not the
original design: `app` runs as 4 `uvicorn` worker PROCESSES (see
`docs/performance-diagnosis-p95.md` for why 4 is needed for throughput).
A webhook-worker loop started from inside FastAPI's `lifespan` hook would
start 4 independent, uncoordinated copies of itself — not unsafe (SKIP
LOCKED guarantees no double-processing even then), but wasteful, and it
was the direct, undiscussed cause of an earlier regression where the web
tier was dropped to a single `uvicorn` worker to avoid the duplication,
silently undoing a separately-verified performance fix. Making the
worker its own service decouples the two counts entirely: `app`'s worker
PROCESS count and the webhook queue's worker INSTANCE count are now
independent and separately tunable.

**Startup sequencing** (`docker-compose.yml`): `worker` depends on `app`
being **healthy** (not just started), and does NOT run
`alembic upgrade head` itself — only `app` does. This avoids any chance
of two services racing to apply the same migration at first startup;
`worker` simply waits until `app` has already migrated and is serving
before it starts polling.

**Graceful shutdown** (`app/worker.py`): catches `SIGTERM`/`SIGINT`
(Docker sends `SIGTERM` on `docker compose stop`/`down`), finishes
whatever item it's currently processing, then exits the poll loop — never
killed mid-claim in a way that would leave a row stuck `PROCESSING` with
no owner. Verified against the real container, not just read from the
code:
```
$ docker compose stop worker
2026-11-03 08:28:04 INFO app.worker: received signal 15, finishing current item then stopping
2026-11-03 08:28:04 INFO app.worker: webhook queue worker shut down gracefully
```

**Each claimed item uses a FRESH database session** (`SessionLocal()` per
item, not one long-lived session for the whole process) — so one item's
failure can never leave a prior item's connection/transaction state
lingering into the next claim.

**Restart policy** (`docker-compose.yml`): `worker` runs with
`restart: unless-stopped`. Docker restarts the container automatically if
it exits for any reason (crash, OOM kill, an unhandled exception
escaping `app/worker.py`'s own top-level try/except) and after a Docker
daemon restart (host reboot) — but if the service is explicitly stopped
(`docker compose stop worker`), Docker remembers that and will not
restart it on the next daemon start. That's why this was chosen over
`restart: always`, which restarts even after a deliberate stop. Scoped to
`worker` only — `app` and `postgres` are unchanged. This restart policy
and Section 6's lease/reap mechanism are complementary, not redundant:
the restart policy gets a NEW worker process running again quickly after
a crash; the lease/reap mechanism is what lets that (or any other)
worker find and recover the specific item the crashed one had claimed
but never finished — a fast restart alone does nothing for an item
already stuck `PROCESSING` in the database.

## 6. Crash recovery: processing leases and `reap_abandoned_webhooks`

**The problem this closes:** `claim_next_webhook()`'s own query only
ever selects `status IN ('PENDING', 'FAILED')` — `PROCESSING` is
deliberately never claimable (so two workers can't grab the same
in-flight item). Before this mechanism, if a worker crashed *after*
marking an item `PROCESSING` but *before* it finished (`COMPLETED`,
`FAILED`, or `DLQ`), that row had no path back to any claimable status,
ever — a webhook abandoned by a crashed worker stayed stuck
`PROCESSING` permanently. The restart policy above gets a replacement
worker running quickly, but a NEW worker process has no way to know
"that old row over there belongs to a process that's gone" without this
mechanism.

**No database migration was needed or made.** `next_retry_at` (an
existing, already-nullable `timestamptz` column) is reused for a SECOND
meaning, conditional on the row's `status`:
- `status = 'FAILED'` → unchanged meaning: "next eligible retry time"
  (exponential backoff, Section 4).
- `status = 'PROCESSING'` → new meaning: "this processing lease expires
  at." Set by `claim_next_webhook()` the moment a row is claimed.

A row is only ever in one status at a time, so this is never ambiguous
— just non-obvious from the column name alone, which is why both
`claim_next_webhook()` and `reap_abandoned_webhooks()` document it
explicitly in their own docstrings, not only here.

**Lease duration: 120 seconds** (`LEASE_DURATION_SECONDS` in
`app/services/webhook_queue.py`, configurable). Chosen against this
project's own measured processing time, not guessed: even under the
heaviest real load tested (the 100-VU k6 benchmark in
`docs/performance-diagnosis-p95.md`), individual DB operations completed
in well under a second, and `process_claimed_webhook()` does fewer
operations than a payment-creation request. 120 seconds is a wide margin
above any realistic processing duration.

**`reap_abandoned_webhooks()`** (`app/services/webhook_queue.py`) finds
one `PROCESSING` row whose lease has lapsed —
`next_retry_at <= now()`, **or** `next_retry_at IS NULL` (see "Backward
compatibility" below) — locks it with the exact same
`SELECT ... FOR UPDATE SKIP LOCKED` pattern as `claim_next_webhook()`,
and recovers it through the **existing, already-tested**
`mark_webhook_failed()` — the same function a normal transient processing
failure already uses. This is deliberate code reuse, not a new recovery
code path: retry-count incrementing, exponential backoff, and
DLQ-on-exhaustion are exactly the existing behavior from Section 4,
applied uniformly to "processing failed because the worker crashed" the
same way as any other failure. `retry_count` is incremented **exactly
once** per reaped row, by that one `mark_webhook_failed()` call — the
reaper never touches `retry_count` itself.

**Why the lock, not just the timestamp, is what makes this safe** (the
answer to "does this ever reclaim an item a LIVE worker is still working
on?" — no): `process_claimed_webhook()` holds its own `FOR UPDATE` lock
on the row for the entire duration of real processing, from its initial
`SELECT` to its own final `commit()`. Because the reaper also uses
`SKIP LOCKED`, it can only ever successfully acquire a row whose
claiming transaction has genuinely *ended* — either committed (in which
case `status` is no longer `'PROCESSING'`, so the reaper's own `WHERE`
clause already excludes it) or aborted/disconnected (a real crash). A
worker that is merely slow — a GC pause, a slow query, anything short of
actually dying — is still holding that lock, so the reaper's
`SKIP LOCKED` query simply skips the row and finds nothing, **no matter
how long the clock-based lease has technically been "expired."** The
lease timestamp is a cheap pre-filter so the reaper doesn't bother
scanning rows that are obviously still fresh; the row lock is the actual
safety mechanism. Verified with a real two-connection test, not just
reasoned about:
`tests/test_webhook_queue.py::test_reap_never_steals_a_row_locked_by_a_live_transaction`
holds a row's lock open on one connection (simulating a live, slow
worker, with its lease artificially already expired by the clock) and
asserts a concurrent reap attempt on a second connection finds nothing —
then, once the first connection releases the lock, asserts the SAME
row becomes reapable.

**The "zombie worker" case** — a worker that *wasn't* actually dead (a
long pause, not a crash) and tries to finish an item AFTER it's already
been reaped by someone else: `process_claimed_webhook()`'s and
`mark_webhook_completed()`'s own pre-existing `WHERE status ==
'PROCESSING'` guards (unchanged by this feature — they already existed)
make this a clean no-op. Once the reaper has moved the row to `FAILED`
or `DLQ`, neither function finds a matching row to act on, so neither
re-applies the state transition, re-runs deduplication, nor
double-increments `retry_count`. Verified:
`tests/test_webhook_queue.py::test_zombie_worker_completion_after_reap_is_a_safe_no_op`.

**Backward compatibility with rows stuck PROCESSING from BEFORE this
feature existed:** such a row would have `next_retry_at = NULL` (the old
`claim_next_webhook()` never set it). Treating `next_retry_at IS NULL`
as *also* immediately eligible (not just `<= now()`) means any
already-stuck legacy row self-heals on the very first reap pass after
this code is deployed — no manual data fix required. Verified:
`tests/test_webhook_queue.py::test_reap_treats_null_lease_processing_item_as_immediately_eligible`.

**Reap cadence: every 30 seconds** (`REAP_INTERVAL_SECONDS` in
`app/worker.py`, configurable; tracked independently of and much slower
than the 1-second item-claim poll). The reap query is **not** covered by
the existing partial index on `webhook_queue`
(`ix_webhook_queue_pending` explicitly excludes `PROCESSING` rows via
its own `WHERE` clause — see migration `729c4f4a4d44`), so running it on
every 1-second poll tick forever would be needless, unindexed query load
for a check whose entire purpose is recovering from a *rare* event (a
crash). When the 30-second cadence does fire, it drains **all**
currently-abandoned items in a tight loop (not just one), so a batch of
items orphaned by a single crash isn't trickled back one per 30-second
tick. Verified deterministically (a fake clock, not real elapsed time,
so the test is fast and never flaky):
`tests/test_worker.py::test_run_forever_invokes_reap_on_its_own_slower_cadence_not_every_poll_tick`.

## 7. End-to-end verification (real Docker stack, not just unit tests)

```
$ curl -X POST http://localhost:8000/api/v1/webhooks/razorpay \
    -H "X-Razorpay-Signature: <valid hmac>" -d '{"event_id": "evt_1", ...}'
{"status":"queued","event_id":"evt_1","queue_id":2}

$ docker logs payment_orchestration_layer-worker-1
... webhook_queue id=2 processed: COMPLETED

$ curl .../api/v1/payments/<id>
{"state":"AUTHORISED", ...}   # transitioned via the async worker, not the API request
```

## 8. Known limitations

- **Not a general-purpose message queue.** `webhook_queue` is specific to
  this one use case (gateway webhooks); it does not replace or interact
  with anything else in this project.
- **Single worker instance by default** (`docker-compose.yml` runs one
  `worker` service, not a replica count). Safe to scale to more instances
  if needed (Section 3's `SKIP LOCKED` guarantee holds for any number of
  claimants) — not done here because nothing at this project's scale
  requires it.
- **Crash recovery now exists (Section 6), closing what was previously
  the most significant gap here** — a worker crash no longer permanently
  orphans an in-flight item. What's NOT covered: a crash in the
  `reap_abandoned_webhooks` path itself is caught and logged by
  `app/worker.py`'s own try/except (it doesn't crash the worker), but if
  the database itself is unreachable for longer than several consecutive
  30-second reap cycles, recovery is simply delayed until it's reachable
  again — there's no separate alerting on "reap has been failing
  repeatedly."
- **1-second poll interval, not push-based.** A genuinely event-driven
  design (Postgres `LISTEN/NOTIFY`, which the PDF explicitly allows as an
  alternative to a plain queue table — Section A5.2) would reduce
  worst-case latency from "up to 1s" to near-zero, at the cost of real
  complexity (a long-lived listening connection, reconnect/backpressure
  handling). Not implemented — the 1s ceiling was judged an acceptable
  tradeoff for this project's scope.
- **This is only PART of PDF FS-14's expected behavior,** and is NOT
  claimed as satisfying that scenario on its own — PgBouncer/connection
  pooling, read-replica routing for reconciliation queries, and an
  internal circuit breaker on DB/cache resources remain unimplemented
  infrastructure concerns. See `tests/test_fs_scenarios.py`'s FS-14 test
  for the precise, current breakdown of what is and isn't done.
- **No dashboard/alerting on DLQ depth.** The PDF's A8.3 description
  mentions "A dashboard shows the DLQ depth... triggers an alert" and "An
  admin API endpoint allows replaying individual items from the DLQ" —
  neither is implemented. Inspecting/replaying a DLQ'd item today means a
  direct database query/update (`UPDATE webhook_queue SET status='PENDING',
  retry_count=0 WHERE id=...`), not an API call.
