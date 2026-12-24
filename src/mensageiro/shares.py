"""Link de painel compartilhado por cliente (D-44) ou por destino (D-84).

Um link ativo por ``user_id`` ou por padrão de destino: gerar de novo substitui o anterior (que
para de funcionar na hora), e revogar apaga. O banco guarda só o SHA-256 do token. A visão é só
leitura e só daquele cliente ou destino: contagens, atrasos e as entregas recentes, sem payload,
sem URL completa (só o host), sem secrets e sem ações. A do destino junta todos os clientes.
"""

from __future__ import annotations

import builtins
import hashlib
import logging
import re
import secrets
import threading
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Any, NamedTuple

from sqlalchemy import (
    ColumnElement,
    Connection,
    Table,
    and_,
    case,
    delete,
    func,
    insert,
    or_,
    select,
    update,
)

from .destination_rules import normalize_pattern, url_conditions
from .hashing import mask_urls
from .repository import (
    CANCELLED,
    DELIVERED,
    EXPIRED,
    PENDING,
    UNDECRYPTABLE,
    NotFound,
    ServiceError,
    situation_of,
)
from .schema import attempts, destination_shares, ignored, share_links, webhooks
from .scope import source_id

if TYPE_CHECKING:
    from .repository import Repository

LINK_PREFIX = "shr_"
# Gravar "último uso" a cada visualização seria uma escrita a cada atualização do iframe.
LAST_USED_RESOLUTION_MS = 5 * 60 * 1000
VIEW_WINDOW_SECONDS = 86_400
RECENT_LIMIT = 50
ATTENTION_LIMIT = 20
ERROR_CHARS = 200
VIEW_CACHE_MAX_TARGETS = 1_000


class Target(NamedTuple):
    """O que o link mostra: ``user_id`` ou ``destination`` (padrão de URL)."""

    kind: str
    value: str


def new_token() -> str:
    return LINK_PREFIX + secrets.token_urlsafe(24)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    return values[min(len(values) - 1, int(q * len(values)))]


def _link(table: Table, column: Any, digest: str) -> Any:
    return select(table.c.source_id, column.label("value"), table.c.last_used_at).where(
        table.c.token_hash == digest
    )


