"""Ambiente Alembic: usa a conexão fornecida por ``mensageiro.db.migrate``."""

from __future__ import annotations

from alembic import context

from mensageiro.config import get_settings
from mensageiro.db import make_engine
from mensageiro.schema import metadata

config = context.config
target_metadata = metadata


def run() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:
        context.configure(
            connection=connection, target_metadata=target_metadata, render_as_batch=True
        )
        with context.begin_transaction():
            context.run_migrations()
        return
    settings = config.attributes.get("settings") or get_settings()
    engine = make_engine(settings)
    with engine.connect() as conn:
        context.configure(connection=conn, target_metadata=target_metadata, render_as_batch=True)
        with context.begin_transaction():
            context.run_migrations()
        conn.commit()


run()
