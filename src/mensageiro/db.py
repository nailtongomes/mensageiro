"""Engine, transações e migrations para SQLite e PostgreSQL."""

from __future__ import annotations

import contextlib
import fcntl
import logging
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

from sqlalchemy import Connection, Engine, create_engine, event, text
from sqlalchemy.dialects.sqlite.base import SQLiteCompiler
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from .config import ConfigError, Settings

log = logging.getLogger(__name__)

MIGRATIONS_LOCK_ID = 7_312_004_001
MAINTENANCE_LOCK_ID = 7_312_004_002


# Desligamento: espera por outro processo que esteja usando o banco antes de desistir.
FOLD_WAL_BUSY_MS = 1_000


def corruption(exc: BaseException | None) -> str | None:
    """Mensagem do SQLite se a falha é de arquivo corrompido (``malformed``, ``not a database``),
    em ``exc`` ou no erro que ela embrulha. Esperar não resolve: precisa de restauração."""
    while exc is not None:
        original = getattr(exc, "orig", None) or exc
        code = getattr(original, "sqlite_errorcode", None)
        if code is not None and code & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            return str(original)
        exc = exc.__cause__
    return None


class FairLock:
    """Lock reentrante por ordem de chegada (FIFO).

    O ``RLock`` do Python não é justo: quem acabou de soltar pode pegar de novo antes que uma
    thread que já esperava acorde. Com o escritor da ingestão emendando um lote no outro (D-35),
    isso deixava o worker (reserva e registro de tentativas) esperando enquanto durasse a rajada.
    Aqui cada pedido pega uma senha e entra na sua vez.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._owner: int | None = None
        self._depth = 0
        self._next = 0  # próxima senha a distribuir
        self._serving = 0  # senha da vez
        self._abandoned: set[int] = set()  # senhas de quem desistiu (timeout)

    def acquire(self, timeout: float = -1) -> bool:
        me = threading.get_ident()
        with self._cond:
            if self._owner == me:
                self._depth += 1
                return True
            ticket = self._next
            self._next += 1
            deadline = None if timeout < 0 else time.monotonic() + timeout
            while self._owner is not None or self._serving != ticket:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    self._abandoned.add(ticket)
                    self._advance()
                    return False
                self._cond.wait(remaining)
            self._owner = me
            self._depth = 1
            return True

    def release(self) -> None:
        with self._cond:
            if self._owner != threading.get_ident():
                raise RuntimeError("release de um lock que esta thread não tem")
            self._depth -= 1
            if self._depth:
                return
            self._owner = None
            self._serving += 1
            self._advance()

    def _advance(self) -> None:
        # Pula senhas abandonadas e acorda quem espera (cada um confere se é a sua vez).
        while self._owner is None and self._serving in self._abandoned:
            self._abandoned.discard(self._serving)
            self._serving += 1
        self._cond.notify_all()


class Database:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.engine = make_engine(settings)
        self.dialect = self.engine.dialect.name
        self.is_sqlite = self.dialect == "sqlite"
        # SQLite aceita um escritor por vez. Serializar no processo evita que dezenas de
        # threads disputem o lock do arquivo (e o GIL) e estourem o busy_timeout; o
        # busy_timeout continua cobrindo a disputa entre processos. Justo (FIFO): a ingestão em
        # grupo não pode passar na frente do worker indefinidamente.
        self._write_lock = FairLock()
        # SQLite corrompido (D-86): a primeira mensagem vista neste processo. Só uma restauração,
        # com o serviço parado, resolve; por isso não se apaga sozinha.
        self.corrupted: str | None = None
        self._in_use: IO[str] | None = None
        if self.is_sqlite:
            event.listen(self.engine, "handle_error", self._note_corruption)

    def _note_corruption(self, context: Any) -> None:
        found = corruption(context.original_exception)
        if found and self.corrupted is None:
            self.corrupted = found
            log.critical("banco SQLite corrompido: %s. Restaure com `mensageiro restore`.", found)

    def hold(self) -> None:
        """Marca o SQLite como em uso por este processo (lock compartilhado em ``<banco>.lock``):
        ``mensageiro restore`` se recusa a trocar o arquivo com o serviço no ar."""
        path = self.sqlite_path()
        if path is None or self._in_use is not None:
            return
        try:
            handle = open(f"{path}.lock", "a")  # noqa: SIM115 - vale enquanto estiver aberto
        except OSError as exc:
            log.debug("lock de uso do banco não criado: %s", exc)
            return
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            raise ConfigError(f"uma restauração de {path} está em andamento; aguarde") from None
        except OSError as exc:  # sistema de arquivos sem lock
            handle.close()
            log.debug("lock de uso do banco não obtido: %s", exc)
            return
        self._in_use = handle

    @contextmanager
    def read(self) -> Iterator[Connection]:
        with self.engine.connect() as conn, conn.begin():
            yield conn

    @contextmanager
    def write(self, bounded: bool = False, timed: bool = False) -> Iterator[Connection]:
        """Transação de escrita. No SQLite usa BEGIN IMMEDIATE para evitar upgrade de lock.

        ``bounded=True`` (ingestão): espera no máximo ``INGEST_DB_TIMEOUT_MS`` por locks e pela
        execução; ao estourar, levanta erro e o PUT vai para o spool em vez de travar.

        ``timed=True`` (escritas curtas do worker: reserva, resultado, devolução, heartbeat): no
        PostgreSQL, ``lock_timeout`` e ``statement_timeout`` de ``DB_STATEMENT_TIMEOUT_SECONDS``.
        Ao estourar, o worker trata como banco indisponível (backoff). No SQLite a espera já é
        limitada pelo ``busy_timeout`` e pela fila de escrita.
        """
        timeout_ms = self.settings.ingest_db_timeout_ms
        if not self.is_sqlite:
            limit_ms = 0
            if bounded:
                limit_ms = int(timeout_ms)
            elif timed:
                limit_ms = int(self.settings.db_statement_timeout_seconds * 1000)
            with self.engine.connect() as conn, conn.begin():
                if limit_ms > 0:
                    conn.exec_driver_sql(
                        f"SET LOCAL lock_timeout = {limit_ms}; "
                        f"SET LOCAL statement_timeout = {limit_ms}"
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

    def checkpoint(self, mode: str, busy_ms: int) -> tuple[int, int, int]:
        """``wal_checkpoint`` sem nenhuma gravação ao mesmo tempo (D-88). Até a 3.51.2, o SQLite
        pode corromper o banco quando as duas coisas coincidem, e a imagem usa uma dessas versões.

        A vez na fila de escrita afasta as gravações deste processo. O ``PASSIVE`` não pega a
        trava de escrita do arquivo, então outra conexão a segura e afasta também as de outro
        processo (CLI, worker separado). O ``TRUNCATE`` já a pega sozinho.

        Devolve ``(ocupado, páginas no WAL, páginas copiadas)``. Ocupado: não rodou, ou não
        terminou, porque alguém usava o banco."""
        if not self._write_lock.acquire(timeout=self.settings.sqlite_busy_timeout_ms / 1000):
            return 1, -1, -1
        try:
            raw = self.engine.raw_connection()
            try:
                cur: Any = raw.cursor()
                cur.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
                try:
                    with self.write() if mode == "PASSIVE" else contextlib.nullcontext():
                        cur.execute(f"PRAGMA wal_checkpoint({mode})")
                        busy, pages, moved = cur.fetchone()
                except OperationalError as exc:
                    if "locked" not in str(exc):
                        raise
                    return 1, -1, -1
                finally:
                    cur.execute(f"PRAGMA busy_timeout={int(self.settings.sqlite_busy_timeout_ms)}")
                    cur.close()
            finally:
                raw.close()
        finally:
            self._write_lock.release()
        return int(busy), int(pages), int(moved)

    def fold_wal(self) -> bool:
        """No desligamento, junta o ``-wal`` ao arquivo do SQLite (D-87): quem copia só o ``.db``
        com o serviço parado leva tudo. Não conseguir (outro processo usando o banco) não perde
        nada, porque o ``-wal`` continua valendo."""
        if self.sqlite_path() is None:
            return False
        try:
            busy, _, _ = self.checkpoint("TRUNCATE", FOLD_WAL_BUSY_MS)
        except Exception as exc:
            log.warning("desligamento: o -wal não foi juntado ao banco (%s)", exc)
            return False
        return not busy

    def dispose(self) -> None:
        self.engine.dispose()
        if self._in_use is not None:
            self._in_use.close()
            self._in_use = None


class _SqliteCompiler(SQLiteCompiler):
    """Escreve no SQL o ``INDEXED BY`` dado em ``with_hint``, que o SQLAlchemy ignora no SQLite."""

    def get_from_hint_text(self, table: Any, text: str | None) -> str | None:
        return text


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
            max_overflow=_pool_overflow(settings),
        )
        engine.dialect.statement_compiler = _SqliteCompiler
        _setup_sqlite(engine, settings)
        return engine
    if url.get_backend_name() == "postgresql" and url.get_driver_name() in ("", "psycopg2"):
        url = url.set(drivername="postgresql+psycopg")
    return create_engine(
        url,
        pool_size=settings.db_pool_size,
        max_overflow=_pool_overflow(settings),
        pool_pre_ping=True,
        pool_timeout=settings.db_pool_timeout_seconds,
        connect_args=pg_connect_args(settings),
    )


def _pool_overflow(settings: Settings) -> int:
    """Excedentes do pool: com as fixas, cobrem todas as threads que usam o banco no processo
    (``Settings.db_pool_max_connections``). Pool esgotado com o banco saudável não pode parecer
    queda do banco (PUT no spool, 503)."""
    return max(0, settings.db_pool_max_connections - settings.db_pool_size)


def pg_connect_args(settings: Settings) -> dict[str, Any]:
    """Parâmetros do libpq. Keepalive de TCP e ``tcp_user_timeout``: uma conexão que morreu sem
    aviso (failover, NAT, firewall que derruba conexão parada) dá erro em ~30 s, em vez de
    deixar a thread esperando a resposta pelo tempo de retransmissão do kernel (~15 min)."""
    return {
        "connect_timeout": max(1, int(settings.db_connect_timeout_seconds)),
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 3,
        "tcp_user_timeout": 30_000,  # ms: dado enviado e não confirmado por 30 s derruba
    }


def _setup_sqlite(engine: Engine, settings: Settings) -> None:
    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn: Any, _record: Any) -> None:
        # Desliga o controle de transação do driver: nós emitimos BEGIN explicitamente.
        dbapi_conn.isolation_level = None
        cur = dbapi_conn.cursor()
        # auto_vacuum só tem efeito em banco recém-criado (antes da primeira tabela).
        cur.execute("PRAGMA auto_vacuum=INCREMENTAL")
        cur.execute("PRAGMA journal_mode=WAL")
        # FULL (padrão): o commit só volta depois do fsync do WAL; o 200/201 sobrevive a uma
        # queda de energia (D-01, D-03), como o spool. NORMAL só por escolha explícita.
        cur.execute(f"PRAGMA synchronous={settings.sqlite_synchronous}")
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

    _backup_before_migration(db, revision)
    cfg = alembic_config(db.settings)
    rebuild = db.is_sqlite and current_revision(db) in (
        None,
        "0001",
        "0002",
        "0003",
        "0004",
        "0005",
        "0006",
    )
    with db.engine.connect() as conn:
        if not db.is_sqlite:
            conn.execute(text("SELECT pg_advisory_lock(:id)"), {"id": MIGRATIONS_LOCK_ID})
            conn.commit()
        driver = conn.connection.driver_connection
        try:
            # SQLite recria webhooks na 0007. Evita CASCADE ao substituir a tabela
            # pai e confere os vínculos antes de confirmar a transação.
            if rebuild:
                assert driver is not None
                driver.execute("PRAGMA foreign_keys=OFF")
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, revision)
            if rebuild and conn.exec_driver_sql("PRAGMA foreign_key_check").first():
                raise RuntimeError("vínculos inválidos após migração")
            conn.commit()
        finally:
            if rebuild and driver is not None:
                conn.rollback()
                driver.execute("PRAGMA foreign_keys=ON")
            if not db.is_sqlite:
                conn.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": MIGRATIONS_LOCK_ID})
                conn.commit()
    log.info("migrations aplicadas (%s)", revision)


def _backup_before_migration(db: Database, revision: str) -> None:
    """SQLite com dados e migration pendente: cópia conferida antes (D-54). Se a cópia falhar,
    a migration não roda e o serviço não sobe com o banco pela metade."""
    if not (db.is_sqlite and db.settings.backup_before_migrate):
        return
    path = db.sqlite_path()
    if path is None or not path.exists() or path.stat().st_size == 0:
        return
    current = current_revision(db)
    target = head_revision(db) if revision == "head" else revision
    if current is None or target is None or current == target:
        return
    from .backup import backup_before_migration

    backup_before_migration(path, db.settings.backup_path, current, target, int(time.time() * 1000))


def current_revision(db: Database) -> str | None:
    from alembic.runtime.migration import MigrationContext

    with db.engine.connect() as conn:
        rev: str | None = MigrationContext.configure(conn).get_current_revision()
        return rev


def head_revision(db: Database) -> str | None:
    from alembic.script import ScriptDirectory

    head: str | None = ScriptDirectory.from_config(alembic_config(db.settings)).get_current_head()
    return head


def known_revisions(settings: Settings) -> set[str]:
    from alembic.script import ScriptDirectory

    scripts = ScriptDirectory.from_config(alembic_config(settings))
    return {s.revision for s in scripts.walk_revisions()}
