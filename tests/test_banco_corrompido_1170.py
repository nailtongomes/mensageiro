"""Versão 1.17.0 (D-86): banco SQLite corrompido, ``mensageiro restore`` e erros de configuração
que dizem o que fazer."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import DatabaseError

from mensageiro import cli, upkeep
from mensageiro.backup import latest_backup, restore_sqlite
from mensageiro.config import ConfigError, Settings
from mensageiro.crypto import SecretBox
from mensageiro.db import known_revisions
from mensageiro.services import build_services

from .conftest import ENC_KEY, make_settings, put

BASE_ENV = {"MENSAGEIRO_API_TOKENS": "t" * 40, "MENSAGEIRO_ENCRYPTION_KEYS": ENC_KEY}


def run(tmp_path: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    """A CLI de verdade, com o banco em ``tmp_path``."""
    return subprocess.run(
        [sys.executable, "-m", "mensageiro", *args],
        env={
            "PATH": "/usr/bin:/bin",
            "MENSAGEIRO_DATA_DIR": str(tmp_path),
            "MENSAGEIRO_DATABASE_URL": f"sqlite:///{tmp_path / 'test.db'}",
            **BASE_ENV,
            **env,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )


def damage(path: Path) -> None:
    """Estraga as páginas do meio do arquivo; o cabeçalho e o esquema continuam abrindo."""
    data = bytearray(path.read_bytes())
    start = len(data) // 3 // 4096 * 4096
    data[start:-4096] = b"\xa5" * (len(data) - 4096 - start)
    path.write_bytes(data)


@pytest.fixture
def sqlite_services(tmp_path: Path) -> Any:
    svc = build_services(make_settings("sqlite", tmp_path))
    yield svc
    svc.db.dispose()


def stopped_with_backup(svc: Any) -> Path:
    """Banco com 1 pedido no backup e outro depois dele, com o serviço parado."""
    put(svc.repo, "antes:1")
    assert svc.maintenance.backup.run()["ok"]
    put(svc.repo, "depois:1")
    svc.db.dispose()
    return Path(svc.db.sqlite_path())


# ---------------------------------------------------------------- detecção
def test_corruption_is_reported_with_the_way_out(sqlite_services, monkeypatch, caplog):
    from fastapi.testclient import TestClient

    from mensageiro.api.app import create_app

    svc = sqlite_services
    for i in range(300):
        put(svc.repo, f"k:{i}", payload={"texto": "x" * 500})
    assert svc.maintenance.backup.run()["ok"]
    path = Path(svc.db.sqlite_path())
    svc.db.engine.dispose()
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    damage(path)

    with pytest.raises(DatabaseError), svc.db.read() as conn:
        conn.exec_driver_sql("SELECT count(*), max(payload) FROM webhooks").all()
    assert svc.db.corrupted and "mensageiro restore" in caplog.text
    with TestClient(create_app(svc), headers={"authorization": "Bearer test-token"}) as c:
        ready = c.get("/ready")
        assert ready.status_code == 200  # o spool continua aceitando
        assert ready.json()["status"] == "degraded"
        assert ready.json()["reason"] in ("database_corrupt", "database")
        alerts = {a["id"]: a for a in c.get("/v1/alerts").json()["alerts"]}
    alert = alerts["database_corrupt"]
    assert alert["severity"] == "critical" and "mensageiro restore" in alert["message"]
    assert latest_backup(svc.settings.backup_path).name in alert["message"]


def test_failed_integrity_check_raises_the_alert_until_a_good_backup(sqlite_services, monkeypatch):
    svc = sqlite_services
    monkeypatch.setattr("mensageiro.backup.integrity", lambda conn: "row 1 missing from index")
    assert not svc.maintenance.backup.run()["ok"]
    assert "database_corrupt" in {a.id for a in svc.alerts.evaluate()}
    monkeypatch.undo()
    assert svc.maintenance.backup.run()["ok"]
    assert "database_corrupt" not in {a.id for a in svc.alerts.evaluate()}


def test_other_database_errors_are_not_corruption(sqlite_services):
    svc = sqlite_services
    with pytest.raises(DatabaseError), svc.db.read() as conn:
        conn.exec_driver_sql("SELECT * FROM nao_existe")
    assert svc.db.corrupted is None


def test_start_with_a_corrupted_database_says_what_to_do(sqlite_services, tmp_path):
    stopped_with_backup(sqlite_services)
    (tmp_path / "test.db").write_bytes(b"isto nao e um banco" * 1000)
    out = run(tmp_path, "bans")
    assert out.returncode == 1 and "Traceback" not in out.stderr
    assert "corrompido" in out.stderr and "mensageiro restore" in out.stderr


# ---------------------------------------------------------------- restore
def test_restore_only_shows_until_confirmed(sqlite_services, tmp_path):
    path = stopped_with_backup(sqlite_services)
    before = path.read_bytes()
    out = run(tmp_path, "restore")
    assert out.returncode == 0, out.stderr
    shown = json.loads(out.stdout)
    assert shown["restored"] is False and (shown["webhooks"], shown["pending"]) == (1, 1)
    assert "--sim" in out.stderr and path.read_bytes() == before


def test_restore_swaps_the_file_and_keeps_the_old_one(sqlite_services, tmp_path):
    path = stopped_with_backup(sqlite_services)
    path.write_bytes(b"lixo" * 5000)
    out = run(tmp_path, "restore", "--sim")
    assert out.returncode == 0, out.stderr
    result = json.loads(out.stdout)
    assert result["restored"] and Path(result["previous"]).read_bytes() == b"lixo" * 5000

    again = build_services(make_settings("sqlite", tmp_path))
    assert again.repo.get("antes:1")["status"] == "pending"
    assert [i["key"] for i in again.repo.list(empty())["items"]] == ["antes:1"]
    put(again.repo, "nova:1")  # grava normalmente
    again.db.dispose()


def empty() -> Any:
    from mensageiro.repository import Filters

    return Filters()


def test_restore_can_be_undone(sqlite_services, tmp_path):
    """O banco guardado leva o ``-wal``: voltar a ele traz também as últimas gravações."""
    svc = sqlite_services
    put(svc.repo, "antes:1")
    assert svc.maintenance.backup.run()["ok"]
    path = Path(svc.db.sqlite_path())
    # Processo morto sem fechar o banco: a última gravação está só no -wal.
    keep = sqlite3.connect(path)
    keep.execute("SELECT 1 FROM webhooks").fetchall()
    put(svc.repo, "depois:1")
    saved = {x: Path(f"{path}{x}").read_bytes() for x in ("", "-wal")}
    keep.close()
    svc.db.dispose()
    for extra, data in saved.items():
        Path(f"{path}{extra}").write_bytes(data)
    assert len(saved["-wal"]) > 0

    first = json.loads(run(tmp_path, "restore", "--sim").stdout)
    assert first["webhooks"] == 1
    back = run(tmp_path, "restore", first["previous"], "--sim")
    assert back.returncode == 0, back.stderr
    assert json.loads(back.stdout)["webhooks"] == 2


def test_restore_refuses_while_the_service_runs(sqlite_services, tmp_path):
    put(sqlite_services.repo, "a:1")
    assert sqlite_services.maintenance.backup.run()["ok"]
    out = run(tmp_path, "restore", "--sim")
    assert out.returncode == 1 and "pare-o antes" in out.stderr
    assert sqlite_services.repo.get("a:1")["status"] == "pending"


@pytest.mark.parametrize("case", ["ausente", "corrompida", "outra", "mais_nova"])
def test_restore_refuses_a_bad_copy(sqlite_services, tmp_path, case):
    svc = sqlite_services
    path = stopped_with_backup(svc)
    before = path.read_bytes()
    copy = tmp_path / "copia.db"
    good = latest_backup(svc.settings.backup_path)
    assert good is not None
    if case == "corrompida":
        copy.write_bytes(good.read_bytes()[:-9000])
    elif case == "outra":
        with sqlite3.connect(copy) as conn:
            conn.execute("CREATE TABLE x (y)")
        conn.close()
    elif case == "mais_nova":
        copy.write_bytes(good.read_bytes())
        with sqlite3.connect(copy) as conn:
            conn.execute("UPDATE alembic_version SET version_num = '9999'")
        conn.close()
    with pytest.raises(ValueError):
        restore_sqlite(path, copy, svc.settings.backup_path, known_revisions(svc.settings), True)
    assert path.read_bytes() == before
    assert not list(tmp_path.glob("*.restaurando*")) and not list(tmp_path.glob("*.antes-*"))


def test_restore_needs_a_backup(tmp_path):
    out = run(tmp_path, "restore")
    assert out.returncode == 1 and "nenhum backup" in out.stderr


# ---------------------------------------------------------------- configuração
@pytest.mark.parametrize(
    ("env", "text"),
    [
        ({"MENSAGEIRO_CONCURRENCY": "muitos"}, "MENSAGEIRO_CONCURRENCY: deve ser um número"),
        ({"MENSAGEIRO_ENCRYPTION_KEYS": "abc"}, "gen-key"),
        ({"MENSAGEIRO_DATABASE_URL": "mysql://u:segredo@h/db"}, "postgresql://"),
        ({"MENSAGEIRO_PUBLIC_URL": "exemplo.com"}, "https://"),
        ({"MENSAGEIRO_API_TOKENS": ""}, "MENSAGEIRO_API_TOKENS não definido"),
    ],
)
def test_wrong_configuration_is_explained(tmp_path, env, text):
    out = run(tmp_path, "serve", **env)
    said = out.stdout + out.stderr
    assert out.returncode not in (0, None) and text in said, said
    assert "Traceback" not in said and "segredo" not in said


def test_busy_port_is_explained(tmp_path):
    import socket

    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        out = run(tmp_path, "serve", MENSAGEIRO_PORT=str(port), MENSAGEIRO_HOST="127.0.0.1")
    assert out.returncode == 1 and f"porta {port}" in out.stderr and "Traceback" not in out.stderr


def test_postgres_nickname_is_accepted():
    s = Settings(database_url="postgres://u:p@h/db")
    assert s.database_url == "postgresql://u:p@h/db"
    with pytest.raises(ValidationError) as error:
        Settings(database_url="oracle://u:segredo@h/db")
    assert "segredo" not in (cli._startup_problem(error.value) or "")


def test_unexpected_errors_keep_the_traceback():
    assert cli._startup_problem(ZeroDivisionError("defeito")) is None


def test_bad_key_never_shows_the_value():
    with pytest.raises(ConfigError) as error:
        SecretBox([ENC_KEY, "minha-chave-secreta"])
    assert "2ª chave" in str(error.value) and "minha-chave" not in str(error.value)


def test_misspelled_variable_is_a_warning(tmp_path, monkeypatch):
    s = make_settings("sqlite", tmp_path)
    monkeypatch.setenv("MENSAGEIRO_CONCURENCY", "64")
    monkeypatch.setenv("MENSAGEIRO_TOKEN", "x")  # do cliente, não do serviço
    monkeypatch.setenv("MENSAGEIRO_DOMINIO_DO_SITE", "x")  # nada parecido: de outro programa
    [w] = [w for w in upkeep.config_warnings(s) if w.code == "unknown_variable"]
    assert "MENSAGEIRO_CONCURENCY (quis dizer MENSAGEIRO_CONCURRENCY?)" in w.message
    assert "TOKEN" not in w.message and "DOMINIO" not in w.message and "64" not in w.message


def test_every_documented_variable_is_known():
    """Nenhum nome citado na documentação ou nos exemplos dispara o aviso."""
    import re

    root = Path(__file__).parent.parent
    files = [
        *root.glob("deploy/*"),
        *root.glob("docs/*.md"),
        root / "README.md",
        *root.glob(".env*"),
    ]
    names = {
        n
        for f in files
        if f.is_file()
        for n in re.findall(r"MENSAGEIRO_[A-Z_]+[A-Z]", f.read_text())
    }
    assert len(names) > 40
    assert upkeep.misspelled_variables(names) == ()
