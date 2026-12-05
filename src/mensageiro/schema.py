"""Tabelas (SQLAlchemy Core). Timestamps são inteiros em milissegundos desde a época (UTC).

Mantido em sincronia com as migrations em ``mensageiro/migrations/versions``.
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Column,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
)

# BIGINT no Postgres, INTEGER (rowid) no SQLite.
PK = BigInteger().with_variant(Integer(), "sqlite")

metadata = MetaData()

# Uma linha por chave: estado atual da solicitação.
webhooks = Table(
    "webhooks",
    metadata,
    Column("id", PK, primary_key=True, autoincrement=True),
    Column("key", String(255), nullable=False, unique=True),
    Column("status", String(16), nullable=False),  # pending|delivered|expired|cancelled
    Column("revision", Integer, nullable=False),
    Column("source_version", BigInteger, nullable=True),
    Column("content_hash", String(64), nullable=False),
    Column("url", Text, nullable=False),
    Column("url_host", String(255), nullable=False),
    Column("payload", Text, nullable=True),  # NULL depois da compactação
    Column("event", String(255), nullable=True),
    Column("policy", Text, nullable=True),  # JSON com sobrescritas da política de entrega
    Column("message_id", String(64), nullable=False),
    Column("replay_of_revision", Integer, nullable=True),
    Column("secret_enc", Text, nullable=False),
    Column("secret_prev_enc", Text, nullable=True),
    Column("secret_prev_until", BigInteger, nullable=True),
    Column("attempts", Integer, nullable=False, default=0),
    Column("next_attempt_at", BigInteger, nullable=True),
    Column("expires_at", BigInteger, nullable=True),
    Column("lease_token", String(64), nullable=True),
    Column("lease_expires_at", BigInteger, nullable=True),
    Column("last_attempt_at", BigInteger, nullable=True),
    Column("last_status_code", Integer, nullable=True),
    Column("last_error", Text, nullable=True),
    Column("revision_created_at", BigInteger, nullable=False),
    Column("created_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False),
    Column("finished_at", BigInteger, nullable=True),  # entregue/expirado/cancelado
    Column("finish_reason", String(32), nullable=True),
    Column("compacted", Integer, nullable=False, default=0),
)
Index("ix_webhooks_due", webhooks.c.status, webhooks.c.next_attempt_at)
Index("ix_webhooks_finished", webhooks.c.status, webhooks.c.finished_at)
Index("ix_webhooks_host", webhooks.c.url_host, webhooks.c.status)
Index("ix_webhooks_event", webhooks.c.event, webhooks.c.status)
Index("ix_webhooks_updated", webhooks.c.updated_at)

# Rótulos livres (ex.: user_id=42) para filtros e agrupamentos.
labels = Table(
    "webhook_labels",
    metadata,
    Column("webhook_id", PK, ForeignKey("webhooks.id", ondelete="CASCADE"), primary_key=True),
    Column("name", String(64), primary_key=True),
    Column("value", String(255), nullable=False),
)
Index("ix_labels_name_value", labels.c.name, labels.c.value)

# Histórico resumido de revisões (sem payload).
revisions = Table(
    "webhook_revisions",
    metadata,
    Column("id", PK, primary_key=True, autoincrement=True),
    Column("webhook_id", PK, ForeignKey("webhooks.id", ondelete="CASCADE"), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("source_version", BigInteger, nullable=True),
    Column("content_hash", String(64), nullable=False),
    Column("message_id", String(64), nullable=False),
    Column("kind", String(16), nullable=False),  # revision | replay
    Column("created_at", BigInteger, nullable=False),
    Column("outcome", String(16), nullable=True),  # delivered|superseded|expired|cancelled
    UniqueConstraint("webhook_id", "message_id", name="uq_revisions_message"),
)
Index("ix_revisions_webhook", revisions.c.webhook_id, revisions.c.id)

# Tentativas de entrega (limitadas por chave e por idade).
attempts = Table(
    "delivery_attempts",
    metadata,
    Column("id", PK, primary_key=True, autoincrement=True),
    Column("webhook_id", PK, ForeignKey("webhooks.id", ondelete="CASCADE"), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("message_id", String(64), nullable=False),
    Column("attempt", Integer, nullable=False),
    Column("url_host", String(255), nullable=False),
    Column("started_at", BigInteger, nullable=False),
    Column("duration_ms", Integer, nullable=False),
    Column("status_code", Integer, nullable=True),
    Column("success", Integer, nullable=False),
    Column("outcome", String(16), nullable=False),  # delivered|failed|superseded
    Column("error", Text, nullable=True),
    Column("response_excerpt", Text, nullable=True),
)
Index("ix_attempts_webhook", attempts.c.webhook_id, attempts.c.id)
Index("ix_attempts_started", attempts.c.started_at)

workers = Table(
    "workers",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("hostname", String(255), nullable=False),
    Column("mode", String(16), nullable=False),
    Column("version", String(32), nullable=False),
    Column("started_at", BigInteger, nullable=False),
    Column("heartbeat_at", BigInteger, nullable=False),
    Column("in_flight", Integer, nullable=False, default=0),
)

alert_state = Table(
    "alert_state",
    metadata,
    Column("id", String(255), primary_key=True),
    Column("severity", String(16), nullable=False),
    Column("since", BigInteger, nullable=False),
    Column("last_seen", BigInteger, nullable=False),
    Column("notified_at", BigInteger, nullable=True),
    Column("summary", Text, nullable=False),
)
