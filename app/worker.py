"""Standalone background worker for `webhook_queue` processing -- PDF
Section A8.3 (Dead Letter Queue pattern).

Why a SEPARATE PROCESS, not something started inside the FastAPI app
(e.g. via a `lifespan` startup hook): this project's web tier runs 4
`uvicorn` worker PROCESSES (`docker-compose.yml`, restored after a
performance investigation found 4 workers necessary for throughput --
see `docs/performance-diagnosis-p95.md`). A worker loop started from
inside `app.main`'s lifespan would start FOUR independent, uncoordinated
copies of itself (one per uvicorn process) -- not unsafe (the
`SELECT ... FOR UPDATE SKIP LOCKED` claim in
`app.services.webhook_queue.claim_next_webhook` guarantees no event is
ever processed twice even with multiple concurrent claimants), but
wasteful (4x the polling queries and idle DB connections for no
benefit), and it was the direct cause of an earlier, undiscussed
regression where someone "fixed" the duplication by dropping the web
tier to a single worker process -- silently undoing a verified
throughput/latency fix instead of properly separating concerns. Running
the worker as ITS OWN process (`docker-compose.yml`'s `worker` service)
removes the coupling entirely: the web tier's worker COUNT and the
webhook queue's worker COUNT are now two independent, separately-tunable
numbers. Running more than one instance of THIS process is still safe
(same `SKIP LOCKED` guarantee), just not necessary at this project's
scale -- one `worker` service replica is what `docker-compose.yml` runs.

Design:
- Polls `webhook_queue` for one eligible row at a time
  (`claim_next_webhook`), sleeping briefly between empty polls rather
  than busy-looping.
- A FRESH `Session` per claimed item (not one long-lived session for the
  whole process) -- so one item's failure can never leave a prior
  item's connection/transaction state lingering.
- An exception raised while processing a claimed item (a TRANSIENT
  failure -- a DB hiccup, an unexpected bug) is caught here and turned
  into `mark_webhook_failed()` (schedules a retry with exponential
  backoff, or moves to DLQ once `max_retries` is exhausted) rather than
  crashing the worker process or leaving the item stuck PROCESSING
  forever with no path back to PENDING/FAILED.
- Graceful shutdown on SIGTERM/SIGINT (Docker sends SIGTERM on
  `docker compose stop`/`down`): finishes whatever item it is currently
  processing, then exits the poll loop -- never killed mid-claim in a
  way that would leave a row stuck at PROCESSING with no owner.
- Crash recovery: periodically (REAP_INTERVAL_SECONDS, independent of
  and much slower than the item-claim poll cadence -- see that
  constant's own comment for why) reclaims items left PROCESSING by a
  worker that crashed mid-item, via
  app.services.webhook_queue.reap_abandoned_webhooks(). See that
  function's docstring for the full lease/locking design and
  docs/webhook-queue.md for the narrative version.
"""

from __future__ import annotations

import logging
import signal
import time
from types import FrameType

from app.db.session import SessionLocal
from app.services.webhook_queue import (
    claim_next_webhook,
    mark_webhook_failed,
    process_claimed_webhook,
    reap_abandoned_webhooks,
)

logger = logging.getLogger("app.worker")

POLL_INTERVAL_SECONDS = 1.0

# How often to check for abandoned (crashed-worker) items, separate from
# and much slower than POLL_INTERVAL_SECONDS. The reap query
# (`status='PROCESSING' AND (next_retry_at IS NULL OR next_retry_at <=
# now)`) is NOT covered by the existing partial index on webhook_queue
# (`ix_webhook_queue_pending` explicitly excludes PROCESSING rows), so
# running it on every 1-second poll tick forever would be needless,
# unindexed query load for a check whose entire purpose is recovering
# from a RARE event (a crash) -- 30 seconds is a generous-enough recovery
# latency for that (a crash is already an abnormal event; a few extra
# seconds before its orphaned item is noticed is immaterial next to the
# 120-second lease itself), while keeping the extra query infrequent.
# Configurable here if a different environment's tradeoff differs.
REAP_INTERVAL_SECONDS = 30.0


class _ShutdownRequested(Exception):
    """Internal signal-to-exception bridge -- lets the poll loop check for
    a requested shutdown at a single, well-defined point (between items)
    rather than importing signal-handling state into the loop body.
    """


