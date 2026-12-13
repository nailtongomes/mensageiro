"""Diagnóstico sem identificadores. Agregação compartilhada entre painel, alertas e links."""

from __future__ import annotations

import threading
from typing import Any

from sqlalchemy import func, or_, select

from .schema import attempts, sources, webhooks
from .stats import Stats, TtlCache, _percentile

MINUTE = 60_000
SAMPLE = 20
LIMIT = 20000


def measures(rows: list[Any], minutes: float) -> dict[str, Any]:
    n = len(rows)
    delivered = sum(r.outcome == "delivered" for r in rows)
    return {
        "attempts": n,
        "delivered": delivered,
        "failure_rate": round(sum(r.outcome == "failed" for r in rows) / n, 4) if n else None,
        "attempt_p95_ms": _percentile(sorted(float(r.duration_ms) for r in rows), 0.95),
        "attempts_per_delivery": round(n / delivered, 3) if delivered else None,
        "throughput": round(delivered / minutes, 3),
    }


def evaluate(
    now: int, windows: list[list[Any]], due: int, lag: int, growing: bool, settings: Any
) -> dict[str, Any]:
    # Duas metades da janela recente precisam confirmar a piora sobre a hora anterior.
    old, a, b = windows
    recent = measures(a + b, 15)
    previous = measures(old, 60)
    parts = [measures(x, 7.5) for x in (a, b)]
    enough = len(a) + len(b) >= SAMPLE
    comparable = len(old) >= SAMPLE and min(len(a), len(b)) >= SAMPLE // 2
    findings: list[dict[str, Any]] = []

    def add(code: str, metric: str, unit: str, action: str, critical: bool = False) -> None:
        findings.append(
            {
                "code": code,
                "severity": "critical" if critical else "warning",
                "current": recent.get(metric),
                "previous": previous.get(metric),
                "unit": unit,
                "sample_size": recent["attempts"],
                "possible_cause": {
                    "attempt_p95_ms": "destination_slow",
                    "failure_rate": "delivery_errors",
                    "attempts_per_delivery": "repeated_failures",
                }.get(metric, "capacity_or_destination"),
                "recommended_action": action,
            }
        )

    recent.update(due=due, lag=lag)
    if lag >= settings.alert_delivery_lag_seconds and due:
        add("delivery_overdue", "lag", "s", "Conferir o worker e os pedidos vencidos.", True)
    if growing or due >= settings.alert_backlog_due:
        add(
            "queue_growing" if growing else "queue_high",
            "due",
            "pedidos",
            "Verificar a capacidade de entrega e os destinos lentos.",
        )
    if enough and recent["failure_rate"] >= settings.alert_failure_rate:
        add(
            "high_failure_rate",
            "failure_rate",
            "fração",
            "Verificar falhas por classe e destino.",
            True,
        )
    if comparable:
        for metric, code, unit, factor, delta, action in [
            (
                "failure_rate",
                "failures_rising",
                "fração",
                1.5,
                0.05,
                "Verificar classes de erro e respostas HTTP.",
            ),
            (
                "attempt_p95_ms",
                "latency_rising",
                "ms",
                3.0,
                250.0,
                "Comparar o tempo de resposta dos destinos.",
            ),
            (
                "attempts_per_delivery",
                "retries_rising",
                "tentativas/entrega",
                1.5,
                0.5,
                "Revisar retentativas e destinos instáveis.",
            ),
        ]:
            base = previous[metric]
            if base is not None and all(
                p[metric] is not None and p[metric] >= max(base * factor, base + delta)
                for p in [*parts, recent]
            ):
                add(code, metric, unit, action)
        # Comparar contagens por minuto apenas quando nenhuma janela foi truncada.
        if (
            due
            and previous["delivered"] >= SAMPLE
            and max(map(len, windows)) < LIMIT
            and all(p["throughput"] <= previous["throughput"] * 0.5 for p in parts)
        ):
            add(
                "throughput_down",
                "throughput",
                "entregas/min",
                "Verificar concorrência, fila vencida e workers.",
            )
    critical = any(f["severity"] == "critical" for f in findings)
    status = (
        "critical"
        if critical
        else "warning"
        if findings
        else "healthy"
        if enough
        else "insufficient_data"
    )
    return {
        "schema_version": 1,
        "generated_at": now,
        "status": status,
        "trend": "worsening"
        if growing
        or any(
            f["previous"] is not None and f["code"] not in ("high_failure_rate",) for f in findings
        )
        else "stable"
        if comparable
        else "unknown",
        "window_minutes": 15,
        "baseline_minutes": 60,
        "current": recent,
        "previous": previous,
        "findings": findings,
        "data_quality": {
            "sufficient_samples": enough,
            "comparable": comparable,
            "sample_limit_reached": max(map(len, windows)) >= LIMIT,
            "global_health_available": False,
        },
    }


