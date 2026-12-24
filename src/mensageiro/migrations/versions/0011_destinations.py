"""Destinos: cabeçalhos adicionais e pausa por padrão de URL (D-82)."""

from alembic import op
from sqlalchemy import BigInteger, Column, ForeignKey, Integer, String, Text, UniqueConstraint

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "destinations",
        Column("id", Integer, primary_key=True),
        Column("source_id", Integer, ForeignKey("sources.id"), nullable=False),
        Column("pattern", String(500), nullable=False),
        Column("headers", Text, nullable=False, server_default="[]"),
        Column("paused_at", BigInteger),
        Column("paused_until", BigInteger),
        Column("pause_reason", String(500)),
        Column("created_at", BigInteger, nullable=False),
        Column("updated_at", BigInteger, nullable=False),
        UniqueConstraint("source_id", "pattern", name="uq_destination_pattern"),
    )
    op.add_column("webhooks", Column("paused_left_ms", BigInteger))


def downgrade() -> None:
    op.drop_column("webhooks", "paused_left_ms")
    op.drop_table("destinations")