class Shares:
    def __init__(self, repo: Repository) -> None:
        self.repo = repo
        self.db = repo.db
        self.clock = repo.clock
        # Visão por alvo em cache (SHARE_VIEW_CACHE_SECONDS): cada iframe aberto atualiza
        # sozinho, e várias abas do mesmo cliente não viram várias leituras do banco.
        self._cache: OrderedDict[tuple[int, Target], tuple[int, dict[str, Any]]] = OrderedDict()
        self._cache_lock = threading.Lock()

    def cached_view(self, target: Target) -> dict[str, Any]:
        ttl_ms = int(self.repo.settings.share_view_cache_seconds * 1000)
        now = self.clock.now_ms()
        with self._cache_lock:
            hit = self._cache.get((source_id.get(), target))
            if hit is not None and now - hit[0] < ttl_ms:
                return hit[1]
        data = self.view(target)
        if ttl_ms > 0:
            with self._cache_lock:
                self._cache[source_id.get(), target] = (now, data)
                self._cache.move_to_end((source_id.get(), target))
                while len(self._cache) > VIEW_CACHE_MAX_TARGETS:
                    self._cache.popitem(last=False)
        return data

    def forget(self, target: Target) -> None:
        with self._cache_lock:
            self._cache.pop((source_id.get(), target), None)

    # ------------------------------------------------------------ gestão (token completo)
    def create(self, user_id: str, actor: str) -> dict[str, Any]:
        """Cria o link do ``user_id`` ou substitui o atual. O token só aparece nesta resposta."""
        token = new_token()
        now = self.clock.now_ms()
        with self.db.write() as conn:
            replaced = (
                conn.execute(
                    delete(share_links).where(
                        share_links.c.source_id == source_id.get(), share_links.c.user_id == user_id
                    )
                ).rowcount
                > 0
            )
            conn.execute(
                insert(share_links),
                {
                    "source_id": source_id.get(),
                    "user_id": user_id,
                    "token_hash": token_hash(token),
                    "created_at": now,
                    "created_by": actor,
                },
            )
            self.repo._audit(
                conn,
                actor,
                "share_replace" if replaced else "share_create",
                user_id,
                1,
                None,
                now,
            )
        return {"user_id": user_id, "token": token, "created_at": now, "replaced": replaced}

    def revoke(self, user_id: str, actor: str) -> None:
        now = self.clock.now_ms()
        with self.db.write() as conn:
            gone = conn.execute(
                delete(share_links).where(
                    share_links.c.source_id == source_id.get(), share_links.c.user_id == user_id
                )
            )
            if not gone.rowcount:
                raise NotFound("nenhum link ativo para este user_id", user_id=user_id)
            self.repo._audit(conn, actor, "share_revoke", user_id, 1, None, now)

    def list(self) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute(
                select(
                    share_links.c.user_id,
                    share_links.c.created_at,
                    share_links.c.created_by,
                    share_links.c.last_used_at,
                )
                .where(share_links.c.source_id == source_id.get())
                .order_by(share_links.c.user_id)
            ).mappings()
            return [dict(r) for r in rows]

    def create_destination(self, pattern: str, actor: str) -> dict[str, Any]:
        """Cria o link do destino ou substitui o atual. O token só aparece nesta resposta."""
        try:
            pattern = normalize_pattern(pattern)
        except ValueError as exc:
            raise ServiceError(str(exc)) from exc
        token = new_token()
        now = self.clock.now_ms()
        t = destination_shares
        with self.db.write() as conn:
            gone = conn.execute(
                delete(t).where(t.c.source_id == source_id.get(), t.c.pattern == pattern)
            )
            replaced = gone.rowcount > 0
            ident = conn.execute(
                insert(t)
                .values(
                    source_id=source_id.get(),
                    pattern=pattern,
                    token_hash=token_hash(token),
                    created_at=now,
                    created_by=actor,
                )
                .returning(t.c.id)
            ).scalar_one()
            action = "share_replace" if replaced else "share_create"
            self.repo._audit(conn, actor, action, pattern, 1, None, now)
        return {
            "id": ident,
            "pattern": pattern,
            "token": token,
            "created_at": now,
            "replaced": replaced,
        }

    def revoke_destination(self, ident: int, actor: str) -> None:
        t = destination_shares
        with self.db.write() as conn:
            mine = (t.c.id == ident) & (t.c.source_id == source_id.get())
            pattern = conn.execute(select(t.c.pattern).where(mine)).scalar()
            if pattern is None:
                raise NotFound("nenhum link ativo com este id", id=ident)
            conn.execute(delete(t).where(mine))
            now = self.clock.now_ms()
            self.repo._audit(conn, actor, "share_revoke", pattern, 1, None, now)

    def list_destinations(self) -> builtins.list[dict[str, Any]]:
        t = destination_shares
        with self.db.read() as conn:
            rows = conn.execute(
                select(t.c.id, t.c.pattern, t.c.created_at, t.c.created_by, t.c.last_used_at)
                .where(t.c.source_id == source_id.get())
                .order_by(t.c.pattern)
            ).mappings()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------ visão pública
    def resolve(self, token: str) -> Target | None:
        """Alvo do link, ou ``None`` se o token não existe (ou foi revogado/substituído)."""
        if not token.startswith(LINK_PREFIX) or len(token) > 128:
            return None
        digest = token_hash(token)
        with self.db.read() as conn:
            kind, table, column = "user_id", share_links, share_links.c.user_id
            row = conn.execute(_link(table, column, digest)).first()
            if row is None:
                t = destination_shares
                kind, table, column = "destination", t, t.c.pattern
                row = conn.execute(_link(table, column, digest)).first()
        if row is None:
            return None
        now = self.clock.now_ms()
        if (row.last_used_at or 0) < now - LAST_USED_RESOLUTION_MS:
            with self.db.write() as conn:
                conn.execute(
                    update(table).where(table.c.token_hash == digest).values(last_used_at=now)
                )
        source_id.set(row.source_id)
        return Target(kind, str(row.value))

    @staticmethod
    def _of_target(conn: Connection, target: Target, table: Any) -> ColumnElement[bool]:
        source = source_id.get()
        if target.kind == "user_id":
            return and_(table.c.source_id == source, table.c.user_id == target.value)
        return and_(*url_conditions(conn, source, target.value, table))

    def view(self, target: Target) -> dict[str, Any]:
        """Resumo do cliente ou destino para o painel compartilhado (sem payload, URL nem
        secrets)."""
        now = self.clock.now_ms()
        since = now - VIEW_WINDOW_SECONDS * 1000
        with self.db.read() as conn:
            mine = self._of_target(conn, target, webhooks)
            by_status = {s: 0 for s in (PENDING, DELIVERED, EXPIRED, CANCELLED)}
            for status, count in conn.execute(
                select(webhooks.c.status, func.count()).where(mine).group_by(webhooks.c.status)
            ):
                by_status[status] = count
            p = (
                conn.execute(
                    select(
                        func.sum(case((webhooks.c.attempts > 0, 1), else_=0)).label("retrying"),
                        func.min(webhooks.c.revision_created_at).label("oldest"),
                    ).where(mine, webhooks.c.status == PENDING)
                )
                .mappings()
                .one()
            )
            finished: dict[str, int] = dict(
                conn.execute(
                    select(webhooks.c.status, func.count())
                    .where(mine, webhooks.c.finished_at >= since)
                    .group_by(webhooks.c.status)
                ).all()
            )
            a = (
                conn.execute(
                    select(func.count().label("total"), func.sum(attempts.c.success).label("ok"))
                    .select_from(attempts.join(webhooks, attempts.c.webhook_id == webhooks.c.id))
                    .where(mine, attempts.c.started_at >= since)
                )
                .mappings()
                .one()
            )
            lags = sorted(
                (f - c) / 1000
                for f, c in conn.execute(
                    select(webhooks.c.finished_at, webhooks.c.revision_created_at)
                    .where(mine, webhooks.c.status == DELIVERED, webhooks.c.finished_at >= since)
                    .limit(5_000)
                )
            )
            awaiting = conn.execute(
                select(func.count()).where(
                    self._of_target(conn, target, ignored),
                    ignored.c.status == "ignored",
                )
            ).scalar_one()
            cols = (
                webhooks.c.key,
                webhooks.c.status,
                webhooks.c.event,
                webhooks.c.revision,
                webhooks.c.source_version,
                webhooks.c.attempts,
                webhooks.c.url_host,
                webhooks.c.last_status_code,
                webhooks.c.last_error,
                webhooks.c.last_attempt_at,
                webhooks.c.next_attempt_at,
                webhooks.c.expires_at,
                webhooks.c.revision_created_at,
                webhooks.c.finished_at,
                webhooks.c.finish_reason,
                webhooks.c.terminal,
            )
            recent = (
                conn.execute(
                    select(*cols)
                    .where(mine)
                    .order_by(webhooks.c.updated_at.desc(), webhooks.c.id.desc())
                    .limit(RECENT_LIMIT)
                )
                .mappings()
                .all()
            )
            attention = (
                conn.execute(
                    select(*cols)
                    .where(
                        mine,
                        or_(
                            and_(webhooks.c.status == PENDING, webhooks.c.attempts > 0),
                            and_(webhooks.c.status == EXPIRED, webhooks.c.finished_at >= since),
                        ),
                    )
                    .order_by(webhooks.c.updated_at.desc(), webhooks.c.id.desc())
                    .limit(ATTENTION_LIMIT)
                )
                .mappings()
                .all()
            )
        total = int(a["total"] or 0)
        ok = int(a["ok"] or 0)
        return {
            # A query do padrão pode ter um token: não aparece para quem recebe o link.
            target.kind: target.value
            if target.kind == "user_id"
            else target.value.partition("?")[0],
            "generated_at": now,
            "window_seconds": VIEW_WINDOW_SECONDS,
            "by_status": by_status,
            "pending": {
                "total": by_status[PENDING],
                "retrying": int(p["retrying"] or 0),
                "oldest_age_seconds": (now - p["oldest"]) / 1000 if p["oldest"] else None,
            },
            "window": {
                "delivered": int(finished.get(DELIVERED, 0)),
                "expired": int(finished.get(EXPIRED, 0)),
                "cancelled": int(finished.get(CANCELLED, 0)),
                "attempts": total,
                "attempts_failed": total - ok,
                "failure_rate": (total - ok) / total if total else None,
                "delivery_lag_seconds": {
                    "p50": _percentile(lags, 0.5),
                    "p95": _percentile(lags, 0.95),
                },
            },
            "ignored_awaiting_review": int(awaiting),
            "attention": [_item(r) for r in attention],
            "recent": [_item(r) for r in recent],
        }


