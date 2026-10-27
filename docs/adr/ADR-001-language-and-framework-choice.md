# ADR-001: Language and Framework Choice

- **Status:** Accepted
- **Date:** project baseline (Phase 1)
- **PDF reference:** Section E1 ("Approved Technology Stacks"), Day 1-2
  deliverable ("Write your first Architecture Decision Record explaining
  your language/framework choice")

## Context

The PDF offers three pre-approved stacks (Python/FastAPI, Node.js/TypeScript,
Java/Kotlin) and requires justifying the choice, not just picking the
recommended default.

## Decision

**Python 3.12 + FastAPI + SQLAlchemy 2.x + Alembic + PostgreSQL 15 (via
psycopg3) + pytest.**

## Rationale

- **FastAPI's native Pydantic integration** maps directly onto this
  project's two heaviest requirements: strict request/response schema
  validation (PDF A7) and the auto-generated OpenAPI 3.x specification
  (`docs/api-specification.yaml` is generated *from* the running app, not
  hand-maintained — see that file's own note) — PDF Section E1 lists this
  as the recommended Option 1 combination for exactly this reason.
- **SQLAlchemy 2.x's modern `Mapped[]`/`mapped_column()` style** gives
  precise, explicit column typing (critical for PDF A6.2's "financial
  amounts must never be FLOAT" rule — every amount column in this project
  is `BigInteger`, enforced at the type-checker level, not just by
  convention) and first-class support for `SELECT ... FOR UPDATE` /
  `SELECT ... FOR UPDATE SKIP LOCKED`, both load-bearing for this project's
  concurrency model (state machine locking, Section A8.1; reconciliation's
  work-queue pattern, Section A5.5).
- **Alembic** gives reviewable, incremental migration files — matches the
  PDF's own "clean commit history reflecting daily progress" expectation
  (Part D) better than an ORM that auto-generates schema at runtime.
- **pytest's fixture system**, combined with a rollback-per-test
  `SAVEPOINT` strategy (see `tests/conftest.py`), lets every test exercise
  the *real* PostgreSQL database — including its triggers (the
  append-only audit-log protection, PDF A2.3) and constraints (the
  `routing_config` weights-sum-to-1.0 `CHECK`) — while leaving zero
  residual data. This was judged more valuable for a payment system than
  mocking the database, where a passing test proves less.
- **psycopg3** (not psycopg2) for native async-ready support and because
  it's the actively maintained driver going forward; this project's routes
  are currently sync (`def`, not `async def`) since FastAPI runs sync
  handlers in a worker threadpool automatically — simpler to reason about
  for a project built incrementally over 15 days than mixing sync and
  async code paths from day one.

## Alternatives considered

- **Node.js/TypeScript (Express/Fastify + Prisma):** strong candidate,
  but Prisma's migration model is less transparent for a project graded
  partly on migration-script quality, and TypeScript's structural typing
  is a weaker guardrail against the FLOAT-for-money mistake (A6.2) than
  SQLAlchemy's explicit column types.
- **Java/Kotlin (Spring Boot + JPA/Hibernate):** heavier framework
  overhead for a 15-day solo project; Spring's auto-configuration magic
  would have made some of this project's more deliberate design choices
  (e.g. the explicit two-phase lock-release-call-gateway-reacquire pattern
  in A8.1) harder to audit in code review.

## Consequences

- Every route handler is a sync `def`, relying on FastAPI's automatic
  threadpool dispatch rather than `async`/`await` end to end. Acceptable
  for this project's scale (mock gateways, no real network I/O), but would
  need revisiting for genuine production throughput.
- Pinned dependency versions (not floating ranges) in `pyproject.toml`,
  documented there as reproducing the exact environment this project was
  built and tested against.
