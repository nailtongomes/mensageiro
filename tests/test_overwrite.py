"""Sobrescrita por chave, duplicatas e regras de source_version."""

import pytest
from sqlalchemy import select

from mensageiro.repository import AttemptResult, Conflict
from mensageiro.schema import webhooks

from .conftest import put


def test_create_returns_revision_1_pending(repo):
    r = put(repo)
    assert (r.revision, r.status, r.changed, r.created) == (1, "pending", True, True)


def test_identical_content_is_noop(repo):
    first = put(repo, payload={"a": 1, "b": 2})
    again = put(repo, payload={"b": 2, "a": 1})  # ordem das chaves não importa
    assert again.changed is False
    assert again.revision == 1
    assert again.message_id == first.message_id


def test_url_normalization_counts_as_same_content(repo):
    put(repo, url="HTTPS://Example.COM:443/cb")
    assert put(repo, url="https://example.com/cb").changed is False


def test_new_content_creates_revision_and_resets_operational_history(repo, clock):
    put(repo, payload={"s": "executando"})
    [claim] = repo.claim(10)
    repo.record_attempt(claim, AttemptResult(clock.now_ms(), 5, 500, False, "HTTP 500"))
    before = repo.get("order:1")
    assert before["attempts"] == 1 and before["last_error"] == "HTTP 500"

    r = put(repo, payload={"s": "entregue"})
    assert (r.revision, r.changed) == (2, True)
    after = repo.get("order:1")
    assert after["attempts"] == 0
    assert after["last_error"] is None
    assert after["next_attempt_at"] == clock.now_ms()
    assert after["payload"] == {"s": "entregue"}
    assert after["message_id"] != before["message_id"]
    assert [rv["outcome"] for rv in after["revisions"]] == [None, "superseded"]


def test_identical_content_does_not_resend_delivered(repo, clock):
    put(repo)
    [claim] = repo.claim(10)
    assert repo.record_attempt(claim, AttemptResult(clock.now_ms(), 5, 200, True)) == "delivered"
    r = put(repo)
    assert (r.changed, r.status) == (False, "delivered")
    assert repo.claim(10) == []


def test_source_version_rules(repo):
    put(repo, payload={"s": "a"}, source_version=5)
    # versão maior: aceita
    assert put(repo, payload={"s": "b"}, source_version=6).revision == 2
    # mesma versão e mesmo conteúdo: repetição
    r = put(repo, payload={"s": "b"}, source_version=6)
    assert (r.changed, r.revision) == (False, 2)
    # mesma versão e conteúdo diferente: conflito
    with pytest.raises(Conflict) as exc:
        put(repo, payload={"s": "c"}, source_version=6)
    assert exc.value.details["current_source_version"] == 6
    # versão menor: conflito, mesmo com conteúdo igual ao antigo
    with pytest.raises(Conflict):
        put(repo, payload={"s": "a"}, source_version=5)
    # sem versão depois de usar versão: conflito
    with pytest.raises(Conflict):
        put(repo, payload={"s": "d"})


def test_higher_version_with_same_content_only_advances_version(repo):
    put(repo, payload={"s": "a"}, source_version=1)
    r = put(repo, payload={"s": "a"}, source_version=2)
    assert (r.changed, r.revision, r.source_version) == (False, 1, 2)
    with pytest.raises(Conflict):
        put(repo, payload={"s": "a"}, source_version=1)


def test_starting_to_use_versions_is_allowed(repo):
    put(repo, payload={"s": "a"})
    assert put(repo, payload={"s": "b"}, source_version=1).revision == 2


def test_put_after_cancel(repo):
    put(repo, payload={"s": "a"}, source_version=1)
    repo.cancel("order:1")
    r = put(repo, payload={"s": "a"}, source_version=1)
    assert (r.changed, r.status) == (False, "cancelled")
    with pytest.raises(Conflict):
        put(repo, payload={"s": "x"}, source_version=0)
    r = put(repo, payload={"s": "b"}, source_version=2)
    assert (r.changed, r.status, r.revision) == (True, "pending", 2)


def test_labels_event_and_secret_preserved_on_overwrite(repo):
    put(repo, payload={"s": "a"}, labels={"user_id": "42"}, event="status")
    secret = repo.get_secret("order:1")["secret"]
    put(repo, payload={"s": "b"})
    data = repo.get("order:1")
    assert data["labels"] == {"user_id": "42"}
    assert data["event"] == "status"
    assert repo.get_secret("order:1")["secret"] == secret


def test_labels_replaced_when_sent(repo):
    put(repo, payload={"s": "a"}, labels={"user_id": "42", "x": "1"})
    put(repo, payload={"s": "b"}, labels={"user_id": "43"})
    assert repo.get("order:1")["labels"] == {"user_id": "43"}


def test_secret_is_encrypted_at_rest(repo, services):
    put(repo)
    secret = repo.get_secret("order:1")["secret"]
    with services.db.read() as conn:
        stored = conn.execute(select(webhooks.c.secret_enc)).scalar_one()
    assert secret.startswith("whsec_")
    assert secret not in stored


def test_client_supplied_secret(repo):
    secret = "whsec_" + "A" * 43 + "="
    put(repo, secret=secret)
    assert repo.get_secret("order:1")["secret"] == secret


def test_concurrent_puts_same_key_produce_sequential_revisions(repo):
    from concurrent.futures import ThreadPoolExecutor

    def worker(i: int):
        return put(repo, payload={"i": i})

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(worker, range(40)))
    revisions = sorted(r.revision for r in results)
    assert revisions == list(range(1, 41))
    assert repo.get("order:1")["revision"] == 40


def test_concurrent_puts_new_key_single_row(repo, services):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: put(repo, key="k:new"), range(16)))
    assert sum(r.created for r in results) == 1
    with services.db.read() as conn:
        assert len(conn.execute(select(webhooks.c.id)).all()) == 1