def _item(row: Any) -> dict[str, Any]:
    error = row["last_error"]
    if row["finish_reason"] == UNDECRYPTABLE:  # detalhe de configuração do serviço, não do cliente
        error = "falha interna do serviço; nada foi enviado"
    return {
        "key": row["key"],
        "status": row["status"],
        "situation": situation_of(row["status"], row["attempts"], row["finish_reason"]),
        "event": row["event"],
        "revision": row["revision"],
        "source_version": row["source_version"],
        "terminal": bool(row["terminal"]),
        "attempts": row["attempts"],
        "host": row["url_host"],
        "last_status_code": row["last_status_code"],
        # A URL completa não aparece (D-44): nem query (tokens) nem usuário/senha.
        "last_error": mask_urls(error)[:ERROR_CHARS] if error else None,
        "last_attempt_at": row["last_attempt_at"],
        "next_attempt_at": row["next_attempt_at"] if row["status"] == PENDING else None,
        "expires_at": row["expires_at"] if row["status"] == PENDING else None,
        "revision_created_at": row["revision_created_at"],
        "finished_at": row["finished_at"],
    }


class RateLimiter:
    """Limite por IP em memória (janela fixa de 1 minuto) para ``/share/*``."""

    def __init__(self, per_minute: int, max_ips: int = 10_000) -> None:
        self.per_minute = per_minute
        self.max_ips = max_ips
        self._hits: dict[str, tuple[int, int]] = {}
        self._lock = threading.Lock()

    def allow(self, ip: str, now: float | None = None) -> tuple[bool, int]:
        """``(permitido, segundos até a próxima janela)``."""
        if self.per_minute <= 0:
            return True, 0
        t = time.monotonic() if now is None else now
        window = int(t // 60)
        with self._lock:
            if len(self._hits) > self.max_ips:
                self._hits = {k: v for k, v in self._hits.items() if v[0] == window}
                if len(self._hits) > self.max_ips:
                    self._hits.clear()
            w, n = self._hits.get(ip, (window, 0))
            if w != window:
                n = 0
            n += 1
            self._hits[ip] = (window, n)
        return n <= self.per_minute, 60 - int(t % 60)


_SECRET_PATH = re.compile(r"/(share|v1/ingest|analysis)/[^/?\s]+")


def redact_share_path(text: str) -> str:
    """Tira o token do caminho (logs de acesso): ``/share/shr_...`` vira ``/share/***`` e
    ``/v1/ingest/<token>`` vira ``/v1/ingest/***`` (D-49); o link de análise também (D-74)."""
    return _SECRET_PATH.sub(lambda m: f"/{m.group(1)}/***", text)


class AccessLogFilter(logging.Filter):
    """O token do link (D-44) e o de ingestão (D-49) vão na URL; o log de acesso não os grava."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and any(
            isinstance(a, str) and ("/share/" in a or "/v1/ingest/" in a or "/analysis/" in a)
            for a in args
        ):
            record.args = tuple(redact_share_path(a) if isinstance(a, str) else a for a in args)
        return True


def install_access_log_filter() -> None:
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, AccessLogFilter) for f in access.filters):
        access.addFilter(AccessLogFilter())
