"""Idempotency service.

Implements the pattern specified in docs/architecture.md Section 6.1 and
PDF Sections A4.1/A8.2: an atomic INSERT ... ON CONFLICT DO NOTHING against
the composite primary key (merchant_id, key), never a "check then insert"
race. See docs/architecture.md for the full design writeup.

This service is standalone and reusable: it does not know about payments,
gateways, or transactions. The caller is responsible for:
  - choosing what to put in `request_data` (the fields that define the
    request's business identity -- NOT volatile fields like client
    timestamps or trace IDs, which would make an identical retry hash
    differently and defeat the whole point)
  - redacting anything sensitive from `response_body` *before* calling
    complete()/fail() -- this service stores exactly what it's given,
    the same "redact before persistence" contract used for
    transaction_state_log.gateway_response elsewhere in this project.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.exceptions import IdempotencyKeyConflictError, IdempotencyKeyInProgressError
from app.models.idempotency_key import IdempotencyKey


@dataclass
class IdempotencyResult:
    """Returned by IdempotencyService.begin().

    outcome == "proceed": no prior result exists for this exact request.
    The caller should do the actual work, then call complete() on
    confirmed success or fail() on *confirmed* failure. `is_retry_of_failed`
    is True when this is reclaiming a key whose previous attempt was
    explicitly marked FAILED (not merely interrupted).

    outcome == "cached": an identical request already completed
    successfully. `response_code`/`response_body` are the original result
    -- the caller should return these directly and do no new work.
    """

    outcome: Literal["proceed", "cached"]
    request_hash: str
    is_retry_of_failed: bool = False
    response_code: int | None = None
    response_body: dict[str, Any] | None = None


class IdempotencyService:
    @staticmethod
    def hash_request(request_data: dict[str, Any]) -> str:
        """Deterministic SHA-256 hash of `request_data`.

        Canonicalised via json.dumps(sort_keys=True, separators=(",", ":"))
        so the same logical data always hashes identically regardless of
        key order. The caller decides what goes into `request_data` --
        this function does not attempt to guess which fields are volatile;
        see the module docstring.
        """
        canonical = json.dumps(request_data, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def begin(
        self,
        session: Session,
        merchant_id: uuid.UUID,
        key: str,
        request_data: dict[str, Any],
    ) -> IdempotencyResult:
        """Call this before doing any work for a request carrying an
        Idempotency-Key header.

        Commits internally before returning an outcome="proceed" result --
        by design, no database lock or open transaction is held once this
        method returns, so the caller is free to make a slow external
        (future: gateway) call afterward without blocking anything else.

        Raises IdempotencyKeyConflictError if this key was already used
        with different request data. Raises IdempotencyKeyInProgressError
        if another request with this exact key is currently PROCESSING
        (including the interrupted-request case -- see module docstring
        and docs/architecture.md: a PROCESSING row is never auto-reclaimed
        by this method, only a confirmed FAILED one is).
        """
        request_hash = self.hash_request(request_data)

        insert_stmt = (
            pg_insert(IdempotencyKey)
            .values(
                merchant_id=merchant_id,
                key=key,
                request_hash=request_hash,
                status="PROCESSING",
            )
            .on_conflict_do_nothing(index_elements=["merchant_id", "key"])
            .returning(IdempotencyKey.merchant_id)
        )
        won_insert = session.execute(insert_stmt).first() is not None
        if won_insert:
            session.commit()
            return IdempotencyResult(outcome="proceed", request_hash=request_hash)

        # Did not win the insert -- ON CONFLICT DO NOTHING means no error
        # occurred and nothing needs to be rolled back; simply inspect the
        # row that already exists.
        existing = session.execute(
            select(IdempotencyKey).where(
                IdempotencyKey.merchant_id == merchant_id, IdempotencyKey.key == key
            )
        ).scalar_one()

        if existing.request_hash != request_hash:
            raise IdempotencyKeyConflictError(merchant_id, key)

        if existing.status == "PROCESSING":
            raise IdempotencyKeyInProgressError(merchant_id, key)

        if existing.status == "COMPLETED":
            return IdempotencyResult(
                outcome="cached",
                request_hash=request_hash,
                response_code=existing.response_code,
                response_body=existing.response_body,
            )

        # status == "FAILED": a confirmed prior failure, same request data.
        # Safe to retry -- but reclaim it atomically in case two retries
        # race each other for the same failed key.
        reclaim_stmt = (
            update(IdempotencyKey)
            .where(
                IdempotencyKey.merchant_id == merchant_id,
                IdempotencyKey.key == key,
                IdempotencyKey.status == "FAILED",
            )
            .values(status="PROCESSING", updated_at=func.now())
            .returning(IdempotencyKey.merchant_id)
        )
        reclaimed = session.execute(reclaim_stmt).first() is not None
        if not reclaimed:
            # Someone else reclaimed it between our SELECT and this UPDATE.
            # The UPDATE itself matched zero rows (no error), so there is
            # nothing to roll back -- just report the key as in progress.
            raise IdempotencyKeyInProgressError(merchant_id, key)
        session.commit()
        return IdempotencyResult(outcome="proceed", request_hash=request_hash, is_retry_of_failed=True)

    def complete(
        self,
        session: Session,
        merchant_id: uuid.UUID,
        key: str,
        response_code: int,
        response_body: dict[str, Any] | None = None,
        *,
        commit: bool = True,
    ) -> None:
        """Call this after begin() returned outcome="proceed" AND the work
        confirmedly succeeded. Marks the key COMPLETED and caches the
        result for future identical retries.

        `commit=False` (see docs/performance-diagnosis-p95.md): batches
        this write into a commit the caller is about to make anyway for
        other writes in the same request (e.g. the final state
        transition). Safe because this is always the LAST write in the
        request before the response is returned -- see that call site for
        why deferring this specific commit cannot produce a worse outcome
        than this project's existing "leave it PROCESSING" safe fallback.
        """
        session.execute(
            update(IdempotencyKey)
            .where(IdempotencyKey.merchant_id == merchant_id, IdempotencyKey.key == key)
            .values(status="COMPLETED", response_code=response_code,
                     response_body=response_body, updated_at=func.now())
        )
        if commit:
            session.commit()
        else:
            session.flush()

    def fail(
        self,
        session: Session,
        merchant_id: uuid.UUID,
        key: str,
        response_code: int | None = None,
        response_body: dict[str, Any] | None = None,
    ) -> None:
        """Call this ONLY when the work *confirmedly* failed (e.g. the
        gateway returned a clean decline) -- never for an ambiguous or
        unexpected exception where the outcome is actually unknown.

        Marking a key FAILED means "safe to retry" (begin() will reclaim
        it). If you don't actually know whether the underlying operation
        succeeded or failed, do NOT call this -- let the row stay
        PROCESSING. A stuck PROCESSING row deliberately does *not* get
        auto-retried by begin(); resolving it requires a human/future
        reconciliation process, not a blind retry that could double-charge.
        See docs/architecture.md for why this is a deliberate limitation,
        not an oversight.
        """
        session.execute(
            update(IdempotencyKey)
            .where(IdempotencyKey.merchant_id == merchant_id, IdempotencyKey.key == key)
            .values(status="FAILED", response_code=response_code,
                     response_body=response_body, updated_at=func.now())
        )
        session.commit()
