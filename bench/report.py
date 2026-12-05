"""Gera tabelas Markdown a partir dos JSON do benchmark.

uv run python -m bench.report bench/results/full-sqlite.json bench/results/full-postgres.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any


def g(d: Any, *path: str) -> Any:
    for p in path:
        if not isinstance(d, dict) or p not in d:
            return None
        d = d[p]
    return d


def fmt(v: Any, unit: str = "") -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        v = f"{v:,.0f}" if abs(v) >= 100 else f"{v:,.1f}" if abs(v) >= 10 else f"{v:,.2f}"
    return f"{v}{unit}".replace(",", ".") if isinstance(v, int) else f"{v}{unit}"


def lat(d: Any) -> str:
    if not d:
        return "—"
    return f"{fmt(d.get('p50'))} / {fmt(d.get('p95'))} / {fmt(d.get('p99'))}"


def res(s: dict[str, Any]) -> str:
    r = s.get("resources", {}).get("service", {})
    return f"{fmt(r.get('cpu_avg_pct'))}% / {fmt(r.get('cpu_max_pct'))}% · {fmt(r.get('rss_max_mib'))} MiB"


def label(rep: dict[str, Any]) -> str:
    topo = rep["service_config"].get("topology", "serve")
    return f"{rep['backend']} ({topo})"


def table(reports: list[dict[str, Any]]) -> str:
    cols = [label(r) for r in reports]
    rows: list[tuple[str, list[str]]] = []

    def row(name: str, fn: Any) -> None:
        rows.append((name, [fn(r["scenarios"]) for r in reports]))

    row(
        "Ingestão, chaves novas: PUT/s",
        lambda s: fmt(g(s, "ingest_new_keys", "ingest", "requests_per_second")),
    )
    row(
        "Ingestão: latência PUT p50/p95/p99 (ms)",
        lambda s: lat(g(s, "ingest_new_keys", "ingest", "latency_ms")),
    )
    row(
        "Ingestão: do envio do PUT à entrega p50/p95/p99 (ms)",
        lambda s: lat(g(s, "ingest_new_keys", "lag_ms")),
    )
    row("Ingestão: CPU média/máx · RSS máx", lambda s: res(s.get("ingest_new_keys", {})))
    row(
        "Ingestão: crescimento do banco",
        lambda s: fmt(g(s, "ingest_new_keys", "db_growth_mib"), " MiB"),
    )
    row(
        "Sobrescrita, mesmas chaves: PUT/s",
        lambda s: fmt(g(s, "overwrite_same_keys", "ingest", "requests_per_second")),
    )
    row(
        "Sobrescrita: revisões criadas → envios feitos",
        lambda s: (
            f"{fmt(g(s, 'overwrite_same_keys', 'revisions_created'))} → {fmt(g(s, 'overwrite_same_keys', 'receiver_requests'))}"
        ),
    )
    row(
        "Sobrescrita: chaves no estado final entregue",
        lambda s: fmt(g(s, "overwrite_same_keys", "keys_final_state_delivered")),
    )
    row(
        "Sobrescrita: 409 (atualizações atrasadas)",
        lambda s: fmt(g(s, "overwrite_same_keys", "ingest", "errors", "409") or 0),
    )
    row(
        "Destinatário rápido: entregas/s (drenando backlog)",
        lambda s: fmt(g(s, "delivery_fast_receiver", "deliveries_per_second")),
    )
    row(
        "Destinatário rápido: CPU média/máx · RSS máx",
        lambda s: res(s.get("delivery_fast_receiver", {})),
    )
    row(
        "Destinatário lento: rápidos entregues em (s)",
        lambda s: fmt(g(s, "slow_receiver_isolation", "fast_all_delivered_seconds")),
    )
    row(
        "Destinatário lento: atraso dos rápidos p50/p95/p99 (ms)",
        lambda s: lat(g(s, "slow_receiver_isolation", "fast_lag_ms")),
    )
    row(
        "Destinatário lento: drenagem total / esperada (s)",
        lambda s: (
            f"{fmt(g(s, 'slow_receiver_isolation', 'total_drain_seconds'))} / {fmt(g(s, 'slow_receiver_isolation', 'slow_expected_drain_seconds'))}"
        ),
    )
    row(
        "500 + timeout: tentativas no período",
        lambda s: (
            f"{fmt(g(s, 'errors_and_timeouts', 'attempts'))} em {fmt(g(s, 'errors_and_timeouts', 'observed_seconds'))} s"
        ),
    )
    row(
        "500 + timeout: atraso de tráfego saudável p95 (ms)",
        lambda s: fmt(g(s, "errors_and_timeouts", "healthy_probe_lag_ms", "p95")),
    )
    row(
        "500 + timeout: pendentes ao final (esperado = falhando)",
        lambda s: (
            f"{fmt(g(s, 'errors_and_timeouts', 'pending_after'))} / {fmt(g(s, 'errors_and_timeouts', 'failing_keys'))}"
        ),
    )
    row(
        "Indisponibilidade: drenar após recuperação (s)",
        lambda s: fmt(g(s, "outage_and_recovery", "drain_after_recovery_seconds")),
    )
    row(
        "Indisponibilidade: entregas/s na recuperação",
        lambda s: fmt(g(s, "outage_and_recovery", "deliveries_per_second_after_recovery")),
    )
    row(
        "Prune durante carga: PUT/s",
        lambda s: fmt(g(s, "prune_during_load", "ingest", "requests_per_second")),
    )
    row(
        "Prune durante carga: latência PUT p95 (ms)",
        lambda s: fmt(g(s, "prune_during_load", "ingest", "latency_ms", "p95")),
    )
    row(
        "Prune durante carga: banco pico → final",
        lambda s: (
            f"{fmt(g(s, 'prune_during_load', 'db_size_during_mib', 'peak'))} → {fmt(g(s, 'prune_during_load', 'db_size_during_mib', 'end'))} MiB"
        ),
    )
    row(
        "Prune durante carga: linhas restantes",
        lambda s: fmt(g(s, "prune_during_load", "rows_remaining")),
    )
    row(
        "Banco travado: pedidos aceitos / recusados",
        lambda s: (
            f"{fmt(g(s, 'database_locked_during_ingest', 'accepted'))} / {fmt(g(s, 'database_locked_during_ingest', 'refused'))}"
        ),
    )
    row(
        "Banco travado: aceitos pelo spool (202)",
        lambda s: fmt(g(s, "database_locked_during_ingest", "spooled")),
    )
    row(
        "Banco travado: latência PUT p99 / máx (ms)",
        lambda s: (
            f"{fmt(g(s, 'database_locked_during_ingest', 'ingest', 'latency_ms', 'p99'))} / {fmt(g(s, 'database_locked_during_ingest', 'ingest', 'latency_ms', 'max'))}"
        ),
    )
    row(
        "Banco travado: spool consolidado após destravar (s)",
        lambda s: fmt(g(s, "database_locked_during_ingest", "spool_drained_after_release_seconds")),
    )
    row(
        "Banco travado: tudo entregue após destravar (s)",
        lambda s: fmt(g(s, "database_locked_during_ingest", "all_delivered_after_release_seconds")),
    )
    row(
        "Reinício (kill -9): em trânsito no kill",
        lambda s: fmt(g(s, "restart_during_processing", "in_flight_when_killed")),
    )
    row(
        "Reinício: tempo até drenar tudo (s)",
        lambda s: fmt(g(s, "restart_during_processing", "recovery_seconds")),
    )
    row(
        "Reinício: mensagens entregues em duplicidade",
        lambda s: fmt(g(s, "restart_during_processing", "duplicate_messages")),
    )

    out = ["| Cenário | " + " | ".join(cols) + " |", "|---|" + "---|" * len(cols)]
    out += [f"| {name} | " + " | ".join(vals) + " |" for name, vals in rows]
    return "\n".join(out)


def env_table(reports: list[dict[str, Any]]) -> str:
    keys = [
        "date",
        "commit",
        "cpu_model",
        "cpu_count",
        "memory_gib",
        "platform",
        "python",
        "sqlite",
        "postgres",
    ]
    out = ["| | " + " | ".join(label(r) for r in reports) + " |", "|---|" + "---|" * len(reports)]
    for k in keys:
        out.append(
            f"| {k} | " + " | ".join(str(r["environment"].get(k, "—")) for r in reports) + " |"
        )
    out.append(
        "| configuração | " + " | ".join(r["service_config"]["mode"] for r in reports) + " |"
    )
    out.append("| perfil | " + " | ".join(r["profile"] for r in reports) + " |")
    return "\n".join(out)


def main() -> None:
    reports = [json.loads(Path(p).read_text()) for p in sys.argv[1:]]
    print("### Ambiente\n")
    print(env_table(reports))
    print("\n### Resultados\n")
    print(table(reports))


if __name__ == "__main__":
    main()
