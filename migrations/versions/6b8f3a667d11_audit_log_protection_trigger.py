"""audit log protection trigger

Revision ID: 6b8f3a667d11
Revises: 729c4f4a4d44
Create Date: 2026-10-25 01:58:33.355538

Adds database-level, trigger-based protection against UPDATE/DELETE on the
two append-only tables: transaction_state_log and processed_webhook_events.

This is the DATABASE half of audit-log protection. The other half — a
restricted `payment_app` role with no UPDATE/DELETE grant on these tables —
is documented in docs/database-permissions.md but deliberately NOT created
here, since role creation is a separate, deferred decision.

IMPORTANT: this migration is written but has NOT been applied. See
docs/architecture.md ("Audit log protection") for the full design and its
limitations (notably: a superuser or the table owner can disable or drop
this trigger, so it protects against application bugs and a restricted
app role, not against a deliberate superuser action).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '6b8f3a667d11'
down_revision: Union[str, Sequence[str], None] = '729c4f4a4d44'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


AUDIT_TABLES = ("transaction_state_log", "processed_webhook_events")


def upgrade() -> None:
    """Upgrade schema."""

    op.execute(
        """
        CREATE FUNCTION reject_audit_modification()
        RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION
                'Table % is append-only: % is not permitted on audit records',
                TG_TABLE_NAME, TG_OP;
        END;
        $$ LANGUAGE plpgsql;
        """
    )

    for table in AUDIT_TABLES:
        op.execute(
            f"""
            CREATE TRIGGER trg_{table}_reject_update
            BEFORE UPDATE ON {table}
            FOR EACH ROW EXECUTE FUNCTION reject_audit_modification();
            """
        )
        op.execute(
            f"""
            CREATE TRIGGER trg_{table}_reject_delete
            BEFORE DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION reject_audit_modification();
            """
        )


def downgrade() -> None:
    """Downgrade schema."""
    for table in AUDIT_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_reject_delete ON {table};")
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_reject_update ON {table};")

    op.execute("DROP FUNCTION IF EXISTS reject_audit_modification();")
