"""Monitoramento opcional da atividade dos publicadores."""

from alembic import op
from sqlalchemy import BigInteger, Column, Integer

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "sources", Column("max_silence_minutes", Integer, nullable=False, server_default="0")
    )
    op.add_column("sources", Column("monitor_since", BigInteger))
    op.add_column("sources", Column("last_publication_at", BigInteger))


def downgrade() -> None:
    for name in ("last_publication_at", "monitor_since", "max_silence_minutes"):
        op.drop_column("sources", name)
