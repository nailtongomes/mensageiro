"""Supervisão sem acesso aos pedidos brutos."""

import secrets
from collections import Counter
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, insert, or_, select, update

from .diagnostics import SAMPLE
from .errorclass import error_class
from .repository import Repository
from .schema import attempts, sources, supervisors, webhooks
from .shares import RateLimiter
from .sources import digest


class SupervisorSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=100)
    # Exigir escolha explícita. null concede supervisão global.
    source_id: int | None = Field(gt=0, le=2147483647)
    days: int = Field(default=30, ge=1, le=365)


class Supervisors:
    def __init__(self, repo: Repository):
        self.repo = repo
        self.limit = RateLimiter(30)

    def issue(self, spec: SupervisorSpec, actor: str) -> dict[str, Any]:
        raw = "sup_" + secrets.token_urlsafe(32)
        now = self.repo.clock.now_ms()
        expiry = now + spec.days * 86400000
        with self.repo.db.write() as c:
            if spec.source_id is not None and not c.scalar(
                select(sources.c.enabled).where(sources.c.id == spec.source_id)
            ):
                raise HTTPException(404, "Aplicação indisponível")
            sid = c.execute(
                insert(supervisors)
                .values(
                    name=spec.name,
                    source_id=spec.source_id,
                    created_at=now,
                    expires_at=expiry,
                    token_hash=digest(raw),
                )
                .returning(supervisors.c.id)
            ).scalar_one()
            self.repo._audit(
                c, actor, "supervisor_create", str(sid), 1, str(spec.source_id or "global"), now
            )
        return {"id": sid, "token": raw, "expires_at": expiry, "source_id": spec.source_id}

    def listing(self) -> list[dict[str, Any]]:
        t = supervisors.c
        with self.repo.db.read() as c:
            return [
                dict(r)
                for r in c.execute(
                    select(
                        t.id,
                        t.name,
                        t.source_id,
                        t.created_at,
                        t.expires_at,
                        t.last_used_at,
                        t.revoked_at,
                    ).order_by(t.id.desc())
                ).mappings()
            ]

    def revoke(self, sid: int, actor: str) -> None:
        now = self.repo.clock.now_ms()
        t = supervisors.c
        with self.repo.db.write() as c:
            if not c.execute(
                update(supervisors)
                .where(t.id == sid, t.revoked_at.is_(None))
                .values(revoked_at=now)
            ).rowcount:
                raise HTTPException(404, "Supervisor ativo inexistente")
            self.repo._audit(c, actor, "supervisor_revoke", str(sid), 1, None, now)

    def verify(self, raw: str, endpoint: str, selected: bool) -> dict[str, Any] | None:
        now = self.repo.clock.now_ms()
        t = supervisors.c
        with self.repo.db.read() as c:
            row = c.execute(
                select(t.id, t.source_id)
                .select_from(supervisors.outerjoin(sources))
                .where(
                    t.token_hash == digest(raw),
                    t.revoked_at.is_(None),
                    t.expires_at > now,
                    or_(t.source_id.is_(None), sources.c.enabled == 1),
                )
            ).first()
        if not row:
            return None
        allowed, retry = self.limit.allow(str(row.id))
        if not allowed:
            raise HTTPException(429, "Limite de supervisão", headers={"Retry-After": str(retry)})
        allowed_routes = {
            "whoami",
            "operations_summary",
            "operations_application",
            "operations_failures",
        }
        if row.source_id is None:
            allowed_routes.add("operations_infrastructure")
        if selected or endpoint not in allowed_routes:
            raise HTTPException(403, "Supervisor restrito às consultas operacionais autorizadas")
        with self.repo.db.write(bounded=True) as c:
            if not c.execute(
                update(supervisors)
                .where(
                    t.id == row.id, t.revoked_at.is_(None), t.expires_at > self.repo.clock.now_ms()
                )
                .values(last_used_at=now)
            ).rowcount:
                raise HTTPException(401, "Credencial inválida")
            self.repo._audit(c, f"supervisor:{row.id}", "supervisor_query", endpoint, 1, None, now)
        return dict(row._mapping)


