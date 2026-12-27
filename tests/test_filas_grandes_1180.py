"""Versão 1.18.0 (D-87): a fila grande de um cliente não pesa sobre os outros, o backup não enche o
disco, o ``.db`` parado está completo e as ações do CI são fixadas pelo commit."""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import event, func, insert, select, update

from mensageiro import backup as backup_module
from mensageiro.hosthealth import SPREAD_MAX_MS, HostHealth
from mensageiro.repository import CROWDED_ABOVE, SPREAD_ABOVE
from mensageiro.schema import webhooks
from mensageiro.services import build_services

from .conftest import make_settings, put

BIG = "grande.example.com"


def fill(services: Any, host: str, n: int, start: int, **values: Any) -> None:
    """``n`` pendentes de ``host``, copiadas de um pedido de verdade."""
    repo = services.repo
    put(repo, f"{host}:modelo", url=f"https://{host}/w")
    with services.db.write() as conn:
        row = conn.execute(select(webhooks).where(webhooks.c.key == f"{host}:modelo")).mappings()
        base = dict(row.one())
        base.pop("id")
        conn.execute(
            update(webhooks)
            .where(webhooks.c.key == base["key"])
            .values(next_attempt_at=start, **values)
        )
        conn.execute(
            insert(webhooks),
            [
                {**base, "key": f"{host}:{i}", "message_id": f"msg_{host}_{i}",
                 "next_attempt_at": start + i, **values}
                for i in range(n - 1)
            ],
        )  # fmt: skip


def when(services: Any, host: str) -> list[int]:
    with services.db.read() as conn:
        query = select(webhooks.c.next_attempt_at).where(webhooks.c.url_host == host)
        return sorted(conn.execute(query).scalars())


# ---------------------------------------------------------------- reserva
def test_claim_past_a_big_queue_picks_the_same_deliveries(services, repo, clock, monkeypatch):
    now = clock.now_ms()
    fill(services, BIG, CROWDED_ABOVE + 50, now - 100_000)
    for h in range(12):
        for i in range(4):
            put(repo, f"h{h}:{i}", url=f"https://h{h}.example.com/w")
            with services.db.write() as conn:
                conn.execute(
                    update(webhooks)
                    .where(webhooks.c.key == f"h{h}:{i}")
                    .values(next_attempt_at=now - 5000 + h * 7 + i * 100)
                )
    with services.db.read() as conn:
        assert repo._crowded(conn, now, {BIG})
        expected = list(
            conn.execute(
                select(webhooks.c.key)
                .where(webhooks.c.url_host != BIG)
                .order_by(webhooks.c.next_attempt_at)
                .limit(20)
            ).scalars()
        )
    assert repo.has_due({BIG})
    assert [c.key for c in repo.claim(20, {BIG})] == expected
    # As 28 que faltam, sem repetir as já reservadas; depois, nada.
    assert len(repo.claim(100, {BIG})) == 28
    assert repo.claim(10, {BIG}) == [] and not repo.has_due({BIG})
    assert repo.has_due() and repo.claim(1)[0].url_host == BIG


def test_crowded_claim_respects_every_rule(services, repo, clock):
    """Reservada, vencida, pausada, futura e com gravação pendente ficam de fora, como na busca
    comum."""
    now = clock.now_ms()
    fill(services, BIG, CROWDED_ABOVE + 50, now - 100_000)
    rows = {
        "ok": {},
        "reservada": {"lease_token": "t", "lease_expires_at": now + 60_000},
        "reserva-caiu": {"lease_token": "t", "lease_expires_at": now - 1},
        "prazo": {"expires_at": now - 1},
        "futura": {"next_attempt_at": now + 1},
        "pausada": {"next_attempt_at": None, "expires_at": None, "paused_left_ms": 5},
        "gravando": {},
        "entregue": {"status": "delivered"},
    }
    ids = {}
    for key, values in rows.items():
        put(repo, key, url=f"https://{key}.example.com/w")
        with services.db.write() as conn:
            if values:
                conn.execute(update(webhooks).where(webhooks.c.key == key).values(**values))
            ids[key] = conn.execute(select(webhooks.c.id).where(webhooks.c.key == key)).scalar()
    claims = repo.claim(50, {BIG}, {ids["gravando"]})
    assert sorted(c.key for c in claims) == ["ok", "reserva-caiu"]


