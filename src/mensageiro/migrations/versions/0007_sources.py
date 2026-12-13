"""Aplicações, credenciais e identidade composta. A aplicação 1 preserva a instalação."""

from alembic import op
from sqlalchemy import BigInteger, Column, ForeignKey, Integer, MetaData, String, Table, inspect

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

metadata = MetaData()

sources = Table(
    "sources",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("slug", String(48), nullable=False, unique=True),
    Column("name", String(100), nullable=False),
    Column("enabled", Integer, nullable=False, server_default="1"),
)
source_tokens = Table(
    "source_tokens",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("source_id", Integer, ForeignKey("sources.id"), nullable=False),
    Column("token_hash", String(64), unique=True, nullable=False),
    Column("name", String(100), nullable=False),
    Column("role", String(16), nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("expires_at", BigInteger),
    Column("revoked_at", BigInteger),
    Column("last_used_at", BigInteger),
    Column("last_ip", String(64)),
    Column("user_agent", String(200)),
)


def upgrade() -> None:
    conn = op.get_bind()
    sources.create(conn)
    source_tokens.create(conn)
    cfg = op.get_context().config
    assert cfg is not None
    slug = cfg.attributes["settings"].default_source
    conn.execute(sources.insert().values(slug=slug, name=slug))
    # Dar nomes às constraints anônimas do SQLite para a cópia em lote.
    names = {"uq": "uq_%(table_name)s_%(column_0_name)s", "pk": "pk_%(table_name)s"}
    unique = next(
        c["name"]
        for c in inspect(conn).get_unique_constraints("webhooks")
        if c["column_names"] == ["key"]
    )
    with op.batch_alter_table("webhooks", naming_convention=names) as batch:
        batch.add_column(Column("source_id", Integer, nullable=False, server_default="1"))
        batch.drop_constraint(unique or "uq_webhooks_key", type_="unique")
        batch.create_unique_constraint("uq_source_key", ["source_id", "key"])
    op.add_column(
        "ignored_requests", Column("source_id", Integer, nullable=False, server_default="1")
    )
    pk = inspect(conn).get_pk_constraint("share_links")["name"]
    with op.batch_alter_table("share_links", naming_convention=names) as batch:
        batch.add_column(Column("source_id", Integer, nullable=False, server_default="1"))
        batch.drop_constraint(pk or "pk_share_links", type_="primary")
        batch.create_primary_key("pk_share_sources", ["source_id", "user_id"])


def downgrade() -> None:
    raise RuntimeError("Restaure o backup anterior à migração de aplicações.")
