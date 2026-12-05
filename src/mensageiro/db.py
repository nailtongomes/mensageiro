"""Engine, transações e migrations para SQLite e PostgreSQL."""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, Engine, create_engine, event, text
from sqlalchemy.engine import make_url

from .config import Settings

log = logging.getLogger(__name__)

MIGRATIONS_LOCK_ID = 7_312_004_001
MAINTENANCE_LOCK_ID = 7_312_004_002


class Database:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.engine = make_engine(settings)
        self.dialect = self.engine.dialect.name
        self.is_sqlite = self.dialect == "sqlite"
        # SQLite aceita um escritor por vez. Serializar no processo evita que dezenas de
        # threads disputem o lock do arquivo (e o GIL) e estourem o busy_timeout; o
        # busy_timeout continua cobrindo a disputa entre processos.
        self._write_lock = threading.RLock()

    @contextmanager
    def read(self) -> Iterator[Connection]:
        with self.engine.connect() as conn, conn.begin():
            yield conn

    @contextmanager
    def write(self, bounded: bool = False) -> Iterator[Connection]:
        """Transação de escrita. No SQLite usa BEGIN IMMEDIATE para evitar upgrade de lock.

        ``bounded=True`` (ingestão): espera no máximo ``INGEST_DB_TIMEOUT_MS`` por locks e pela
        execução; ao estourar, levanta erro e o PUT vai para o spool em vez de travar.
        """
        timeout_ms = self.settings.ingest_db_timeout_ms
        if not self.is_sqlite:
            with self.engine.connect() as conn, conn.begin():
                if bounded:
                    conn.exec_driver_sql(
                        f"SET LOCAL lock_timeout = {int(timeout_ms)}; "
                        f"SET LOCAL statement_timeout = {int(timeout_ms)}"
                    )
                yield conn
            return
        wait = timeout_ms / 1000 if bounded else self.settings.sqlite_busy_timeout_ms / 1000 * 6
        if not self._write_lock.acquire(timeout=wait):
            from .spool import DatabaseUnavailable

            raise DatabaseUnavailable("fila de escrita do SQLite não andou a tempo")
        try:
            with self.engine.connect() as conn:
                conn.execution_options(sqlite_immediate=True)
                # Na ingestão, o lock do arquivo também espera só o limite da ingestão.
                # Direto no driver: pela Connection, o PRAGMA abriria a transação antes do BEGIN.
                default = int(self.settings.sqlite_busy_timeout_ms)
                busy = int(timeout_ms) if bounded else default
                raw = conn.connection.driver_connection
                assert raw is not None
                if busy != default:
                    raw.execute(f"PRAGMA busy_timeout={busy}")
                try:
                    with conn.begin():
                        yield conn
                finally:
                    if busy != default:
                        raw.execute(f"PRAGMA busy_timeout={default}")
        finally:
            self._write_lock.release()

    def ping(self) -> None:
        with self.engine.connect() as conn:
            conn.execute(text("SELECT 1"))

    def sqlite_path(self) -> Path | None:
        if not self.is_sqlite:
            return None
        database = make_url(self.settings.database_url).database
        if not database or database == ":memory:":
            return None
        return Path(database)

    def dispose(self) -> None:
        self.engine.dispose()


def make_engine(settings: Settings) -> Engine:
    url = make_url(settings.database_url)
    if url.get_backend_name() == "sqlite":
        if url.database and url.database != ":memory:":
            Path(url.database).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(
            url,
            connect_args={
                "check_same_thread": False,
                "timeout": settings.sqlite_busy_timeout_ms / 1000,
            },
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_pool_size,
        )
        _setup_sqlite(engine, settings)
        return engine
    if url.get_backend_name() == "postgresql" and url.get_driver_name() in ("", "psycopg2"):
        url = url.set(drivername="postgresql+psycopg")
    return create_engine(
        url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_pool_size,
        pool_pre_ping=True,
        pool_timeout=settings.db_pool_timeout_seconds,
        connect_args={"connect_timeout": max(1, int(settings.db_connect_timeout_seconds))},
    )


def _setup_sqlite(engine: Engine, settings: Settings) -> None:
    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn: Any, _record: Any) -> None:
        # Desliga o controle de transação do driver: nós emitimos BEGIN explicitamente.
        dbapi_conn.isolation_level = None
        cur = dbapi_conn.cursor()
        # auto_vacuum só tem efeito em banco recém-criado (antes da primeira tabela).
        cur.execute("PRAGMA auto_vacuum=INCREMENTAL")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute(f"PRAGMA busy_timeout={int(settings.sqlite_busy_timeout_ms)}")
        cur.close()

    @event.listens_for(engine, "begin")
    def _on_begin(conn: Connection) -> None:
        if conn.get_execution_options().get("sqlite_immediate"):
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            conn.exec_driver_sql("BEGIN")


def alembic_config(settings: Settings) -> Any:
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    cfg.attributes["settings"] = settings
    return cfg


def migrate(db: Database, revision: str = "head") -> None:
    """Aplica migrations. Em PostgreSQL usa advisory lock (várias réplicas podem subir juntas)."""
    from alembic import command

    cfg = alembic_config(db.settings)
    with db.engine.connect() as conn:
        if not db.is_sqlite:
            conn.execute(text("SELECT pg_advisory_lock(:id)"), {"id": MIGRATIONS_LOCK_ID})
            conn.commit()
        try:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, revision)
            conn.commit()
        finally:
            if not db.is_sqlite:
                conn.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": MIGRATIONS_LOCK_ID})
                conn.commit()
    log.info("migrations aplicadas (%s)", revision)


def current_revision(db: Database) -> str | None:
    from alembic.runtime.migration import MigrationContext

    with db.engine.connect() as conn:
        rev: str | None = MigrationContext.configure(conn).get_current_revision()
        return rev


def head_revision(db: Database) -> str | None:
    from alembic.script import ScriptDirectory

    head: str | None = ScriptDirectory.from_config(alembic_config(db.settings)).get_current_head()
    return head