def test_small_queue_keeps_the_common_search(services, repo, clock):
    fill(services, BIG, 20, clock.now_ms() - 1000)
    with services.db.read() as conn:
        assert not repo._crowded(conn, clock.now_ms(), {BIG})
        assert not repo._crowded(conn, clock.now_ms(), None)


def test_crowded_search_reads_only_the_queue_index(tmp_path):
    """Sem estatísticas, o SQLite preferia o índice que passa pela fila inteira."""
    svc = build_services(make_settings("sqlite", tmp_path))
    fill(svc, BIG, CROWDED_ABOVE + 50, 1)
    put(svc.repo, "b", url="https://b.example.com/w")
    seen: list[tuple[str, Any]] = []

    def watch(_c: Any, _cur: Any, sql: str, params: Any, _ctx: Any, _many: bool) -> None:
        seen.append((sql, params))

    event.listen(svc.db.engine, "before_cursor_execute", watch)
    assert svc.repo.has_due({BIG}) and len(svc.repo.claim(5, {BIG})) == 1
    searches = [(sql, p) for sql, p in seen if "INDEXED BY ix_webhooks_queue" in sql]
    assert len(searches) >= 4
    raw = svc.db.engine.raw_connection()
    for sql, params in searches:
        plan = [r[3] for r in raw.cursor().execute(f"EXPLAIN QUERY PLAN {sql}", params)]
        used = [p for p in plan if "webhooks" in p]
        assert used and all("ix_webhooks_queue (url_host" in p or "SCAN" in p for p in used), plan
    raw.close()
    svc.db.dispose()


# ---------------------------------------------------------------- reagendamento
def test_big_queue_is_spread_and_the_next_failure_touches_little(services, repo, clock):
    now, hour = clock.now_ms(), 3_600_000
    n = SPREAD_ABOVE + 1500
    fill(services, BIG, n, now - n)
    until = now + 300_000
    assert repo.defer_host(BIG, until, hour) == n
    times = when(services, BIG)
    assert times[0] >= until and times[-1] < until + hour
    assert times[0] < until + 60_000  # sempre há uma para testar o destino
    # Falha seguinte, 5 min depois: antes, regravava as n.
    assert repo.defer_host(BIG, until + 300_000, hour) < n / 5


def test_small_queue_is_rescheduled_as_before(services, repo, clock):
    now = clock.now_ms()
    fill(services, BIG, 30, now - 100)
    assert repo.defer_host(BIG, now + 300_000, 3_600_000) == 30
    assert set(when(services, BIG)) == {now + 300_000}


def test_spread_respects_the_deadline_and_the_refused(services, repo, clock):
    """A que venceria no meio do espalhamento é tentada antes do prazo; a recusada com 404 não
    volta com ``advance_host``, então não é espalhada."""
    now, hour = clock.now_ms(), 3_600_000
    fill(services, BIG, SPREAD_ABOVE + 100, now - 5000)
    until = now + 300_000
    special = {
        f"{BIG}:1": {"expires_at": until + 1},
        f"{BIG}:2": {"expires_at": now + 1000},
        f"{BIG}:3": {"attempts": 2, "last_status_code": 404},
    }
    with services.db.write() as conn:
        for key, values in special.items():
            conn.execute(update(webhooks).where(webhooks.c.key == key).values(**values))
    repo.defer_host(BIG, until, hour)
    assert repo.get(f"{BIG}:1")["next_attempt_at"] == until
    assert repo.get(f"{BIG}:2")["next_attempt_at"] == now + 1000
    assert repo.get(f"{BIG}:3")["next_attempt_at"] == until
    assert repo.defer_host(BIG, until, hour) == 0  # termina: a do prazo não conta de novo


