# Database Permissions — `payment_app` role (proposed, NOT created)

**Status: deferred.** No role has been created and no permissions have been
changed. This document explains the intended design and exactly how to set
it up when you're ready, without ever putting a password in chat, logs,
source code, or Git.

## Why a dedicated role matters

Right now, the app connects to PostgreSQL using whatever account is in your
`.env` `DATABASE_URL` — most likely a superuser account, since that's what
`psql` typically connects as by default. A superuser can do *anything*,
including things the application should never do by accident: drop tables,
modify the audit log, change other merchants' data outside normal API
logic, etc. A dedicated **least-privilege role** limits the blast radius of
an application bug or a compromised API key to only what the app actually
needs.

## Intended permissions for `payment_app`

| Table | Permissions | Why |
|---|---|---|
| `merchants`, `transactions`, `gateway_routes`, `idempotency_keys`, `webhook_queue`, `gateway_health_metrics`, `reconciliation_log`, `refunds`, `gateway_config`, `routing_config` | `SELECT, INSERT, UPDATE, DELETE` | Normal operational tables the app needs full read/write on. |
| `transaction_state_log`, `processed_webhook_events` | `SELECT, INSERT` only — **no** `UPDATE`/`DELETE` | These are the two append-only audit/dedup tables. Combined with the database trigger in migration `6b8f3a667d11` (see `docs/architecture.md`, Section 6.2), this gives two independent layers of protection against accidental modification. |

The role would **not** be a superuser, would **not** own the database, and
would **not** be used to run Alembic migrations (which need `CREATE TABLE`
etc. — migrations continue to run under your current, more privileged
account).

## The exact SQL (prepared, not run)

```sql
CREATE ROLE payment_app WITH LOGIN PASSWORD '<a_new_password_you_choose>';
GRANT CONNECT ON DATABASE payment_orchestration TO payment_app;
GRANT USAGE ON SCHEMA public TO payment_app;

GRANT SELECT, INSERT, UPDATE, DELETE ON
    merchants, transactions, gateway_routes, idempotency_keys,
    webhook_queue, gateway_health_metrics, reconciliation_log,
    refunds, gateway_config, routing_config
    TO payment_app;

GRANT SELECT, INSERT ON transaction_state_log, processed_webhook_events
    TO payment_app;
```

This can't be written as an Alembic migration file yet, because
`CREATE ROLE`/`GRANT` statements referencing table names only work after
those tables exist, and because a migration that creates a role would
embed a password-setting step — which shouldn't live in a version-controlled
file at all, even as a placeholder. It will be run as a one-off
administrative script when you approve it.

## How to set the password securely, when you're ready

1. **You** choose a new password — don't reuse the one already in `.env`
   (and recall from earlier in this project that one may already need
   rotating regardless, from the earlier accidental exposure).
2. Add a **second** line to your `.env` file (which is already git-ignored):
   ```
   APP_DB_PASSWORD=<your_new_password>
   ```
3. Tell me you've done this (just "done" — never paste the password itself
   into chat).
4. I will write a short script that reads `APP_DB_PASSWORD` from the
   environment (the same `python-dotenv` pattern already used for database
   verification earlier in this project) and runs the `CREATE ROLE`/`GRANT`
   statements above, substituting the password programmatically. The value
   is never printed, logged, or included in any file I write.
5. Once the role exists, you'd update `DATABASE_URL` in `.env` to use
   `payment_app` for the application's day-to-day connection, while keeping
   (or creating a separate `MIGRATION_DATABASE_URL`) a more privileged
   connection string for running Alembic migrations.

## Limitations (same as noted in docs/architecture.md, Section 6.2)

- A superuser can still `GRANT` these permissions back, or connect as a
  different, more privileged role entirely. This design protects against
  the *application's normal connection* misbehaving — not against a
  deliberate superuser action.
- This only protects the database. It does nothing about secrets inside
  logs or exception messages — that's the separate PII/secret redaction
  work specified in `docs/architecture.md`, Section 6.4.

## Status

Not created. Waiting for your explicit go-ahead and your own password
choice, per the steps above.