def process_one_queued_webhook() -> bool:
    """Claim and process at most one queued webhook item.

    Returns True if an item was claimed (processed successfully OR
    recorded as a transient failure for retry), False if the queue was
    empty (nothing eligible to claim right now).
    """
    db = SessionLocal()
    try:
        item = claim_next_webhook(db)
        if item is None:
            return False

        webhook_id = item.id
        try:
            result = process_claimed_webhook(db, webhook_id)
            logger.info("webhook_queue id=%s processed: %s", webhook_id, result)
        except Exception as exc:  # noqa: BLE001 -- intentionally broad: ANY
            # unexpected failure while processing a claimed item must be
            # recorded as a retryable transient failure, never silently
            # swallowed and never left as an orphaned PROCESSING row.
            logger.exception("webhook_queue id=%s: transient failure during processing", webhook_id)
            try:
                mark_webhook_failed(db, webhook_id, f"Unhandled exception: {exc}")
            except Exception:
                # mark_webhook_failed itself failing (e.g. DB unreachable)
                # is logged but not re-raised -- the item is left
                # PROCESSING. This is no longer a permanent stuck state:
                # once its lease (next_retry_at, set by claim_next_webhook)
                # expires, reap_abandoned_webhooks() -- run on its own
                # cadence (REAP_INTERVAL_SECONDS, below) -- will recover
                # it automatically via the normal retry/DLQ path, the same
                # as any other abandoned item. See
                # app/services/webhook_queue.py's reap_abandoned_webhooks()
                # docstring and docs/webhook-queue.md Section 6 for the
                # full lease/recovery design. Until that lease expires,
                # this remains the safe failure mode (never silently
                # dropped, never silently retried past its real state).
                logger.exception("webhook_queue id=%s: also failed to record the failure", webhook_id)
        return True
    finally:
        db.close()


def reap_one_abandoned_webhook() -> bool:
    """Open a fresh session and attempt to recover ONE item abandoned by
    a crashed worker. Returns True if one was reclaimed, False if there
    was nothing eligible right now. Mirrors process_one_queued_webhook()'s
    fresh-session-per-call pattern for the same reason: one reap attempt's
    outcome must never leave connection/transaction state lingering for
    the next one.
    """
    db = SessionLocal()
    try:
        return reap_abandoned_webhooks(db)
    finally:
        db.close()


def run_forever(
    poll_interval: float = POLL_INTERVAL_SECONDS,
    reap_interval: float = REAP_INTERVAL_SECONDS,
) -> None:
    """Poll indefinitely until SIGTERM/SIGINT, finishing the current item
    (if any) before exiting.

    Claiming/processing happens every `poll_interval` (or immediately
    again if the previous attempt found work, same as before this
    function gained reap support). Reaping abandoned items happens on
    its own, much slower `reap_interval` cadence, tracked independently
    -- not on every poll tick, see REAP_INTERVAL_SECONDS's own comment
    for why. When the reap cadence fires, it drains ALL currently-
    abandoned items (loops until reap_one_abandoned_webhook() returns
    False) rather than recovering just one per cadence tick, so a batch
    of items orphaned by a single crash isn't trickled back one-per-
    reap-interval.
    """
    shutdown_requested = False

    def _request_shutdown(signum: int, frame: FrameType | None) -> None:
        nonlocal shutdown_requested
        logger.info("received signal %s, finishing current item then stopping", signum)
        shutdown_requested = True

    signal.signal(signal.SIGTERM, _request_shutdown)
    signal.signal(signal.SIGINT, _request_shutdown)

    logger.info(
        "webhook queue worker started (poll_interval=%.1fs, reap_interval=%.1fs)",
        poll_interval, reap_interval,
    )
    last_reap_at = time.monotonic()
    while not shutdown_requested:
        if time.monotonic() - last_reap_at >= reap_interval:
            last_reap_at = time.monotonic()
            try:
                reaped_count = 0
                while reap_one_abandoned_webhook():
                    reaped_count += 1
                    if shutdown_requested:
                        break
                if reaped_count:
                    logger.warning(
                        "reaped %d abandoned webhook_queue item(s) (crashed-worker recovery)",
                        reaped_count,
                    )
            except Exception:
                # Same posture as the claim/process loop below: a failure
                # in the reap layer itself (e.g. a brief DB outage) is
                # logged, not fatal -- the next reap_interval tick tries
                # again.
                logger.exception("reap iteration failed")

        if shutdown_requested:
            break

        try:
            processed = process_one_queued_webhook()
        except Exception:
            # A failure in the claim/session-management layer itself
            # (e.g. the database is briefly unreachable) -- log and back
            # off, do not exit the process over a transient outage.
            logger.exception("worker iteration failed outside normal item processing")
            processed = False

        if not processed and not shutdown_requested:
            time.sleep(poll_interval)

    logger.info("webhook queue worker shut down gracefully")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    run_forever()