def test_the_whole_queue_comes_back_with_the_destination(services, repo, clock):
    now = clock.now_ms()
    fill(services, BIG, SPREAD_ABOVE + 100, now - 5000)
    with services.db.write() as conn:
        conn.execute(
            update(webhooks)
            .where(webhooks.c.key.in_([f"{BIG}:{i}" for i in range(20)]))
            .values(attempts=3, last_status_code=503)
        )
    repo.defer_host(BIG, now + 300_000, SPREAD_MAX_MS)
    assert repo.advance_host(BIG) == SPREAD_ABOVE + 100
    times = when(services, BIG)
    assert times.count(now) >= SPREAD_ABOVE + 80  # nunca tentadas: já
    assert times[-1] <= now + 2_000  # as que falharam: a 10 por segundo


def test_reschedule_in_short_transactions(services, repo, clock, monkeypatch):
    monkeypatch.setattr("mensageiro.repository.RESCHEDULE_BATCH", 100)
    now = clock.now_ms()
    fill(services, BIG, 250, now - 1000)
    assert repo.defer_host(BIG, now + 60_000) == 250
    assert set(when(services, BIG)) == {now + 60_000}
    assert repo.advance_host(BIG) == 250


def test_outage_time_follows_the_failures():
    h = HostHealth(1, 5, 300, 0.25, 32, 8)
    assert h.outage_ms("a", 5) == 0
    h.observe("a", 503, False, 1_000)
    assert h.outage_ms("a", 1_000) == 0  # a primeira falha não espalha nada
    assert h.outage_ms("a", 61_000) == 60_000
    assert h.outage_ms("a", 10**12) == SPREAD_MAX_MS
    h.observe("a", 200, True, 70_000)
    assert h.outage_ms("a", 80_000) == 0


# ---------------------------------------------------------------- backup e espaço
@pytest.fixture
def lite(tmp_path):
    svc = build_services(make_settings("sqlite", tmp_path))
    put(svc.repo, "a:1", payload={"t": "x" * 1000})
    yield svc
    svc.db.dispose()


def disk(monkeypatch: Any, folder: Path, room: int) -> None:
    """Volume em que cabem ``room`` bytes de cópias."""

    def usage(_: Any) -> Any:
        used = sum(f.stat().st_size for f in folder.glob("*.db"))
        return SimpleNamespace(free=room - used, total=room, used=used)

    monkeypatch.setattr(shutil, "disk_usage", usage)
    monkeypatch.setattr(backup_module, "SPARE_BYTES", 0)


def test_backup_makes_room_and_keeps_the_newest(lite, monkeypatch, caplog):
    auto, day, now = lite.maintenance.backup, 86_400_000, lite.repo.clock.now_ms()
    assert auto.run(now)["ok"]
    size = next(auto.folder.glob("*.db")).stat().st_size
    disk(monkeypatch, auto.folder, int(size * 3.3))
    for i in range(1, 6):
        assert auto.run(now + i * day)["ok"]
        assert len(list(auto.folder.glob("*.db"))) <= 3
    assert "MENSAGEIRO_BACKUP_KEEP" in caplog.text
    names = sorted(f.name for f in auto.folder.glob("*.db"))
    assert names[-1].endswith(f"{backup_module.stamp(now + 5 * day)}.db")


