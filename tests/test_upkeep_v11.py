"""Versão 1.1.0: baixa manutenção (D-54 a D-56).

Backup automático do SQLite e cópia antes de migration, alerta de disco, avisos de configuração,
rotação de log nos compose, Dependabot, release pelo GitHub e varredura semanal.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mensageiro import alerts as alerts_module
from mensageiro.api.app import create_app
from mensageiro.backup import AUTO_PREFIX, PRE_MIGRATION_PREFIX, STATUS_FILE, AutoBackup
from mensageiro.clock import FakeClock
from mensageiro.db import Database, current_revision, head_revision, migrate
from mensageiro.services import build_services
from mensageiro.upkeep import config_warnings

from .conftest import TOKEN, make_settings, put

ROOT = Path(__file__).resolve().parent.parent
DAY = 86_400


def alert_ids(services) -> list[str]:  # type: ignore[no-untyped-def]
    return [a.id for a in services.alerts.evaluate()]


# --------------------------------------------------------------------------- backup (D-54)
def sqlite_services(tmp_path: Path, clock: FakeClock, **overrides: object):  # type: ignore[no-untyped-def]
    return build_services(make_settings("sqlite", tmp_path, **overrides), clock=clock)


def test_auto_backup_runs_rotates_and_waits_the_interval(tmp_path: Path) -> None:
    clock = FakeClock()
    svc = sqlite_services(tmp_path, clock, backup_keep=2)
    put(svc.repo, key="a:1")
    folder = tmp_path / "backup"

    first = svc.maintenance.run_once()["backup"]
    assert first["ok"] and Path(first["file"]).name.startswith(AUTO_PREFIX)
    copy = sqlite3.connect(first["file"])
    assert copy.execute("SELECT count(*) FROM webhooks").fetchone()[0] == 1
    copy.close()
    status = json.loads((folder / STATUS_FILE).read_text())
    assert status["last_ok_at"] == clock.now_ms() and status["last_error"] is None

    clock.advance(3600)
    assert svc.maintenance.run_once()["backup"] is None  # antes do intervalo: nada

    for _ in range(3):
        clock.advance(DAY)
        assert svc.maintenance.run_once()["backup"]["ok"]
    files = sorted(f.name for f in folder.glob(f"{AUTO_PREFIX}*.db"))
    assert len(files) == 2  # BACKUP_KEEP
    assert not [a for a in alert_ids(svc) if a.startswith("backup")]
    svc.db.dispose()


def test_backup_failure_alerts_and_retries_within_an_hour(tmp_path: Path) -> None:
    clock = FakeClock()
    svc = sqlite_services(tmp_path, clock)
    assert svc.maintenance.run_once()["backup"]["ok"]
    backup = svc.maintenance.backup
    real_source = backup.source
    backup.source = tmp_path / "sumiu.db"
    clock.advance(DAY)
    failed = svc.maintenance.run_once()["backup"]
    assert failed["ok"] is False and "FileNotFoundError" in failed["error"]
    assert "backup_failed" in alert_ids(svc)

    clock.advance(1800)
    assert not backup.due(clock.now_ms())
    clock.advance(1800)
    assert backup.due(clock.now_ms())

    # Mais de dois intervalos sem cópia boa: backup_stale (crítico).
    clock.advance(DAY + 60)
    ids = alert_ids(svc)
    assert "backup_stale" in ids
    stale = next(a for a in svc.alerts.evaluate() if a.id == "backup_stale")
    assert stale.severity == "critical"

    backup.source = real_source
    assert svc.maintenance.run_once()["backup"]["ok"]
    assert not [a for a in alert_ids(svc) if a.startswith("backup")]
    svc.db.dispose()


def test_auto_backup_off_for_postgres_memory_and_zero_interval(tmp_path: Path) -> None:
    clock = FakeClock()
    off = make_settings("sqlite", tmp_path, backup_interval_seconds=0)
    assert not AutoBackup(tmp_path / "test.db", off, clock).enabled
    on = make_settings("sqlite", tmp_path)
    assert not AutoBackup(None, on, clock).enabled  # :memory: ou PostgreSQL
    assert AutoBackup(tmp_path / "test.db", on, clock).enabled


def test_backup_before_migration(tmp_path: Path) -> None:
    settings = make_settings("sqlite", tmp_path)
    db = Database(settings)
    migrate(db, "0004")
    assert current_revision(db) == "0004"
    folder = tmp_path / "backup"
    assert not list(folder.glob(f"{PRE_MIGRATION_PREFIX}*"))  # banco novo: nada a copiar

    migrate(db)
    copies = list(folder.glob(f"{PRE_MIGRATION_PREFIX}*.db"))
    head = head_revision(db)
    assert len(copies) == 1 and copies[0].name.startswith(f"{PRE_MIGRATION_PREFIX}0004-para-{head}")
    copy = sqlite3.connect(copies[0])
    assert copy.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0004"
    copy.close()

    migrate(db)  # nada pendente: sem cópia nova
    assert len(list(folder.glob(f"{PRE_MIGRATION_PREFIX}*.db"))) == 1
    db.dispose()


def test_backup_before_migration_can_be_disabled(tmp_path: Path) -> None:
    db = Database(make_settings("sqlite", tmp_path, backup_before_migrate=False))
    migrate(db, "0004")
    migrate(db)
    assert not (tmp_path / "backup").exists()
    db.dispose()


# --------------------------------------------------------------------------- disco (D-55)
@pytest.mark.parametrize(("free", "severity"), [(8.0, "warning"), (3.0, "critical")])
def test_disk_low_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free: float, severity: str
) -> None:
    svc = sqlite_services(tmp_path, FakeClock())
    monkeypatch.setattr(
        alerts_module,
        "disk_status",
        lambda _path: {
            "path": str(tmp_path),
            "total_bytes": 100 * 1024**3,
            "free_bytes": int(free * 1024**3),
            "free_percent": free,
        },
    )
    alert = next(a for a in svc.alerts.evaluate() if a.id == "disk_low")
    assert alert.severity == severity and alert.threshold == 10.0
    # Também com o banco fora do ar (database_down).
    assert "disk_low" in [a.id for a in svc.alerts.database_down(RuntimeError("x"))]
    svc.db.dispose()


def test_disk_and_backup_metrics(tmp_path: Path) -> None:
    svc = sqlite_services(tmp_path, FakeClock())
    svc.maintenance.run_once()
    with TestClient(create_app(svc), headers={"authorization": f"Bearer {TOKEN}"}) as c:
        text = c.get("/metrics").text
    assert "mensageiro_disk_free_bytes" in text
    assert "mensageiro_disk_free_ratio" in text
    assert "mensageiro_backup_last_success_timestamp_seconds" in text
    svc.db.dispose()


# --------------------------------------------------------------------------- configuração (D-55)
def codes(settings, seen=None) -> list[str]:  # type: ignore[no-untyped-def]
    return [w.code for w in config_warnings(settings, seen)]


def test_config_warnings(tmp_path: Path) -> None:
    good = make_settings(
        "sqlite",
        tmp_path,
        api_tokens=["a" * 32],
        public_url="https://mensageiro.exemplo.com",
        config_warnings_ignore=[],
    )
    assert codes(good) == []
    assert codes(good, "cf-connecting-ip") == ["client_ip_header"]
    assert codes(good.model_copy(update={"client_ip_header": "CF-Connecting-IP"}), "x") == []

    weak = good.model_copy(update={"api_tokens": ["troque-por-um-token-longo-e-forte"]})
    assert codes(weak) == ["weak_token"]
    assert codes(good.model_copy(update={"ingest_tokens": ["b" * 20]})) == ["weak_token"]
    assert codes(good.model_copy(update={"encryption_keys": []})) == ["encryption_key_in_volume"]
    assert codes(good.model_copy(update={"public_url": None})) == ["public_url"]
    assert codes(good.model_copy(update={"backup_interval_seconds": 0})) == ["backup_disabled"]
    ignored = good.model_copy(update={"public_url": None, "config_warnings_ignore": ["public_url"]})
    assert codes(ignored) == []
    assert codes(weak.model_copy(update={"demo": True})) == []


def test_config_warnings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from mensageiro.config import Settings

    monkeypatch.setenv("MENSAGEIRO_CONFIG_WARNINGS_IGNORE", "public_url, weak_token")
    assert Settings().config_warnings_ignore == ["public_url", "weak_token"]


def test_proxy_header_without_client_ip_header_becomes_alert(tmp_path: Path) -> None:
    svc = sqlite_services(tmp_path, FakeClock(), config_warnings_ignore=["weak_token"])
    svc.settings.public_url = "https://mensageiro.exemplo.com"
    app = create_app(svc)
    headers = {"authorization": f"Bearer {TOKEN}"}
    with TestClient(app, headers=headers, client=("172.18.0.5", 5000)) as c:
        assert "config_warning" not in [a["id"] for a in c.get("/v1/alerts").json()["alerts"]]
        c.get("/v1/info", headers={"CF-Connecting-IP": "198.51.100.9"})
        assert svc.bans.proxy_header_seen == "cf-connecting-ip"
        items = c.get("/v1/alerts").json()["alerts"]
    alert = next(a for a in items if a["id"] == "config_warning")
    assert alert["labels"]["codes"] == "client_ip_header"
    assert "MENSAGEIRO_CLIENT_IP_HEADER=cf-connecting-ip" in alert["message"]
    svc.db.dispose()


def test_proxy_header_from_public_ip_is_not_a_warning(tmp_path: Path) -> None:
    svc = sqlite_services(tmp_path, FakeClock())
    with TestClient(
        create_app(svc), headers={"authorization": f"Bearer {TOKEN}"}, client=("198.51.100.1", 1)
    ) as c:
        c.get("/v1/info", headers={"CF-Connecting-IP": "198.51.100.9"})
    assert svc.bans.proxy_header_seen is None
    svc.db.dispose()


# --------------------------------------------------------------------------- repositório (D-56)
COMPOSE_FILES = ("compose.yaml", "deploy/compose.sqlite.yml", "deploy/compose.postgres.yml")


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_compose_rotates_container_logs(name: str) -> None:
    import yaml

    data = yaml.safe_load((ROOT / name).read_text())
    for service, spec in data["services"].items():
        logging = spec.get("logging") or {}
        options = logging.get("options") or {}
        assert logging.get("driver") == "json-file", f"{name}:{service}"
        assert options.get("max-size") and options.get("max-file"), f"{name}:{service}"


def test_dependabot_covers_compose_and_dockerfile() -> None:
    import yaml

    updates = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text())["updates"]
    by_kind = {u["package-ecosystem"]: u for u in updates}
    assert {"uv", "github-actions", "docker", "docker-compose"} <= set(by_kind)
    dirs = by_kind["docker-compose"].get("directories") or [by_kind["docker-compose"]["directory"]]
    assert set(dirs) >= {"/", "/deploy"}
    # O padrão de nomes do Dependabot (docker-compose) precisa achar os três arquivos.
    pattern = re.compile(r"(docker-)?compose(-[\w]+)?(?>\.[\w-]+)?\.ya?ml", re.IGNORECASE)
    assert all(pattern.search(Path(n).name) for n in COMPOSE_FILES)


def test_release_can_be_started_from_github() -> None:
    import yaml

    wf = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
    on = wf[True] if True in wf else wf["on"]  # "on" vira True no YAML 1.1
    assert "workflow_dispatch" in on and "push" in on
    text = (ROOT / ".github/workflows/release.yml").read_text()
    assert "pyproject.toml" in text and "CHANGELOG.md" in text
    assert "refs/heads/main" in text  # só lança a partir da main


def test_weekly_security_scan_workflow() -> None:
    import yaml

    path = ROOT / ".github/workflows/security-weekly.yml"
    wf = yaml.safe_load(path.read_text())
    on = wf[True] if True in wf else wf["on"]
    assert on["schedule"] and "workflow_dispatch" in on
    text = path.read_text()
    assert "trivy" in text.lower() and "pip-audit" in text
    assert "issues" in text  # abre ou atualiza uma issue quando acha algo
