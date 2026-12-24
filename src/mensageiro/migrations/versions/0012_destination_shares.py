"""Link de painel compartilhado por destino (D-84)."""

from alembic import op
from sqlalchemy import BigInteger, Column, ForeignKey, Integer, String, UniqueConstraint

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "destination_shares",
        Column("id", Integer, primary_key=True),
        Column("source_id", Integer, ForeignKey("sources.id"), nullable=False),
        Column("pattern", String(500), nullable=False),
        Column("token_hash", String(64), nullable=False, unique=True),
        Column("created_at", BigInteger, nullable=False),
        Column("created_by", String(64), nullable=False),
        Column("last_used_at", BigInteger),
        UniqueConstraint("source_id", "pattern", name="uq_destination_share_pattern"),
    )


def downgrade() -> None:
    op.drop_table("destination_shares")