def test_backup_without_room_touches_nothing(lite, monkeypatch):
    auto, now = lite.maintenance.backup, lite.repo.clock.now_ms()
    for i in range(3):
        assert auto.run(now + i * 1000)["ok"]
    before = sorted(auto.folder.glob("*.db"))
    monkeypatch.setattr(
        shutil, "disk_usage", lambda _: SimpleNamespace(free=1000, total=10**9, used=0)
    )
    result = auto.run(now + 9000)
    assert not result["ok"] and "espaço insuficiente" in result["error"]
    assert sorted(auto.folder.glob("*.db")) == before  # nem a cópia antiga, nem pela metade
    assert not list(auto.folder.glob("*.parcial"))
    failed = {a.id: a for a in lite.alerts.evaluate()}["backup_failed"]
    assert "espaço insuficiente" in failed.message
    with pytest.raises(OSError, match="espaço insuficiente"):
        backup_module.backup_sqlite(Path(lite.db.sqlite_path()), auto.folder / "manual.db")


def test_leftover_of_a_killed_copy_does_not_block_the_next(lite, monkeypatch):
    auto = lite.maintenance.backup
    auto.folder.mkdir(parents=True, exist_ok=True)
    leftover = auto.folder / f"{backup_module.AUTO_PREFIX}20200101-000000.db.parcial"
    leftover.write_bytes(b"x")
    os.utime(leftover, (1, 1))
    monkeypatch.setattr(backup_module, "SPARE_BYTES", 0)
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _: SimpleNamespace(free=0 if leftover.exists() else 10**9, total=10**9, used=0),
    )
    assert auto.run()["ok"] and not leftover.exists()


def test_copy_size_counts_what_is_only_in_the_wal(lite):
    source = Path(lite.db.sqlite_path())
    for i in range(200):
        put(lite.repo, f"w:{i}", payload={"t": "x" * 4000})
    predicted = backup_module._copy_bytes(source)
    assert predicted > source.stat().st_size or not Path(f"{source}-wal").exists()
    assert lite.maintenance.backup.run()["ok"]
    assert next(lite.maintenance.backup.folder.glob("*.db")).stat().st_size == predicted


# ---------------------------------------------------------------- .db completo ao parar
def test_stopped_database_is_a_single_file(tmp_path):
    from fastapi.testclient import TestClient

    from mensageiro.api.app import create_app

    svc = build_services(make_settings("sqlite", tmp_path))
    with TestClient(create_app(svc)):
        for i in range(20):
            put(svc.repo, f"k:{i}")
    source = Path(svc.db.sqlite_path())
    alone = tmp_path / "so-o-db.db"
    shutil.copy(source, alone)
    conn = sqlite3.connect(alone)
    assert conn.execute("SELECT count(*) FROM webhooks").fetchone()[0] == 20
    conn.close()
    svc.db.dispose()


def test_fold_wal_gives_up_when_the_database_is_in_use(lite, monkeypatch):
    monkeypatch.setattr("mensageiro.db.FOLD_WAL_BUSY_MS", 50)
    other = sqlite3.connect(lite.db.sqlite_path(), isolation_level=None)
    other.execute("BEGIN")
    other.execute("SELECT count(*) FROM webhooks").fetchone()
    put(lite.repo, "a:2")
    assert lite.db.fold_wal() is False
    other.execute("ROLLBACK")
    other.close()
    assert lite.db.fold_wal() is True


def test_fold_wal_is_only_for_sqlite(services):
    assert services.db.fold_wal() is services.db.is_sqlite
    with services.db.read() as conn:
        assert conn.execute(select(func.count()).select_from(webhooks)).scalar() == 0


# ---------------------------------------------------------------- CI
def test_actions_are_pinned_by_commit():
    """Uma tag pode ser trocada pelo dono da ação; o commit, não."""
    root = Path(__file__).parent.parent / ".github" / "workflows"
    loose = [
        f"{f.name}: {line.strip()}"
        for f in root.glob("*.yml")
        for line in f.read_text().splitlines()
        if re.search(r"uses:\s", line)
        and not re.search(r"uses: (\./|[\w./-]+@[0-9a-f]{40} # v\d)", line)
    ]
    assert loose == []
