"""Escritor da ingestão com commit em grupo (D-35)."""

from __future__ import annotations

import asyncio

import pytest

from mensageiro.ingest import Ingestor, Spooled
from mensageiro.repository import Conflict, NotFound, PutRequest, PutResult, Unavailable
from mensageiro.spool import SpoolFull

from .test_spool import db_down


def req(key: str, status: str, sv: int | None = None) -> PutRequest:
    return PutRequest(key=key, url="https://x.example/cb", payload={"s": status}, source_version=sv)


def make(services, **kw) -> Ingestor:
    return Ingestor(
        services.repo,
        services.spool,
        services.metrics,
        max_batch=kw.get("max_batch", 64),
        writers=kw.get("writers", 1),
    )


def run(coro):
    return asyncio.run(coro)


def test_apply_keeps_input_order_after_sorting_keys(services):
    ing = make(services)
    items = [(req(k, "a"), 0) for k in ("z:1", "a:1", "m:1", "a:1")]
    out = ing.apply(items)
    assert [o.key for o in out] == ["z:1", "a:1", "m:1", "a:1"]  # type: ignore[union-attr]
    assert [o.created for o in out] == [True, True, True, False]  # type: ignore[union-attr]


def test_conflict_is_per_item(services):
    ing = make(services)
    services.repo.put(req("k:1", "novo", 5))
    out = ing.apply([(req("k:1", "velho", 4), 0), (req("k:2", "a", 1), 0)])
    assert isinstance(out[0], Conflict) and out[0].details["current_source_version"] == 5
    assert isinstance(out[1], PutResult) and out[1].created


def test_unexpected_error_in_one_item_does_not_fail_the_others(services, monkeypatch):
    ing = make(services)
    real = services.repo._put

    def flaky(conn, r, rules):  # type: ignore[no-untyped-def]
        if r.key == "k:bad":
            raise RuntimeError("bug")
        return real(conn, r, rules)

    monkeypatch.setattr(services.repo, "_put", flaky)
    out = ing.apply([(req("k:1", "a"), 0), (req("k:bad", "a"), 0), (req("k:2", "a"), 0)])
    assert isinstance(out[0], PutResult) and isinstance(out[2], PutResult)
    assert isinstance(out[1], RuntimeError)
    assert services.repo.get("k:1")["status"] == "pending"


def test_database_down_spools_whole_batch_in_order(services, monkeypatch):
    ing = make(services)
    monkeypatch.setattr(services.repo, "put_many", db_down)
    out = ing.apply([(req("k:1", "a", 1), 10), (req("k:1", "b", 2), 11)])
    assert out == [Spooled("k:1", 1), Spooled("k:1", 2)]
    assert services.spool.pending == 2
    monkeypatch.undo()
    # Com pendências no spool, o próximo também vai para lá (ordem preservada).
    assert ing.apply([(req("k:1", "c", 3), 12)]) == [Spooled("k:1", 3)]
    report = services.spool.consolidate(services.repo.put_many)
    assert report.applied == 3
    assert services.repo.get("k:1")["payload"] == {"s": "c"}


def test_spool_full_returns_unavailable(services, monkeypatch):
    ing = make(services)
    monkeypatch.setattr(services.repo, "put_many", db_down)

    def full(_items):  # type: ignore[no-untyped-def]
        raise SpoolFull("cheio")

    monkeypatch.setattr(services.spool, "append_many", full)
    [out] = ing.apply([(req("k:1", "a"), 0)])
    assert isinstance(out, Unavailable) and out.status_code == 503


def test_without_spool_database_error_is_returned(services, monkeypatch):
    services.spool = None
    ing = make(services)
    monkeypatch.setattr(services.repo, "put_many", db_down)
    [out] = ing.apply([(req("k:1", "a"), 0)])
    assert type(out).__name__ == "OperationalError"


def test_concurrent_submits_of_one_key_apply_in_submission_order(services):
    ing = make(services, max_batch=8)

    async def main() -> list:
        # Tarefas criadas em ordem enfileiram em ordem (antes do primeiro await).
        tasks = [
            asyncio.create_task(ing.submit([(req("k:1", f"v{i}", i), 0)])) for i in range(1, 41)
        ]
        out = await asyncio.gather(*tasks)
        await ing.aclose()
        return out

    results = [r[0] for r in run(main())]
    assert all(isinstance(r, PutResult) for r in results)
    assert [r.revision for r in results] == list(range(1, 41))  # type: ignore[union-attr]
    assert services.repo.get("k:1")["payload"] == {"s": "v40"}


def test_large_submission_is_split_into_chunks(services):
    ing = make(services, max_batch=10)

    async def main() -> list:
        out = await ing.submit([(req(f"k:{i}", "a"), 0) for i in range(35)])
        await ing.aclose()
        return out

    out = run(main())
    assert len(out) == 35 and all(isinstance(o, PutResult) and o.created for o in out)
    count = next(
        s.value
        for m in services.metrics.registry.collect()
        if m.name == "mensageiro_ingest_batch_size"
        for s in m.samples
        if s.name.endswith("_count")
    )
    assert count >= 4  # 35 itens em pedaços de no máximo 10


@pytest.mark.parametrize("writers", [1, 3])
def test_many_writers_and_many_keys(services, writers):
    ing = make(services, max_batch=16, writers=writers)

    async def main() -> list:
        tasks = [
            asyncio.create_task(ing.submit([(req(f"k:{i % 25}", f"v{i}", i), 0)]))
            for i in range(200)
        ]
        out = await asyncio.gather(*tasks)
        await ing.aclose()
        return out

    results = [r[0] for r in run(main())]
    # Com mais de um escritor, a ordem entre lotes de uma chave não é garantida: o que vale é
    # que nenhuma versão menor sobrescreve uma maior (409) e a maior termina aplicada.
    assert all(isinstance(r, (PutResult, Conflict)) for r in results)
    for k in range(25):
        assert services.repo.get(f"k:{k}")["source_version"] == 175 + k


def test_cancelled_client_does_not_lose_the_write(services):
    ing = make(services)

    async def main() -> None:
        task = asyncio.create_task(ing.submit([(req("k:1", "a"), 0)]))
        await asyncio.sleep(0)  # enfileirou
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # O escritor ainda grava o item (a origem pode ter desistido, o pedido não).
        for _ in range(100):
            try:
                services.repo.get("k:1")
                break
            except NotFound:
                await asyncio.sleep(0.01)
        await ing.aclose()

    run(main())
    assert services.repo.get("k:1")["status"] == "pending"


def test_restarts_in_a_new_event_loop(services):
    ing = make(services)
    for i in range(2):  # cada asyncio.run é um loop novo (como TestClient sem contexto)
        [out] = run(ing.submit([(req(f"k:{i}", "a"), 0)]))
        assert isinstance(out, PutResult)
    run(ing.aclose())


def test_one_call_keeps_key_order_across_chunks_with_many_writers(services):
    """Lote quebrado em pedaços com vários escritores: a ordem da lista vale por chave."""
    ing = make(services, max_batch=2, writers=4)

    async def main() -> list:
        items = [(req("k:1", f"v{i}", i), 0) for i in range(1, 11)]
        items += [(req(f"k:{i}", "a"), 0) for i in range(2, 9)]
        out = await ing.submit(items)
        await ing.aclose()
        return out

    out = run(main())
    assert all(isinstance(o, PutResult) for o in out)
    assert [o.revision for o in out[:10]] == list(range(1, 11))  # type: ignore[union-attr]
    assert services.repo.get("k:1")["source_version"] == 10