def safe_report(report: dict[str, Any], now: int) -> dict[str, Any]:
    # Projeção explícita. Nunca repassar mensagens, causas brutas ou campos futuros.
    current = report["current"]
    return {
        "generated_at": report["generated_at"],
        "data_age_seconds": max(0, (now - report["generated_at"]) // 1000),
        "status": report["status"],
        "trend": report["trend"],
        "current": {
            k: current[k]
            for k in ("attempts", "delivered", "failure_rate", "attempt_p95_ms", "due", "lag")
        },
        "sample_limit_reached": report["data_quality"]["sample_limit_reached"],
        "findings": [
            {
                k: f[k]
                for k in ("code", "severity", "current", "previous", "unit", "recommended_action")
            }
            for f in report["findings"]
        ],
    }


def flow_metrics(repo: Repository, sid: int, report: dict[str, Any]) -> dict[str, Any]:
    # Exclusivo do detalhe solicitado. Mesma janela e exclusão de testes do diagnóstico.
    w, a = webhooks.c, attempts.c
    end = report["generated_at"]
    minutes = report["window_minutes"]
    start = end - minutes * 60000
    scope = (
        w.source_id == sid,
        or_(w.source_id != 1, w.user_id.is_(None), w.user_id != repo.settings.test_user_id),
    )
    with repo.db.read() as conn:
        arrivals = conn.execute(
            select(func.count())
            .select_from(webhooks)
            .where(*scope, w.revision_created_at.between(start, end))
        ).scalar_one()
        first, success = conn.execute(
            select(func.count(), func.count().filter(a.outcome == "delivered"))
            .select_from(attempts.join(webhooks))
            .where(
                *scope,
                a.started_at.between(start, end),
                a.attempt == 1,
                a.outcome.in_(("failed", "delivered")),
            )
        ).one()
    current = report["current"]
    quality = report["data_quality"]
    net = current["delivered"] - arrivals
    estimate = None
    if current["due"] == 0:
        estimate = 0
    elif net > 0 and current["delivered"] >= SAMPLE and not quality["sample_limit_reached"]:
        estimate = (current["due"] * minutes * 60 + net - 1) // net
    return {
        "first_attempts": first,
        "first_attempt_success_rate": round(success / first, 4) if first else None,
        "arrivals_per_minute": round(arrivals / minutes, 3),
        "estimated_drain_seconds": estimate,
    }


def application_report(report: dict[str, Any], now: int) -> dict[str, Any]:
    metrics = (
        "attempts",
        "delivered",
        "failure_rate",
        "attempt_p95_ms",
        "attempts_per_delivery",
        "throughput",
    )
    quality = report["data_quality"]
    return {
        **safe_report(report, now),
        "window_minutes": report["window_minutes"],
        "baseline_minutes": report["baseline_minutes"],
        "sufficient_samples": quality["sufficient_samples"],
        "comparable": quality["comparable"],
        "current": {k: report["current"][k] for k in (*metrics, "due", "lag")},
        "previous": {k: report["previous"][k] for k in metrics},
    }


def failure_report(repo: Repository, sid: int) -> dict[str, Any]:
    now = repo.clock.now_ms()
    a, w = attempts.c, webhooks.c
    limit = 2000
    with repo.db.read() as conn:
        if conn.scalar(select(sources.c.id).where(sources.c.id == sid)) is None:
            raise HTTPException(404, "Aplicação inexistente")
        rows = conn.execute(
            select(a.status_code, a.error)
            .select_from(attempts.join(webhooks))
            .where(
                w.source_id == sid,
                or_(w.source_id != 1, w.user_id.is_(None), w.user_id != repo.settings.test_user_id),
                a.started_at.between(now - 900000, now),
                a.outcome == "failed",
            )
            .order_by(a.started_at.desc(), a.id.desc())
            .limit(limit + 1)
        ).all()
    counts = Counter(error_class(r.status_code, r.error) or "outro" for r in rows[:limit])
    return {
        "schema_version": 1,
        "source_id": sid,
        "generated_at": now,
        "window_minutes": 15,
        "sample_limit_reached": len(rows) > limit,
        "failures": sum(counts.values()),
        "by_class": dict(counts),
    }
