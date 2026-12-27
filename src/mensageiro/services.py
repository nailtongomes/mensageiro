"""Monta os componentes a partir da configuração."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.exc import InterfaceError, OperationalError

from .alerts import Alerts
from .analysis import Analysis
from .bans import Bans
from .clock import Clock
from .config import Settings
from .crypto import SecretBox, load_encryption_keys
from .db import Database, migrate
from .maintenance import Maintenance
from .metrics import Metrics
from .repository import Repository
from .spool import Spool
from .stats import Stats
from .upkeep import config_warnings

log = logging.getLogger(__name__)


@dataclass
class Services:
    settings: Settings
    db: Database
    repo: Repository
    stats: Stats
    alerts: Alerts
    maintenance: Maintenance
    metrics: Metrics
    bans: Bans
    spool: Spool | None = None
    analysis: Analysis | None = None


def _transient(exc: BaseException) -> bool:
    """Banco ainda subindo ou fora do ar (conexão recusada, timeout, SQLite travado). Erro de
    migration, de dado ou de backup antes da migration não melhora esperando."""
    return isinstance(exc, (OperationalError, InterfaceError, TimeoutError, ConnectionError))


def wait_and_migrate(
    db: Database, settings: Settings, sleep: Callable[[float], None] = time.sleep
) -> None:
    """Aplica as migrations esperando o banco por até ``STARTUP_DB_WAIT_SECONDS``.

    Com o PostgreSQL ainda subindo (ou reiniciando junto), a primeira conexão falha. Antes o
    processo saía na hora e o contêiner entrava em reinício em laço; agora tenta de novo com
    espera crescente (1 s, 2 s, 4 s... até 15 s), registrando cada tentativa, e só desiste
    (como antes, com o erro) depois do prazo."""
    deadline = time.monotonic() + settings.startup_db_wait_seconds
    attempt = 0
    while True:
        attempt += 1
        try:
            migrate(db)
            if attempt > 1:
                log.info("banco disponível após %d tentativas", attempt)
            return
        except Exception as exc:
            remaining = deadline - time.monotonic()
            if not _transient(exc) or remaining <= 0:
                if attempt > 1:
                    log.error(
                        "banco indisponível na partida após %d tentativas; desistindo", attempt
                    )
                raise
            delay = min(2.0 ** (attempt - 1), 15.0, remaining)
            log.warning(
                "banco indisponível na partida (tentativa %d: %s); nova tentativa em %.0fs "
                "(desiste em %.0fs, MENSAGEIRO_STARTUP_DB_WAIT_SECONDS)",
                attempt,
                str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__,
                delay,
                remaining,
            )
            db.engine.dispose()  # conexões quebradas não voltam para o pool
            sleep(delay)


def build_services(
    settings: Settings, clock: Clock | None = None, run_migrations: bool | None = None
) -> Services:
    db = Database(settings)
    db.hold()
    if settings.auto_migrate if run_migrations is None else run_migrations:
        wait_and_migrate(db, settings)
    keys = load_encryption_keys(settings)
    box = SecretBox(keys)
    repo = Repository(db, settings, box, clock or Clock())
    stats = Stats(repo)
    spool = (
        Spool(
            settings.spool_dir or settings.data_dir / "spool",
            box,
            repo.clock,
            max_bytes=settings.spool_max_bytes,
            rejected_retention_seconds=settings.spool_rejected_retention_seconds,
        )
        if settings.spool_enabled
        else None
    )
    bans = Bans(repo, settings)
    alerts = Alerts(stats, spool, bans)
    metrics = Metrics()
    repo.on_audit = metrics.record_admin
    metrics.attach_db(stats, alerts)
    if spool is not None:
        metrics.attach_spool(spool)
    metrics.attach_host(settings, alerts.backup)
    for warning in config_warnings(settings):
        log.warning("configuração a revisar [%s]: %s", warning.code, warning.message)
    analysis = Analysis(repo, stats, alerts, keys, spool)
    maintenance = Maintenance(repo)
    alerts.maintenance_errors = lambda: maintenance.errors
    return Services(settings, db, repo, stats, alerts, maintenance, metrics, bans, spool, analysis)