class Diagnostics:
    def __init__(self, stats: Stats):
        self.stats = stats
        self.cache = TtlCache(30 if stats.settings.stats_cache_seconds else 0)
        self.history: dict[int, list[tuple[int, int]]] = {}
        self.lock = threading.Lock()

    def reports(self) -> dict[int, dict[str, Any]]:
        data: dict[int, dict[str, Any]] = self.cache.get("applications", self._compute)
        return data

    def get(self, sid: int) -> dict[str, Any]:
        data = self.reports()
        if sid not in data:
            self.cache.clear()
            data = self.reports()
        return data[sid]

    def _compute(self) -> dict[int, dict[str, Any]]:
        now = self.stats.clock.now_ms()
        s = self.stats.settings
        w = webhooks.c
        real = or_(w.source_id != 1, w.user_id.is_(None), w.user_id != s.test_user_id)
        with self.stats.db.read() as conn:
            ids = list(conn.scalars(select(sources.c.id)))
            queues = {
                r.source_id: (r.n, (now - r.oldest) // 1000)
                for r in conn.execute(
                    select(
                        w.source_id,
                        func.count().label("n"),
                        func.min(w.next_attempt_at).label("oldest"),
                    )
                    .where(
                        real,
                        w.status == "pending",
                        w.next_attempt_at <= now,
                        or_(w.lease_token.is_(None), w.lease_expires_at <= now),
                    )
                    .group_by(w.source_id)
                )
            }
            windows: dict[int, list[list[Any]]] = {sid: [[], [], []] for sid in ids}
            times = [now - 75 * MINUTE, now - 15 * MINUTE, now - 450000, now + 1]
            # Um acesso por janela, mesmo com vários publicadores. A instalação
            # de uma aplicação usa diretamente o índice ix_attempts_started.
            for i in range(3):
                query = (
                    select(w.source_id, attempts.c.duration_ms, attempts.c.outcome)
                    .select_from(attempts.join(webhooks))
                    .where(
                        real,
                        attempts.c.started_at >= times[i],
                        attempts.c.started_at < times[i + 1],
                    )
                )
                order = (attempts.c.started_at.desc(), attempts.c.id.desc())
                if len(ids) == 1:
                    sample = query.where(w.source_id == ids[0]).order_by(*order).limit(LIMIT)
                else:
                    ranked = query.add_columns(
                        func.row_number()
                        .over(partition_by=w.source_id, order_by=order)
                        .label("pos")
                    ).subquery()
                    sample = select(
                        ranked.c.source_id, ranked.c.duration_ms, ranked.c.outcome
                    ).where(ranked.c.pos <= LIMIT)
                for row in conn.execute(sample):
                    if row.source_id in windows:
                        windows[row.source_id][i].append(row)
        result = {}
        with self.lock:
            for sid in ids:
                due, lag = queues.get(sid, (0, 0))
                points = self.history.setdefault(sid, [])
                if points and now - points[-1][0] > 5 * MINUTE:
                    points.clear()
                if not points or now - points[-1][0] >= MINUTE:
                    points.append((now, due))
                    del points[:-3]
                growing = (
                    len(points) == 3
                    and points[0][1] < points[1][1] < points[2][1] <= due
                    and due >= 10
                )
                result[sid] = evaluate(now, windows[sid], due, lag, growing, s)
        return result


def markdown(report: dict[str, Any]) -> str:
    state = {
        "critical": "Degradado",
        "warning": "Atenção",
        "healthy": "Saudável",
        "insufficient_data": "Amostra insuficiente",
    }
    r = report["current"]
    lines = [
        f"# Diagnóstico de entrega · {state[report['status']]}",
        f"Últimos 15 minutos, comparados à hora anterior. "
        f"{r['attempts']} tentativas na amostra e {r['due']} pedidos vencidos.",
        "Esta visão cobre apenas a aplicação. A saúde global está fora do escopo.",
    ]
    if report["data_quality"]["sample_limit_reached"]:
        lines.append("Limite da amostra atingido. As contagens podem ser parciais.")
    if not report["data_quality"]["comparable"]:
        lines.append("Amostra insuficiente para comparar tendências.")
    for f in report["findings"]:
        before = "" if f["previous"] is None else f" (antes {f['previous']})"
        lines.append(
            f"- {f['code']} · {f['current']} {f['unit']}{before}. {f['recommended_action']}"
        )
    return "\n\n".join(lines) + "\n"
