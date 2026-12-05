"""Monta os componentes a partir da configuração."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .alerts import Alerts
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


def build_services(
    settings: Settings, clock: Clock | None = None, run_migrations: bool | None = None
) -> Services:
    db = Database(settings)
    if settings.auto_migrate if run_migrations is None else run_migrations:
        migrate(db)
    box = SecretBox(load_encryption_keys(settings))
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
    return Services(settings, db, repo, stats, alerts, Maintenance(repo), metrics, bans, spool)
