"""campos protegidos do payload (sensitive_paths)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-05 18:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("webhooks", "ignored_requests"):
        with op.batch_alter_table(table, schema=None) as batch_op:
            batch_op.add_column(sa.Column("sensitive_enc", sa.Text(), nullable=True))
            batch_op.add_column(sa.Column("sensitive_paths", sa.Text(), nullable=True))


def downgrade() -> None:
    for table in ("ignored_requests", "webhooks"):
        with op.batch_alter_table(table, schema=None) as batch_op:
            batch_op.drop_column("sensitive_paths")
            batch_op.drop_column("sensitive_enc")
