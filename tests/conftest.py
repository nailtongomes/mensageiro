"""Fixtures. Os mesmos testes rodam em SQLite e PostgreSQL.

Escolha os bancos com ``MENSAGEIRO_TEST_DATABASES=sqlite,postgres`` (padrão: sqlite) e a URL
do PostgreSQL com ``MENSAGEIRO_TEST_PG_URL``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from mensageiro.api.app import create_app
from mensageiro.clock import FakeClock
from mensageiro.config import Settings
from mensageiro.repository import PutRequest
from mensageiro.services import Services, build_services

PG_URL = os.environ.get(
    "MENSAGEIRO_TEST_PG_URL", "postgresql+psycopg://mensageiro:mensageiro@localhost/mensageiro_test"
)
BACKENDS = [
    b.strip() for b in os.environ.get("MENSAGEIRO_TEST_DATABASES", "sqlite").split(",") if b.strip()
]
TOKEN = "test-token"
ENC_KEY = Fernet.generate_key().decode()


@pytest.fixture(params=BACKENDS)
def backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _reset_pg() -> None:
    """Esquema novo para cada teste. Todos os testes usam o mesmo banco: antes de recriar,
    derruba as outras conexões a ele. Uma thread do teste anterior que ainda não terminou (ex.:
    a consolidação do spool num ``to_thread``) perde a conexão aqui, em vez de gravar no esquema
    do teste seguinte, e não segura o ``DROP SCHEMA`` com um lock."""
    engine = create_engine(PG_URL, poolclass=NullPool)
    with engine.begin() as conn:
        conn.execute(text("SET lock_timeout = '10s'"))
        conn.execute(
            text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )
        )
        conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()


@pytest.fixture(autouse=True)
def _no_exec_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Com a reciclagem ligada (D-71), ``cli._run_http`` faz ``exec`` no supervisor: num teste,
    isso substituiria o próprio pytest, que sairia com 0 no meio da suíte. Falhe alto."""

    def refuse(*args: object) -> None:
        raise AssertionError("os.execv num teste: passe max_requests=0 e max_rss_mib=0")

    monkeypatch.setattr(os, "execv", refuse)


def make_settings(backend: str, tmp_path: Path, **overrides: object) -> Settings:
    url = f"sqlite:///{tmp_path / 'test.db'}" if backend == "sqlite" else PG_URL
    values: dict[str, object] = {
        "database_url": url,
        "data_dir": tmp_path,
        "api_tokens": [TOKEN],
        "encryption_keys": [ENC_KEY],
        "retry_jitter": 0.0,
        "db_pool_size": 5,
        # Token curto e sem PUBLIC_URL de propósito nos testes (avisos testados à parte, D-55).
        "config_warnings_ignore": ["weak_token", "public_url"],
        # Os testes leem o resumo logo depois de gravar; o cache é testado à parte.
        "stats_cache_seconds": 0,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


@pytest.fixture
def settings_overrides() -> dict[str, object]:
    return {}


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def services(
    backend: str, tmp_path: Path, clock: FakeClock, settings_overrides: dict[str, object]
) -> Iterator[Services]:
    if backend == "postgres":
        _reset_pg()
    svc = build_services(make_settings(backend, tmp_path, **settings_overrides), clock=clock)
    yield svc
    svc.db.dispose()


@pytest.fixture
def repo(services: Services):  # type: ignore[no-untyped-def]
    return services.repo


@pytest.fixture
def client(services: Services) -> Iterator[TestClient]:
    app = create_app(services)
    with TestClient(app, headers={"authorization": f"Bearer {TOKEN}"}) as c:
        yield c


def put(repo, key="order:1", payload=None, url="https://example.com/cb", **kw):  # type: ignore[no-untyped-def]
    return repo.put(PutRequest(key=key, url=url, payload=payload or {"s": "a"}, **kw))
