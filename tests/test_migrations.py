"""Migrations aplicadas devem corresponder ao esquema declarado em ``schema.py``."""

from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext

from mensageiro.db import current_revision, head_revision
from mensageiro.schema import metadata


def test_schema_matches_migrations(services):
    assert current_revision(services.db) == head_revision(services.db)
    with services.db.engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), metadata)
    assert diff == []


def test_migrate_is_idempotent(services):
    from mensageiro.db import migrate

    migrate(services.db)
    migrate(services.db)
    assert current_revision(services.db) == head_revision(services.db)
