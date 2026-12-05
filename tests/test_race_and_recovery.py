"""A corrida central e a recuperação de reservas."""

from concurrent.futures import ThreadPoolExecutor

from mensageiro.policy import DeliveryOverrides
from mensageiro.repository import AttemptResult

from .conftest import put


def ok(clock):
    return AttemptResult(clock.now_ms(), 5, 200, True)


def fail(clock):
    return AttemptResult(clock.now_ms(), 5, 500, False, "HTTP 500")


def test_ack_of_old_revision_does_not_mark_new_revision_delivered(repo, clock):
    # 1. worker começa a enviar revisão 1
    put(repo, payload={"s": "executando"})
    [in_transit] = repo.claim(10)
    assert in_transit.revision == 1
    # 2. chega revisão 2
    assert put(repo, payload={"s": "entregue"}).revision == 2
    # 3. destinatário confirma revisão 1
    assert repo.record_attempt(in_transit, ok(clock)) == "superseded"

    state = repo.get("order:1")
    assert state["status"] == "pending"
    assert state["revision"] == 2
    assert state["attempts"] == 0
    # a próxima tentativa seleciona a revisão atual
    [nxt] = repo.claim(10)
    assert nxt.revision == 2
    assert nxt.body == b'{"s":"entregue"}'
    assert repo.record_attempt(nxt, ok(clock)) == "delivered"
    log = repo.get("order:1")["attempt_log"]
    assert [(a["revision"], a["outcome"]) for a in log] == [(2, "delivered"), (1, "superseded")]


def test_failure_of_old_revision_does_not_reschedule_new_one(repo, clock):
    put(repo, payload={"s": "a"})
    [old] = repo.claim(10)
    put(repo, payload={"s": "b"})
    assert repo.record_attempt(old, fail(clock)) == "superseded"
    state = repo.get("order:1")
    assert state["next_attempt_at"] == clock.now_ms()
    assert state["attempts"] == 0


def test_intermediate_revisions_never_sent(repo, clock):
    put(repo, payload={"s": "pendente"})
    put(repo, payload={"s": "executando"})
    put(repo, payload={"s": "entregue"})
    [claim] = repo.claim(10)
    assert claim.body == b'{"s":"entregue"}'
    assert repo.claim(10) == []


def test_unordered_new_revision_can_be_claimed_while_old_in_flight(repo):
    # Entrega ordenada desligada (D-47): comportamento antigo, dois envios simultâneos.
    unordered = DeliveryOverrides(ordered=False)
    put(repo, payload={"s": "a"}, delivery=unordered)
    [old] = repo.claim(10)
    put(repo, payload={"s": "b"}, delivery=unordered)
    [new] = repo.claim(10)
    assert (old.revision, new.revision) == (1, 2)
    assert old.lease_token != new.lease_token


def test_cancel_during_flight_wins(repo, clock):
    put(repo)
    [claim] = repo.claim(10)
    repo.cancel("order:1")
    assert repo.record_attempt(claim, ok(clock)) == "superseded"
    assert repo.get("order:1")["status"] == "cancelled"


def test_claimed_row_not_claimed_again_until_lease_expires(repo, clock):
    put(repo)
    [claim] = repo.claim(10)
    assert repo.claim(10) == []
    clock.advance(claim.policy.timeout_seconds + repo.settings.lease_margin_seconds + 1)
    [again] = repo.claim(10)
    assert again.revision == claim.revision
    assert again.message_id == claim.message_id  # mesma mensagem: receptor deduplica
    assert again.lease_token != claim.lease_token
    # o worker antigo (travado) não consegue mais gravar resultado
    assert repo.record_attempt(claim, ok(clock)) == "superseded"
    assert repo.record_attempt(again, ok(clock)) == "delivered"


def test_release_returns_claim_without_counting_attempt(repo):
    put(repo)
    [claim] = repo.claim(10)
    repo.release(claim)
    [again] = repo.claim(10)
    assert again.attempts == 0


def test_concurrent_claimers_never_share_rows(repo):
    for i in range(200):
        put(repo, key=f"k:{i}")

    def claimer(_):
        got = []
        while True:
            batch = repo.claim(7)
            if not batch:
                return got
            got.extend(c.key for c in batch)

    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(claimer, range(6)))
    keys = [k for r in results for k in r]
    assert len(keys) == 200
    assert len(set(keys)) == 200


def test_exclude_hosts(repo):
    put(repo, key="a", url="https://slow.example/cb")
    put(repo, key="b", url="https://fast.example/cb")
    claims = repo.claim(10, exclude_hosts={"slow.example"})
    assert [c.key for c in claims] == ["b"]


def test_concurrent_puts_and_acks_keep_invariants(repo, clock):
    """Invariante: se o status é delivered, a revisão atual foi a confirmada."""
    import random

    for i in range(20):
        put(repo, key=f"k:{i}", payload={"v": 0})

    def writer(n):
        rnd = random.Random(n)
        for v in range(1, 30):
            put(repo, key=f"k:{rnd.randrange(20)}", payload={"v": v, "w": n})

    def deliverer(_):
        for _ in range(60):
            for c in repo.claim(5):
                repo.record_attempt(c, ok(clock))

    with ThreadPoolExecutor(6) as pool:
        futures = [pool.submit(writer, n) for n in range(3)]
        futures += [pool.submit(deliverer, n) for n in range(3)]
        for f in futures:
            f.result()

    # drena o que sobrou
    while batch := repo.claim(50):
        for c in batch:
            repo.record_attempt(c, ok(clock))
    for i in range(20):
        state = repo.get(f"k:{i}")
        assert state["status"] == "delivered"
        delivered = [a for a in state["attempt_log"] if a["outcome"] == "delivered"]
        assert delivered[0]["revision"] == state["revision"]
        assert delivered[0]["message_id"] == state["message_id"]
