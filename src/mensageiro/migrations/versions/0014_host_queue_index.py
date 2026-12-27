"""Índice da fila por destino: a fila grande de um cliente não pesa sobre os outros (D-87)."""

from alembic import op
from sqlalchemy import text

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

QUEUED = text("status = 'pending'")


def upgrade() -> None:
    op.create_index(
        "ix_webhooks_queue",
        "webhooks",
        ["url_host", "next_attempt_at"],
        sqlite_where=QUEUED,
        postgresql_where=QUEUED,
    )


def downgrade() -> None:
    op.drop_index("ix_webhooks_queue", table_name="webhooks")
