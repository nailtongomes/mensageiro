"""user_id, flag terminal, pedidos ignorados e auditoria

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-05 12:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

PK = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    with op.batch_alter_table("webhooks", schema=None) as batch_op:
        batch_op.add_column(sa.Column("user_id", sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column("terminal", sa.Integer(), nullable=False, server_default="0"))
        batch_op.create_index("ix_webhooks_user", ["user_id", "status"], unique=False)
    with op.batch_alter_table("webhook_revisions", schema=None) as batch_op:
        batch_op.add_column(sa.Column("terminal", sa.Integer(), nullable=False, server_default="0"))

    op.create_table(
        "ignored_requests",
        sa.Column("id", PK, autoincrement=True, nullable=False),
        sa.Column("key", sa.String(length=255), nullable=False),
        sa.Column("user_id", sa.String(length=255), nullable=True),
        sa.Column("reason", sa.String(length=32), nullable=False),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("url_host", sa.String(length=255), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("source_version", sa.BigInteger(), nullable=True),
        sa.Column("terminal", sa.Integer(), nullable=False),
        sa.Column("event", sa.String(length=255), nullable=True),
        sa.Column("labels", sa.Text(), nullable=True),
        sa.Column("policy", sa.Text(), nullable=True),
        sa.Column("secret_enc", sa.Text(), nullable=True),
        sa.Column("current_revision", sa.Integer(), nullable=True),
        sa.Column("repeat_count", sa.Integer(), nullable=False),
        sa.Column("received_at", sa.BigInteger(), nullable=False),
        sa.Column("last_seen_at", sa.BigInteger(), nullable=False),
        sa.Column("resolved_at", sa.BigInteger(), nullable=True),
        sa.Column("resolved_by", sa.String(length=64), nullable=True),
        sa.Column("release_revision", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("ignored_requests", schema=None) as batch_op:
        batch_op.create_index("ix_ignored_key", ["key", "status"], unique=False)
        batch_op.create_index("ix_ignored_seen", ["last_seen_at"], unique=False)
        batch_op.create_index("ix_ignored_user", ["user_id", "last_seen_at"], unique=False)

    op.create_table(
        "audit_log",
        sa.Column("id", PK, autoincrement=True, nullable=False),
        sa.Column("at", sa.BigInteger(), nullable=False),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("target", sa.Text(), nullable=True),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("audit_log", schema=None) as batch_op:
        batch_op.create_index("ix_audit_at", ["at"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("audit_log", schema=None) as batch_op:
        batch_op.drop_index("ix_audit_at")
    op.drop_table("audit_log")
    with op.batch_alter_table("ignored_requests", schema=None) as batch_op:
        batch_op.drop_index("ix_ignored_user")
        batch_op.drop_index("ix_ignored_seen")
        batch_op.drop_index("ix_ignored_key")
    op.drop_table("ignored_requests")
    with op.batch_alter_table("webhook_revisions", schema=None) as batch_op:
        batch_op.drop_column("terminal")
    with op.batch_alter_table("webhooks", schema=None) as batch_op:
        batch_op.drop_index("ix_webhooks_user")
        batch_op.drop_column("terminal")
        batch_op.drop_column("user_id")
