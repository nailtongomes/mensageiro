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
    text,
)

# BIGINT no Postgres, INTEGER (rowid) no SQLite.
PK = BigInteger().with_variant(Integer(), "sqlite")

metadata = MetaData()

sources = Table(
    "sources",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("slug", String(48), nullable=False, unique=True),
    Column("name", String(100), nullable=False),
    Column("enabled", Integer, nullable=False, server_default="1"),
    Column("max_silence_minutes", Integer, nullable=False, server_default="0"),
    Column("monitor_since", BigInteger),
    Column("last_publication_at", BigInteger),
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


# Destinos (D-82): cabeçalhos adicionais e pausa por padrão de URL, em cada aplicação.
destinations = Table(
    "destinations",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("source_id", Integer, ForeignKey("sources.id"), nullable=False),
    Column("pattern", String(500), nullable=False),
    Column("headers", Text, nullable=False, server_default="[]"),  # JSON: [{name, value}]
    Column("paused_at", BigInteger),
    Column("paused_until", BigInteger),
    Column("pause_reason", String(500)),
    # Secret de assinatura do destino (D-85), somado ao de cada chave. NULL: só o da chave.
    Column("secret_enc", Text),
    Column("secret_set_at", BigInteger),
    Column("secret_prev_enc", Text),
    Column("secret_prev_until", BigInteger),
    Column("created_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False),
    UniqueConstraint("source_id", "pattern", name="uq_destination_pattern"),
)


# Uma linha por chave: estado atual da solicitação.
webhooks = Table(
    "webhooks",
    metadata,
    Column("id", PK, primary_key=True, autoincrement=True),
    Column("source_id", Integer, nullable=False, server_default="1"),
    Column("key", String(255), nullable=False),
    UniqueConstraint("source_id", "key", name="uq_source_key"),
    # Dono do pedido no sistema de origem (ex.: o cliente que recebe o webhook).
    Column("user_id", String(255), nullable=True),
    Column("status", String(16), nullable=False),  # pending|delivered|expired|cancelled
    Column("revision", Integer, nullable=False),
    Column("source_version", BigInteger, nullable=True),
    Column("content_hash", String(64), nullable=False),
    Column("url", Text, nullable=False),
    Column("url_host", String(255), nullable=False),
    Column("payload", Text, nullable=True),  # NULL depois da compactação
    # Campos protegidos (D-36): valores reais cifrados e a lista de caminhos (JSON).
    Column("sensitive_enc", Text, nullable=True),
    Column("sensitive_paths", Text, nullable=True),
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
    # 1 = a revisão atual é um estado terminal da origem: a chave fica fechada para novos PUTs.
    Column("terminal", Integer, nullable=False, default=0),
    # Destino pausado (D-82): prazo que restava ao parar. Enquanto preenchido, next_attempt_at e
    # expires_at ficam NULL: a pendente sai da fila e o prazo não corre.
    Column("paused_left_ms", BigInteger, nullable=True),
)
Index("ix_webhooks_due", webhooks.c.status, webhooks.c.next_attempt_at)
Index("ix_webhooks_finished", webhooks.c.status, webhooks.c.finished_at)
Index("ix_webhooks_host", webhooks.c.url_host, webhooks.c.status)
Index("ix_webhooks_event", webhooks.c.event, webhooks.c.status)
Index("ix_webhooks_updated", webhooks.c.updated_at)
Index("ix_webhooks_user", webhooks.c.user_id, webhooks.c.status)
# Fila por destino (D-87): reservar pulando a fila grande de um cliente, e reagendá-la, sem
# percorrer linha a linha. Parcial: as finalizadas, quase toda a tabela, ficam de fora.
QUEUED = text("status = 'pending'")
Index(
    "ix_webhooks_queue",
    webhooks.c.url_host,
    webhooks.c.next_attempt_at,
    sqlite_where=QUEUED,
    postgresql_where=QUEUED,
)
# Resumo: revisões criadas na janela (sem filtro de status).
Index("ix_webhooks_revision_created", webhooks.c.revision_created_at)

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
    Column("terminal", Integer, nullable=False, default=0),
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

# Pedidos recebidos e não aplicados (ex.: chave fechada por estado terminal), com o motivo.
# Guardam o pedido completo para que um falso positivo possa ser liberado depois.
ignored = Table(
    "ignored_requests",
    metadata,
    Column("id", PK, primary_key=True, autoincrement=True),
    Column("source_id", Integer, nullable=False, server_default="1"),
    Column("key", String(255), nullable=False),
    Column("user_id", String(255), nullable=True),
    Column("reason", String(32), nullable=False),  # terminal | spool_conflict | spool_stale
    Column("detail", Text, nullable=True),
    Column("status", String(16), nullable=False),  # ignored | released | dismissed
    Column("content_hash", String(64), nullable=False),
    Column("url", Text, nullable=False),
    Column("url_host", String(255), nullable=False),
    Column("payload", Text, nullable=False),
    Column("sensitive_enc", Text, nullable=True),
    Column("sensitive_paths", Text, nullable=True),
    Column("source_version", BigInteger, nullable=True),
    Column("terminal", Integer, nullable=False, default=0),
    Column("event", String(255), nullable=True),
    Column("labels", Text, nullable=True),  # JSON
    Column("policy", Text, nullable=True),  # JSON
    Column("secret_enc", Text, nullable=True),
    Column("current_revision", Integer, nullable=True),  # revisão da chave quando foi ignorado
    Column("repeat_count", Integer, nullable=False, default=1),
    Column("received_at", BigInteger, nullable=False),
    Column("last_seen_at", BigInteger, nullable=False),
    Column("resolved_at", BigInteger, nullable=True),
    Column("resolved_by", String(64), nullable=True),
    Column("release_revision", Integer, nullable=True),
)
Index("ix_ignored_key", ignored.c.key, ignored.c.status)
Index("ix_ignored_seen", ignored.c.last_seen_at)
Index("ix_ignored_user", ignored.c.user_id, ignored.c.last_seen_at)

# Ações administrativas (abortar em lote, exportar, liberar, reenviar...): quem, quando, o quê.
audit_log = Table(
    "audit_log",
    metadata,
    Column("id", PK, primary_key=True, autoincrement=True),
    Column("at", BigInteger, nullable=False),
    Column("actor", String(64), nullable=False),  # impressão digital do token
    Column("action", String(32), nullable=False),
    Column("target", Text, nullable=True),  # chave, id ou filtros (JSON)
    Column("count", Integer, nullable=False, default=0),
    Column("note", Text, nullable=True),
)
Index("ix_audit_at", audit_log.c.at)

# Link de painel compartilhado por cliente (D-44): um ativo por user_id; só o hash do token.
share_links = Table(
    "share_links",
    metadata,
    Column("source_id", Integer, primary_key=True, server_default="1"),
    Column("user_id", String(255), primary_key=True),
    Column("token_hash", String(64), nullable=False, unique=True),
    Column("created_at", BigInteger, nullable=False),
    Column("created_by", String(64), nullable=False),
    Column("last_used_at", BigInteger, nullable=True),
)

# Link de painel compartilhado por destino (D-84): um ativo por padrão; só o hash do token.
# Link de uso único que entrega ao cliente o secret do destino (D-85). Só o hash do token.
secret_links = Table(
    "secret_links",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("destination_id", Integer, ForeignKey("destinations.id"), nullable=False, unique=True),
    Column("token_hash", String(64), nullable=False, unique=True),
    Column("created_at", BigInteger, nullable=False),
    Column("created_by", String(64), nullable=False),
    Column("expires_at", BigInteger, nullable=False),
    Column("used_at", BigInteger, nullable=True),
)
destination_shares = Table(
    "destination_shares",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("source_id", Integer, ForeignKey("sources.id"), nullable=False),
    Column("pattern", String(500), nullable=False),
    Column("token_hash", String(64), nullable=False, unique=True),
    Column("created_at", BigInteger, nullable=False),
    Column("created_by", String(64), nullable=False),
    Column("last_used_at", BigInteger, nullable=True),
    UniqueConstraint("source_id", "pattern", name="uq_destination_share_pattern"),
)

# IPs banidos por token inválido (D-51): valem até alguém remover (painel, API ou CLI).
ip_bans = Table(
    "ip_bans",
    metadata,
    Column("ip", String(64), primary_key=True),
    Column("banned_at", BigInteger, nullable=False),
    Column("failures", Integer, nullable=False),
    Column("last_route", String(255), nullable=True),
    Column("user_agent", String(255), nullable=True),
    Column("reason", String(255), nullable=False),
)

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
    # Gravidade do último aviso enviado: só a piora além dela notifica na hora.
    Column("notified_severity", String(16), nullable=True),
    Column("summary", Text, nullable=False),
)

supervisors = Table(
    "supervisors",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("source_id", Integer, ForeignKey("sources.id")),
    Column("name", String(100), nullable=False),
    Column("token_hash", String(64), nullable=False, unique=True),
    Column("created_at", BigInteger, nullable=False),
    Column("expires_at", BigInteger, nullable=False),
    Column("last_used_at", BigInteger),
    Column("revoked_at", BigInteger),
)

incidents = Table(
    "resolved_incidents",
    metadata,
    Column("id", PK, primary_key=True, autoincrement=True),
    Column("code", String(255), nullable=False),
    Column("severity", String(16), nullable=False),
    Column("since", BigInteger, nullable=False),
    Column("last_seen", BigInteger, nullable=False),
    Column("resolved_at", BigInteger, nullable=False),
)
Index("ix_incidents_resolved", incidents.c.resolved_at, incidents.c.id)
