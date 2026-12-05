"""Monta os componentes a partir da configuração."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .alerts import Alerts
from .clock import Clock
from .config import Settings
from .crypto import SecretBox, load_encryption_keys
from .db import Database, migrate
from .maintenance import Maintenance
from .metrics import Metrics
from .repository import Repository
from .stats import Stats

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


def build_services(
    settings: Settings, clock: Clock | None = None, run_migrations: bool | None = None
) -> Services:
    db = Database(settings)
    if settings.auto_migrate if run_migrations is None else run_migrations:
        migrate(db)
    box = SecretBox(load_encryption_keys(settings))
    repo = Repository(db, settings, box, clock or Clock())
    stats = Stats(repo)
    alerts = Alerts(stats)
    metrics = Metrics()
    metrics.attach_db(stats, alerts)
    return Services(settings, db, repo, stats, alerts, Maintenance(repo), metrics)
