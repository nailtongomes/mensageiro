"""Auto prune, expiração e janela de deduplicação."""

import pytest
from sqlalchemy import func, select

from mensageiro.repository import AttemptResult
from mensageiro.schema import attempts, webhooks

from .conftest import put

DAY = 86_400


def deliver(repo, clock, key="order:1"):
    for c in repo.claim(100):
        if c.key == key:
            repo.record_attempt(c, AttemptResult(clock.now_ms(), 5, 200, True))
        else:
            repo.release(c)


def fail_once(repo, clock, key="order:1"):
    for c in repo.claim(100):
        if c.key == key:
            repo.record_attempt(c, AttemptResult(clock.now_ms(), 5, 500, False, "HTTP 500"))
        else:
            repo.release(c)


def count(services, table, *where):
    with services.db.read() as conn:
        return conn.execute(select(func.count()).select_from(table).where(*where)).scalar_one()


def test_pending_current_revision_is_never_pruned_by_age(services, repo, clock):
    put(repo, delivery=None)
    # bem além de toda retenção, mas ainda pendente (sem TTL vencido por causa do retry)
    for _ in range(10):
        clock.advance(40 * DAY)
        services.maintenance.prune()
    state = repo.get("order:1")
    assert state["payload"] == {"s": "a"}
    assert state["compacted"] is False


def test_expire_due_marks_expired_but_keeps_payload(services, repo, clock):
    put(repo)
    clock.advance(7 * DAY + 1)
    assert services.maintenance.expire_due() == 1
    state = repo.get("order:1")
    assert (state["status"], state["finish_reason"]) == ("expired", "ttl")
    assert state["payload"] == {"s": "a"}


def test_expire_skips_rows_in_flight(services, repo, clock):
    put(repo)
    clock.advance(7 * DAY - 5)
    [claim] = repo.claim(1)
    clock.advance(10)
    assert services.maintenance.expire_due() == 0
    assert repo.record_attempt(claim, AttemptResult(clock.now_ms(), 5, 200, True)) == "delivered"


def test_attempts_limited_per_key(services, repo, clock):
    services.settings.max_attempts_kept_per_key = 3
    put(repo)
    for _ in range(6):
        clock.advance(DAY)
        repo.retry("order:1")
        fail_once(repo, clock)
    assert count(services, attempts) == 3
    assert repo.get("order:1")["attempts"] == 6


def test_old_attempts_removed(services, repo, clock):
    put(repo)
    fail_once(repo, clock)
    clock.advance(services.settings.attempt_retention_seconds + 1)
    out = services.maintenance.prune()
    assert out["attempts_deleted"] == 1
    assert repo.get("order:1")["status"] == "pending"


def test_terminal_compacted_then_deleted_after_dedup_window(services, repo, clock):
    s = services.settings
    put(repo, payload={"s": "a"}, source_version=3, labels={"user_id": "1"})
    deliver(repo, clock)

    clock.advance(s.retention_delivered_seconds + 1)
    assert services.maintenance.prune()["compacted"] == 1
    state = repo.get("order:1")
    assert state["payload"] is None and state["compacted"] is True
    assert state["labels"] == {} and state["attempt_log"] == []

    # dentro da janela de deduplicação: repetição ainda é reconhecida
    r = put(repo, payload={"s": "a"}, source_version=3)
    assert (r.changed, r.status) == (False, "delivered")
    with pytest.raises(Exception):
        put(repo, payload={"s": "old"}, source_version=2)

    clock.advance(s.dedup_window_seconds)
    assert services.maintenance.prune()["tombstones_deleted"] == 1
    assert count(services, webhooks) == 0
    # depois da janela, reutilizar a chave é uma nova solicitação
    r = put(repo, payload={"s": "a"}, source_version=3)
    assert (r.created, r.revision) == (True, 1)


def test_compacted_row_can_receive_new_revision(services, repo, clock):
    put(repo, payload={"s": "a"}, labels={"user_id": "1"})
    deliver(repo, clock)
    clock.advance(services.settings.retention_delivered_seconds + 1)
    services.maintenance.prune()
    r = put(repo, payload={"s": "b"})
    assert (r.revision, r.status) == (2, "pending")
    state = repo.get("order:1")
    assert state["payload"] == {"s": "b"} and state["compacted"] is False


def test_retry_after_compaction_requires_new_put(services, repo, clock):
    from mensageiro.repository import Conflict

    put(repo)
    clock.advance(7 * DAY + 1)
    services.maintenance.expire_due()
    clock.advance(services.settings.retention_failed_seconds + 1)
    services.maintenance.prune()
    with pytest.raises(Conflict):
        repo.retry("order:1")


def test_prune_is_incremental(services, repo, clock):
    services.settings.prune_batch = 10
    for i in range(35):
        put(repo, key=f"k:{i}")
    deliver_all = repo.claim(100)
    for c in deliver_all:
        repo.record_attempt(c, AttemptResult(clock.now_ms(), 5, 200, True))
    clock.advance(services.settings.retention_delivered_seconds + 1)
    assert services.maintenance.prune()["compacted"] == 35


def test_run_once_and_sqlite_maintenance(services, repo, clock):
    put(repo)
    result = services.maintenance.run_once()
    assert "expired" in result
    if services.db.is_sqlite:
        out = services.maintenance.sqlite_maintenance(force=True)
        assert out is not None and out["checkpoint_busy"] == 0


def test_heartbeat_registers_worker(services, clock):
    services.maintenance.heartbeat("w1", "worker", 3, clock.now_ms())
    services.maintenance.heartbeat("w1", "worker", 4, clock.now_ms())
    summary = services.stats.summary()
    assert [(w["id"], w["in_flight"], w["alive"]) for w in summary["workers"]] == [("w1", 4, True)]
