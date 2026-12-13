"""Credenciais por aplicação. A identidade sobrevive à troca de token."""

import hashlib
import secrets
from contextlib import suppress
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, func, insert, select, update
from sqlalchemy.exc import IntegrityError

from .repository import Repository
from .schema import attempts, source_tokens, sources, webhooks
from .scope import source_id
from .spool import DB_ERRORS


class Application(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,47}$")
    name: str = Field(min_length=1, max_length=100)


class Credential(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    role: Literal["publisher", "reader", "ingest"] = "publisher"
    expires_at: int | None = Field(default=None, gt=0, le=2**63 - 1)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class Applications:
    def __init__(self, repo: Repository):
        self.repo = repo
        self.db = repo.db
        self.clock = repo.clock

    def create(self, body: Application, actor: str) -> dict[str, Any]:
        try:
            with self.db.write() as conn:
                ident = conn.execute(
                    insert(sources).values(**body.model_dump()).returning(sources.c.id)
                ).scalar_one()
                self.repo._audit(
                    conn, actor, "source_create", body.slug, 1, None, self.clock.now_ms()
                )
        except IntegrityError as exc:
            raise HTTPException(409, "identificador já cadastrado") from exc
        return {"id": ident, **body.model_dump()}

    def lookup(self, ident: int) -> dict[str, Any]:
        with self.db.read() as conn:
            row = conn.execute(select(sources).where(sources.c.id == ident)).mappings().first()
        if not row:
            raise HTTPException(404, "aplicação inexistente")
        return dict(row)

    def enable(self, ident: int, enabled: bool, actor: str) -> dict[str, Any]:
        if ident == 1 and not enabled:
            raise HTTPException(409, "a aplicação de compatibilidade deve permanecer ativa")
        with self.db.write() as conn:
            if not conn.execute(
                update(sources).where(sources.c.id == ident).values(enabled=int(enabled))
            ).rowcount:
                raise HTTPException(404, "aplicação inexistente")
            self.repo._audit(
                conn,
                actor,
                "source_enable" if enabled else "source_disable",
                str(ident),
                1,
                None,
                self.clock.now_ms(),
            )
        return self.lookup(ident)

    def issue(self, ident: int, body: Credential, actor: str) -> dict[str, Any]:
        self.lookup(ident)
        now = self.clock.now_ms()
        if body.expires_at is not None and body.expires_at <= now:
            raise HTTPException(422, "validade deve ser futura")
        raw = "app_" + secrets.token_urlsafe(32)
        with self.db.write() as conn:
            tid = conn.execute(
                insert(source_tokens)
                .values(
                    source_id=ident, token_hash=digest(raw), created_at=now, **body.model_dump()
                )
                .returning(source_tokens.c.id)
            ).scalar_one()
            self.repo._audit(
                conn, actor, "source_token_create", f"{ident}/{tid}", 1, body.role, now
            )
        return {"id": tid, "source_id": ident, "token": raw, **body.model_dump()}

    def revoke(self, ident: int, tid: int, actor: str) -> None:
        now = self.clock.now_ms()
        with self.db.write() as conn:
            if not conn.execute(
                update(source_tokens)
                .where(
                    source_tokens.c.id == tid,
                    source_tokens.c.source_id == ident,
                    source_tokens.c.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            ).rowcount:
                raise HTTPException(404, "credencial ativa não encontrada")
            self.repo._audit(conn, actor, "source_token_revoke", f"{ident}/{tid}", 1, None, now)

    def authenticate(self, raw: str, ip: str, agent: str, ingest: bool) -> dict[str, Any] | None:
        now = self.clock.now_ms()
        t = source_tokens.c
        with self.db.read() as conn:
            row = (
                conn.execute(
                    select(
                        t.id,
                        t.source_id,
                        t.role,
                        sources.c.slug,
                        t.last_used_at,
                        t.last_ip,
                        t.user_agent,
                    )
                    .select_from(source_tokens.join(sources))
                    .where(
                        t.token_hash == digest(raw),
                        sources.c.enabled == 1,
                        t.revoked_at.is_(None),
                        t.expires_at.is_(None) | (t.expires_at > now),
                    )
                )
                .mappings()
                .first()
            )
        if not row or (row["role"] == "ingest") != ingest:
            return None
        # Limitar escritas no caminho quente. Nunca persistir o token recebido no User-Agent.
        agent = agent.replace(raw, "***").replace("\x00", "")[:200]
        if (
            row["last_used_at"] is None
            or now - row["last_used_at"] >= 60000
            or ip != row["last_ip"]
            or agent != row["user_agent"]
        ):
            with suppress(*DB_ERRORS), self.db.write(bounded=True) as conn:
                conn.execute(
                    update(source_tokens)
                    .where(t.id == row["id"], t.revoked_at.is_(None))
                    .values(last_used_at=now, last_ip=ip[:64], user_agent=agent)
                )
        return dict(row)

    def efficiency(self) -> dict[str, Any]:
        item = self.overview(False, source_id.get())[0]
        return {
            **item,
            "window_seconds": 86400,
            "first_attempt_deliveries": item["delivered"] - item["recovered"],
        }

    def overview(self, admin: bool, only: int | None = None) -> list[dict[str, Any]]:
        start = self.clock.now_ms() - 86400000
        scope = [] if only is None else [webhooks.c.source_id == only]
        with self.db.read() as conn:
            items = {
                r.id: dict(
                    r._mapping,
                    tokens=[],
                    pending=0,
                    attempts=0,
                    failures=0,
                    delivered=0,
                    recovered=0,
                    extra_attempts=0,
                    requests=0,
                )
                for r in conn.execute(
                    select(sources).where(*([] if only is None else [sources.c.id == only]))
                )
            }
            for sid, pending, created in conn.execute(
                select(
                    webhooks.c.source_id,
                    func.sum(case((webhooks.c.status == "pending", 1), else_=0)),
                    func.sum(case((webhooks.c.created_at >= start, 1), else_=0)),
                )
                .where(*scope)
                .group_by(webhooks.c.source_id)
            ):
                items[sid].update(pending=pending, requests=created)
            ok = attempts.c.outcome == "delivered"
            retry = attempts.c.attempt > 1
            for sid, total, failed, delivered, recovered, extra in conn.execute(
                select(
                    webhooks.c.source_id,
                    func.count(),
                    func.sum(case((attempts.c.outcome == "failed", 1), else_=0)),
                    func.sum(case((ok, 1), else_=0)),
                    func.sum(case((ok & retry, 1), else_=0)),
                    func.sum(case((retry, 1), else_=0)),
                )
                .select_from(attempts.join(webhooks))
                .where(attempts.c.started_at >= start, *scope)
                .group_by(webhooks.c.source_id)
            ):
                items[sid].update(
                    attempts=total,
                    failures=failed,
                    delivered=delivered,
                    recovered=recovered,
                    extra_attempts=extra,
                )
            if admin:
                for row in conn.execute(
                    select(*(c for c in source_tokens.c if c.name != "token_hash")).order_by(
                        source_tokens.c.id
                    )
                ).mappings():
                    items[row["source_id"]]["tokens"].append(dict(row))
        return sorted(items.values(), key=lambda r: (-r["failures"], -r["pending"], r["id"]))
