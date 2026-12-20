"""Histórico mínimo de incidentes encerrados."""

from alembic import op
from sqlalchemy import BigInteger, Column, Integer, String

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "resolved_incidents",
        Column(
            "id",
            BigInteger().with_variant(Integer(), "sqlite"),
            primary_key=True,
            autoincrement=True,
        ),
        Column("code", String(255), nullable=False),
        Column("severity", String(16), nullable=False),
        Column("since", BigInteger, nullable=False),
        Column("last_seen", BigInteger, nullable=False),
        Column("resolved_at", BigInteger, nullable=False),
    )
    op.create_index("ix_incidents_resolved", "resolved_incidents", ["resolved_at", "id"])


def downgrade() -> None:
    op.drop_table("resolved_incidents")
