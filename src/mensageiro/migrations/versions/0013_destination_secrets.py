"""Secret de assinatura por destino e link de uso único para entregá-lo (D-85)."""

from alembic import op
from sqlalchemy import BigInteger, Column, ForeignKey, Integer, String, Text

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

COLUMNS = (
    ("secret_enc", Text),
    ("secret_set_at", BigInteger),
    ("secret_prev_enc", Text),
    ("secret_prev_until", BigInteger),
)


def upgrade() -> None:
    for name, kind in COLUMNS:
        op.add_column("destinations", Column(name, kind(), nullable=True))
    op.create_table(
        "secret_links",
        Column("id", Integer, primary_key=True),
        Column(
            "destination_id", Integer, ForeignKey("destinations.id"), nullable=False, unique=True
        ),
        Column("token_hash", String(64), nullable=False, unique=True),
        Column("created_at", BigInteger, nullable=False),
        Column("created_by", String(64), nullable=False),
        Column("expires_at", BigInteger, nullable=False),
        Column("used_at", BigInteger, nullable=True),
    )


def downgrade() -> None:
    op.drop_table("secret_links")
    for name, _ in COLUMNS:
        op.drop_column("destinations", name)
