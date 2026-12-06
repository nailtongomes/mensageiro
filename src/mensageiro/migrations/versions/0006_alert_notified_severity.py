"""Gravidade já notificada do alerta e índice das revisões por data

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-06 12:00:00

- ``alert_state.notified_severity``: a gravidade do último aviso enviado. Com ela, só a piora
  além do que já foi avisado notifica na hora (antes, cada oscilação aviso ↔ crítico notificava).
- ``ix_webhooks_revision_created``: o resumo conta as revisões criadas na janela
  (``revision_created_at``) sem outro filtro; sem índice, lia a tabela inteira.

Só ``ADD COLUMN`` e ``CREATE INDEX``: nada de recriar a tabela ``webhooks`` no SQLite.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("alert_state", sa.Column("notified_severity", sa.String(length=16)))
    # Alertas já avisados antes da atualização: a gravidade avisada é a gravada.
    op.execute("UPDATE alert_state SET notified_severity = severity WHERE notified_at IS NOT NULL")
    op.create_index(
        "ix_webhooks_revision_created", "webhooks", ["revision_created_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_webhooks_revision_created", table_name="webhooks")
    with op.batch_alter_table("alert_state", schema=None) as batch_op:
        batch_op.drop_column("notified_severity")
