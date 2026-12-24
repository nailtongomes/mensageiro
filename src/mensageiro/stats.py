"""Agregações para dashboard, painéis externos e alertas."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import case, exists, func, or_, select, text, true

from .errorclass import error_class, error_class_expr
from .repository import (
    CANCELLED,
    DELIVERED,
    EXPIRED,
    PENDING,
    UNDECRYPTABLE_ERROR,
    Filters,
    Repository,
    situation_expr,
)
from .schema import attempts, ignored, labels, webhooks, workers
from .scope import source_id

REPORT_KINDS = ("expired", "aborted", "exported", "ignored")
# Quantos itens o texto pronto lista antes de resumir com "e mais N".
SUMMARY_TEXT_MAX_ITEMS = 20

_KIND_LABEL = {
    "expired": ("não entregue", "não entregues"),
    "aborted": ("envio interrompido", "envios interrompidos"),
    "exported": ("envio transferido", "envios transferidos"),
    "ignored": ("atualização ignorada", "atualizações ignoradas"),
}
_IGNORED_TEXT = {
    "terminal": "chegou depois de um estado final do pedido e foi ignorada",
    "spool_conflict": "era mais antiga que a versão já registrada e foi ignorada",
    "spool_stale": "era mais antiga que a versão já registrada e foi ignorada",
    "invalid": "chegou com dados inválidos e não foi enviada",
}


def _fmt_time(ms: int, tz: timezone, with_year: bool = False) -> str:
    dt = datetime.fromtimestamp(ms / 1000, tz)
    return dt.strftime("%d/%m/%Y %H:%M" if with_year else "%d/%m %H:%M")


def _plural(n: int, kind: str) -> str:
    one, many = _KIND_LABEL.get(kind, (kind, kind))
    return f"{n} {one if n == 1 else many}"


def _item_text(item: dict[str, Any], tz: timezone) -> str:
    ref = item["key"] + (f" ({item['event']})" if item.get("event") else "")
    when = _fmt_time(item["at"], tz)
    kind = item["kind"]
    if kind == "expired" and item.get("detail") == UNDECRYPTABLE_ERROR:
        what = "não enviado por uma falha interna do nosso serviço"  # nada de chave ou config
    elif kind == "expired":
        attempts = item.get("attempts") or 0
        what = (
            f"não confirmado pelo seu endpoint após {attempts} "
            f"{'tentativa' if attempts == 1 else 'tentativas'}"
        )
        if item.get("last_status_code"):
            what += f" (última resposta HTTP {item['last_status_code']})"
        elif item.get("detail"):
            what += f" (último erro: {str(item['detail'])[:120]})"
    elif kind == "aborted":
        what = "envio interrompido pela nossa equipe"
    elif kind == "exported":
        what = "envio transferido para outro processo da nossa equipe"
    else:
        what = "atualização " + _IGNORED_TEXT.get(item.get("reason") or "", "foi ignorada")
    return f"- {when} · {ref}: {what}"


def summary_text(group: dict[str, Any], since: int, until: int, tz_offset_minutes: int) -> str:
    """Texto pronto (pt-BR) para avisar um cliente, sem dados internos (payload, secret)."""
    tz = timezone(timedelta(minutes=tz_offset_minutes))
    sign = "-" if tz_offset_minutes < 0 else "+"
    hh, mm = divmod(abs(tz_offset_minutes), 60)
    zone = f"UTC{sign}{hh:02d}:{mm:02d}"
    counts = ", ".join(_plural(n, k) for k, n in group["counts"].items())
    lines = [
        f"Entre {_fmt_time(since, tz, True)} e {_fmt_time(until, tz, True)} ({zone}), "
        f"{group['total']} {'notificação teve' if group['total'] == 1 else 'notificações tiveram'}"
        f" problema: {counts}.",
        "",
    ]
    shown = group["items"][:SUMMARY_TEXT_MAX_ITEMS]
    lines.extend(_item_text(item, tz) for item in shown)
    if len(group["items"]) > len(shown):
        lines.append(f"- e mais {len(group['items']) - len(shown)}.")
    return "\n".join(lines)


GROUP_SORTS = ("pending", "failing", "expired", "total", "oldest_pending_age", "delivered")


def _percentile(sorted_values: list[float], p: float) -> float | None:
    if not sorted_values:
        return None
    idx = min(len(sorted_values) - 1, max(0, round(p * (len(sorted_values) - 1))))
    return sorted_values[idx]


def _attempt_of_source() -> Any:
    """Tentativas da aplicação da requisição. EXISTS por tentativa: a janela (``started_at``)
    decide o que ler. Com ``IN (todos os webhooks da aplicação)``, o SQLite percorria a tabela
    de webhooks inteira para somar a última hora (D-83)."""
    return exists().where(
        webhooks.c.id == attempts.c.webhook_id, webhooks.c.source_id == source_id.get()
    )


class TtlCache:
    """Cache curto por chave (``STATS_CACHE_SECONDS``) para leituras caras repetidas.

    Cada aba aberta do painel pede o resumo e os alertas a cada 10 s; com o cache, N abas (e
    monitores) custam uma agregação a cada poucos segundos. Quem chega enquanto o valor é
    calculado espera esse cálculo em vez de disparar outro igual. Falhas não ficam em cache.
    ``seconds`` 0 desliga."""

    MAX_KEYS = 64

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self._data: dict[Any, tuple[float, Any]] = {}
        self._locks: dict[Any, threading.Lock] = {}
        self._guard = threading.Lock()

    def get(self, key: Any, compute: Callable[[], Any]) -> Any:
        if self.seconds <= 0:
            return compute()
        hit = self._data.get(key)
        if hit is not None and time.monotonic() - hit[0] < self.seconds:
            return hit[1]
        with self._guard:
            if len(self._locks) > self.MAX_KEYS:  # ex.: muitas janelas diferentes
                self._locks.clear()
                self._data.clear()
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            hit = self._data.get(key)
            if hit is not None and time.monotonic() - hit[0] < self.seconds:
                return hit[1]
            value = compute()
            self._data[key] = (time.monotonic(), value)
            return value

    def clear(self) -> None:
        self._data.clear()


class Stats:
    def __init__(self, repo: Repository) -> None:
        self.repo = repo
        self.db = repo.db
        self.settings = repo.settings
        self.clock = repo.clock

    def db_size_bytes(self) -> int | None:
        path = self.db.sqlite_path()
        if path is not None:
            total = 0
            for suffix in ("", "-wal", "-shm"):
                p = path.with_name(path.name + suffix)
                if p.exists():
                    total += p.stat().st_size
            return total
        if self.db.is_sqlite:
            return None
        with self.db.read() as conn:
            return int(
                conn.execute(text("SELECT pg_database_size(current_database())")).scalar_one()
            )

    def summary(self, window_seconds: int = 3600, scoped: bool = False) -> dict[str, Any]:
        now = self.clock.now_ms()
        wh = webhooks.c.source_id == source_id.get() if scoped else true()
        att = _attempt_of_source() if scoped else true()
        ig = ignored.c.source_id == source_id.get() if scoped else true()
        window_start = now - window_seconds * 1000
        with self.db.read() as conn:
            by_status = {s: 0 for s in (PENDING, DELIVERED, EXPIRED, CANCELLED)}
            # Com uma aplicação só, o filtro não muda a conta e impede o uso só do índice. No
            # SQLite as duas consultas leem o mesmo instantâneo do banco.
            alone = scoped and self.db.is_sqlite and self.repo.only_source(conn)
            for status, count in conn.execute(
                select(webhooks.c.status, func.count())
                .where(true() if alone else wh)
                .group_by(webhooks.c.status)
            ):
                by_status[status] = count

            flying = (webhooks.c.lease_token.is_not(None)) & (webhooks.c.lease_expires_at > now)
            due = (webhooks.c.next_attempt_at <= now) & ~flying
            p = (
                conn.execute(
                    select(
                        func.sum(case((due, 1), else_=0)).label("due"),
                        func.sum(case((flying, 1), else_=0)).label("in_flight"),
                        func.sum(
                            case(
                                (
                                    (webhooks.c.attempts > 0) & webhooks.c.paused_left_ms.is_(None),
                                    1,
                                ),
                                else_=0,
                            )
                        ).label("failing"),
                        func.min(case((due, webhooks.c.next_attempt_at), else_=None)).label(
                            "oldest_due"
                        ),
                        func.count(webhooks.c.paused_left_ms).label("paused"),
                        func.min(
                            case(
                                (
                                    webhooks.c.paused_left_ms.is_(None),
                                    webhooks.c.revision_created_at,
                                ),
                                else_=None,
                            )
                        ).label("oldest_pending"),
                        func.sum(
                            case(
                                (
                                    webhooks.c.expires_at
                                    <= now + self.settings.alert_expiring_within_seconds * 1000,
                                    1,
                                ),
                                else_=0,
                            )
                        ).label("expiring_soon"),
                        func.max(webhooks.c.attempts).label("max_attempts"),
                    ).where(wh, webhooks.c.status == PENDING)
                )
                .mappings()
                .one()
            )
            a = (
                conn.execute(
                    select(
                        func.count().label("total"),
                        func.sum(attempts.c.success).label("success"),
                        func.sum(case((attempts.c.outcome == "superseded", 1), else_=0)).label(
                            "superseded"
                        ),
                    ).where(att, attempts.c.started_at >= window_start)
                )
                .mappings()
                .one()
            )
            durations = sorted(
                float(d)
                for (d,) in conn.execute(
                    select(attempts.c.duration_ms)
                    .where(att, attempts.c.started_at >= window_start)
                    # started_at (e não id): o banco usa ix_attempts_started para o filtro e a
                    # ordem; por id, varria a tabela inteira de trás para frente.
                    .order_by(attempts.c.started_at.desc())
                    .limit(20_000)
                )
            )
            lags = sorted(
                (f - c) / 1000
                for f, c in conn.execute(
                    select(webhooks.c.finished_at, webhooks.c.revision_created_at)
                    .where(
                        wh, webhooks.c.status == DELIVERED, webhooks.c.finished_at >= window_start
                    )
                    .order_by(webhooks.c.finished_at.desc())
                    .limit(20_000)
                )
            )
            finished: dict[str, int] = dict(
                conn.execute(
                    select(webhooks.c.status, func.count())
                    .where(
                        wh,
                        webhooks.c.finished_at >= window_start,
                        webhooks.c.status.in_([DELIVERED, EXPIRED, CANCELLED]),
                    )
                    .group_by(webhooks.c.status)
                ).all()
            )
            # ``+ 0`` no SQLite: a data decide o que ler, não o índice da aplicação (D-83).
            created_by: Any = (
                webhooks.c.source_id + 0 if self.db.is_sqlite else webhooks.c.source_id
            )
            created_window = conn.execute(
                select(func.count()).where(
                    created_by == source_id.get() if scoped else true(),
                    webhooks.c.revision_created_at >= window_start,
                )
            ).scalar_one()
            day_ago = now - 86_400_000
            # O roteiro de adequação manda itens inválidos de propósito sob o user_id de teste.
            invalid_scope = (
                or_(
                    ignored.c.source_id != 1,
                    ignored.c.user_id.is_(None),
                    ignored.c.user_id != self.settings.test_user_id,
                )
                if self.settings.alerts_ignore_test_user
                else true()
            )
            ign = (
                conn.execute(
                    select(
                        func.sum(case((ignored.c.status == "ignored", 1), else_=0)).label(
                            "awaiting_review"
                        ),
                        func.sum(case((ignored.c.last_seen_at >= window_start, 1), else_=0)).label(
                            "window"
                        ),
                        func.sum(
                            case(
                                (
                                    (ignored.c.status == "ignored")
                                    & ignored.c.reason.in_(("spool_conflict", "spool_stale"))
                                    & (ignored.c.last_seen_at >= day_ago),
                                    1,
                                ),
                                else_=0,
                            )
                        ).label("spool_last_24h"),
                        func.sum(
                            case(
                                (
                                    (ignored.c.status == "ignored")
                                    & (ignored.c.reason == "invalid")
                                    & (ignored.c.last_seen_at >= day_ago)
                                    & invalid_scope,
                                    1,
                                ),
                                else_=0,
                            )
                        ).label("invalid_last_24h"),
                    ).where(ig)
                )
                .mappings()
                .one()
            )
            ignored_by_reason: dict[str, int] = dict(
                conn.execute(
                    select(ignored.c.reason, func.count())
                    .where(ig, ignored.c.status == "ignored")
                    .group_by(ignored.c.reason)
                ).all()
            )
            worker_rows = (
                conn.execute(select(workers).order_by(workers.c.heartbeat_at.desc()))
                .mappings()
                .all()
            )

        total_attempts = int(a["total"] or 0)
        success = int(a["success"] or 0)
        stale_ms = self.settings.alert_worker_stale_seconds * 1000
        return {
            "now": now,
            "window_seconds": window_seconds,
            "backend": self.db.dialect,
            "by_status": by_status,
            "pending": {
                "total": by_status[PENDING],
                "due": int(p["due"] or 0),
                "in_flight": int(p["in_flight"] or 0),
                "retrying": int(p["failing"] or 0),
                # Destino pausado (D-82): espera a retomada, fora das outras contas.
                "paused": int(p["paused"] or 0),
                "scheduled": by_status[PENDING]
                - int(p["due"] or 0)
                - int(p["in_flight"] or 0)
                - int(p["paused"] or 0),
                "expiring_soon": int(p["expiring_soon"] or 0),
                "oldest_age_seconds": (now - p["oldest_pending"]) / 1000
                if p["oldest_pending"]
                else None,
                "oldest_due_lag_seconds": (now - p["oldest_due"]) / 1000
                if p["oldest_due"]
                else None,
                "max_attempts": int(p["max_attempts"] or 0),
            },
            "window": {
                "revisions_created": int(created_window),
                "delivered": int(finished.get(DELIVERED, 0)),
                "expired": int(finished.get(EXPIRED, 0)),
                "cancelled": int(finished.get(CANCELLED, 0)),
                "attempts": total_attempts,
                "attempts_success": success,
                "attempts_failed": total_attempts - success,
                "attempts_superseded": int(a["superseded"] or 0),
                "failure_rate": (total_attempts - success) / total_attempts
                if total_attempts
                else None,
                "attempt_duration_ms": {
                    "p50": _percentile(durations, 0.5),
                    "p95": _percentile(durations, 0.95),
                    "p99": _percentile(durations, 0.99),
                },
                "delivery_lag_seconds": {
                    "p50": _percentile(lags, 0.5),
                    "p95": _percentile(lags, 0.95),
                    "p99": _percentile(lags, 0.99),
                },
            },
            "ignored": {
                "awaiting_review": int(ign["awaiting_review"] or 0),
                "in_window": int(ign["window"] or 0),
                "spool_last_24h": int(ign["spool_last_24h"] or 0),
                "invalid_last_24h": int(ign["invalid_last_24h"] or 0),
                "by_reason": {k: int(v) for k, v in ignored_by_reason.items()},
            },
            "retention_seconds": {
                "delivered": self.settings.retention_delivered_seconds,
                "failed": self.settings.retention_failed_seconds,
                "ignored": self.settings.retention_ignored_seconds,
                "audit": self.settings.audit_retention_seconds,
            },
            "workers": [
                {
                    "id": w["id"],
                    "hostname": w["hostname"],
                    "mode": w["mode"],
                    "version": w["version"],
                    "in_flight": w["in_flight"],
                    "heartbeat_age_seconds": (now - w["heartbeat_at"]) / 1000,
                    "alive": now - w["heartbeat_at"] <= stale_ms,
                }
                for w in worker_rows
            ],
            "db_size_bytes": self.db_size_bytes(),
        }

    def groups(
        self,
        by: str,
        f: Filters,
        limit: int = 50,
        sort: str = "pending",
        only_problems: bool = False,
        scoped: bool = True,
    ) -> dict[str, Any]:
        """Agrupa por ``host``, ``event``, ``status``, ``situation``, ``user_id``,
        ``status_code`` (último HTTP), ``finish_reason``, ``error_class`` (classe do último
        erro, D-74) ou ``label:<nome>``."""
        now = self.clock.now_ms()
        # Sem filtro, a conta lê a tabela inteira de qualquer jeito. O SQLite preferia ir pelo
        # índice da aplicação, ou do grupo, e buscava linha a linha: o dobro do tempo (D-84).
        everything = False
        if scoped and f.is_empty() and self.db.is_sqlite:
            with self.db.read() as conn:
                everything = self.repo.only_source(conn)
        conds = [] if everything else self.repo.filter_conditions(f, scoped=scoped)
        source: Any = webhooks
        dim: Any
        if by == "host":
            dim = webhooks.c.url_host
        elif by == "event":
            dim = webhooks.c.event
        elif by == "status":
            dim = webhooks.c.status
        elif by == "situation":
            dim = situation_expr()
        elif by == "user_id":
            dim = webhooks.c.user_id
        elif by == "status_code":
            dim = webhooks.c.last_status_code
        elif by == "finish_reason":
            dim = webhooks.c.finish_reason
        elif by == "error_class":
            dim = error_class_expr(webhooks.c.last_status_code, webhooks.c.last_error)
        elif by.startswith("label:") and len(by) > 6:
            name = by[6:]
            source = webhooks.join(
                labels, (labels.c.webhook_id == webhooks.c.id) & (labels.c.name == name)
            )
            dim = labels.c.value
        else:
            raise ValueError(
                "by deve ser host, event, status, situation, user_id, status_code, "
                "finish_reason, error_class ou label:<nome>"
            )
        if sort not in GROUP_SORTS:
            raise ValueError(f"sort deve ser um de {', '.join(GROUP_SORTS)}")

        if everything and not by.startswith("label:"):
            dim = func.coalesce(dim, None)  # a expressão tira o índice do grupo do plano

        # Subconsulta com a dimensão já calculada: o GROUP BY usa só a coluna resultante (o
        # PostgreSQL recusa agrupar por uma expressão com parâmetros repetidos).
        base = (
            select(
                webhooks.c.status,
                webhooks.c.attempts,
                webhooks.c.revision_created_at,
                webhooks.c.finished_at,
                webhooks.c.last_error,
                webhooks.c.paused_left_ms,
                dim.label("g"),
            )
            .select_from(source)
            .where(*conds)
            .subquery()
        )
        t = base.c
        pending = t.status == PENDING
        stuck_ms = now - self.settings.alert_stuck_pending_seconds * 1000
        cols = {
            "total": func.count(),
            "pending": func.sum(case((pending, 1), else_=0)),
            "delivered": func.sum(case((t.status == DELIVERED, 1), else_=0)),
            "expired": func.sum(case((t.status == EXPIRED, 1), else_=0)),
            "cancelled": func.sum(case((t.status == CANCELLED, 1), else_=0)),
            "failing": func.sum(
                case((pending & (t.attempts > 0) & t.paused_left_ms.is_(None), 1), else_=0)
            ),
            "stuck": func.sum(
                case(
                    (
                        pending & t.paused_left_ms.is_(None) & (t.revision_created_at <= stuck_ms),
                        1,
                    ),
                    else_=0,
                )
            ),
            "max_attempts": func.max(case((pending, t.attempts), else_=0)),
            "oldest_pending": func.min(case((pending, t.revision_created_at), else_=None)),
            "last_error": func.max(case((pending, t.last_error), else_=None)),
            "avg_lag": func.avg(
                case((t.status == DELIVERED, t.finished_at - t.revision_created_at), else_=None)
            ),
        }
        sort_expr = {
            "pending": cols["pending"],
            "failing": cols["failing"],
            "expired": cols["expired"],
            "total": cols["total"],
            "delivered": cols["delivered"],
            "oldest_pending_age": func.coalesce(cols["oldest_pending"], now),
        }[sort]
        order = sort_expr.asc() if sort == "oldest_pending_age" else sort_expr.desc()
        stmt = select(t.g.label("group"), *[c.label(n) for n, c in cols.items()]).group_by(t.g)
        if only_problems:
            stmt = stmt.having((cols["failing"] > 0) | (cols["expired"] > 0) | (cols["stuck"] > 0))
        stmt = stmt.order_by(order, t.g).limit(limit)

        with self.db.read() as conn:
            rows = conn.execute(stmt).mappings().all()
            host_attempts: dict[str, dict[str, Any]] = {}
            if by == "host" and rows:
                window_start = now - self.settings.alert_failure_window_seconds * 1000
                hosts = [r["group"] for r in rows]
                for host, total, ok, last_ok in conn.execute(
                    select(
                        attempts.c.url_host,
                        func.count(),
                        func.sum(attempts.c.success),
                        func.max(
                            case((attempts.c.success == 1, attempts.c.started_at), else_=None)
                        ),
                    )
                    .where(
                        _attempt_of_source() if scoped else true(),
                        attempts.c.url_host.in_(hosts),
                        attempts.c.started_at >= window_start,
                    )
                    .group_by(attempts.c.url_host)
                ):
                    host_attempts[host] = {
                        "attempts": int(total),
                        "failures": int(total) - int(ok or 0),
                        "last_success_at": last_ok,
                    }

        items = []
        for r in rows:
            item: dict[str, Any] = {
                "group": r["group"],
                "total": int(r["total"] or 0),
                "pending": int(r["pending"] or 0),
                "delivered": int(r["delivered"] or 0),
                "expired": int(r["expired"] or 0),
                "cancelled": int(r["cancelled"] or 0),
                "failing": int(r["failing"] or 0),
                "stuck": int(r["stuck"] or 0),
                "max_attempts": int(r["max_attempts"] or 0),
                "oldest_pending_age_seconds": (now - r["oldest_pending"]) / 1000
                if r["oldest_pending"]
                else None,
                "sample_error": r["last_error"],
                "avg_delivery_lag_seconds": round(float(r["avg_lag"]) / 1000, 3)
                if r["avg_lag"] is not None
                else None,
            }
            item["problem"] = bool(item["failing"] or item["expired"] or item["stuck"])
            if by == "host":
                item["recent"] = host_attempts.get(
                    r["group"], {"attempts": 0, "failures": 0, "last_success_at": None}
                )
            items.append(item)
        return {"by": by, "sort": sort, "items": items}

    # ------------------------------------------------------------ Relatório de falhas
    def failures_report(
        self,
        since: int,
        until: int | None = None,
        user_id: str | None = None,
        kinds: list[str] | None = None,
        limit: int = 1_000,
        include_payload: bool = False,
        tz_offset_minutes: int = -180,
    ) -> dict[str, Any]:
        """Falhas do período agrupadas por ``user_id`` (para avisar cada cliente).

        Cada grupo traz ``summary_text``: um texto pronto em português, com horários no fuso
        ``tz_offset_minutes`` (padrão -180, Brasília), para colar no e-mail ao cliente.

        ``expired``: o destino não confirmou dentro do prazo. ``aborted``/``exported``: ações
        administrativas. ``ignored``: pedidos não aplicados (ex.: chave fechada por estado
        terminal), exceto os já liberados.
        """
        kinds = kinds or ["expired", "ignored"]
        until = until if until is not None else self.clock.now_ms() + 1
        items: list[dict[str, Any]] = []
        with self.db.read() as conn:
            wh_kinds = [k for k in kinds if k != "ignored"]
            if wh_kinds:
                kind_conds = []
                if "expired" in wh_kinds:
                    kind_conds.append(webhooks.c.status == EXPIRED)
                reasons = [k for k in wh_kinds if k in ("aborted", "exported")]
                if reasons:
                    kind_conds.append(
                        (webhooks.c.status == CANCELLED) & webhooks.c.finish_reason.in_(reasons)
                    )
                conds = [
                    webhooks.c.source_id == source_id.get(),
                    or_(*kind_conds),
                    webhooks.c.finished_at >= since,
                    webhooks.c.finished_at < until,
                ]
                if user_id is not None:
                    conds.append(webhooks.c.user_id == user_id)
                cols = [
                    webhooks.c.key,
                    webhooks.c.user_id,
                    webhooks.c.status,
                    webhooks.c.finish_reason,
                    webhooks.c.url,
                    webhooks.c.event,
                    webhooks.c.revision,
                    webhooks.c.source_version,
                    webhooks.c.attempts,
                    webhooks.c.last_status_code,
                    webhooks.c.last_error,
                    webhooks.c.finished_at,
                ]
                if include_payload:
                    cols.append(webhooks.c.payload)
                for r in conn.execute(
                    select(*cols)
                    .where(*conds)
                    .order_by(webhooks.c.finished_at.desc())
                    .limit(limit + 1)
                ).mappings():
                    item = {
                        "kind": "expired" if r["status"] == EXPIRED else r["finish_reason"],
                        "key": r["key"],
                        "user_id": r["user_id"],
                        "url": r["url"],
                        "event": r["event"],
                        "revision": r["revision"],
                        "source_version": r["source_version"],
                        "attempts": r["attempts"],
                        "last_status_code": r["last_status_code"],
                        "detail": r["last_error"]
                        if r["status"] == EXPIRED
                        else f"{r['finish_reason']} pelo painel/API",
                        "at": r["finished_at"],
                        "error_class": error_class(r["last_status_code"], r["last_error"])
                        if r["status"] == EXPIRED
                        else None,
                    }
                    if include_payload:
                        item["payload"] = json.loads(r["payload"]) if r["payload"] else None
                    items.append(item)
            if "ignored" in kinds:
                conds = [
                    ignored.c.source_id == source_id.get(),
                    ignored.c.status != "released",
                    ignored.c.last_seen_at >= since,
                    ignored.c.last_seen_at < until,
                ]
                if user_id is not None:
                    conds.append(ignored.c.user_id == user_id)
                for r in conn.execute(
                    select(ignored)
                    .where(*conds)
                    .order_by(ignored.c.last_seen_at.desc())
                    .limit(limit + 1)
                ).mappings():
                    item = {
                        "kind": "ignored",
                        "id": r["id"],
                        "key": r["key"],
                        "user_id": r["user_id"],
                        "url": r["url"],
                        "event": r["event"],
                        "source_version": r["source_version"],
                        "reason": r["reason"],
                        "detail": r["detail"],
                        "repeat_count": r["repeat_count"],
                        "review_status": r["status"],
                        "at": r["last_seen_at"],
                    }
                    if include_payload:
                        item["payload"] = json.loads(r["payload"])
                    items.append(item)
        items.sort(key=lambda x: x["at"], reverse=True)
        truncated = len(items) > limit
        items = items[:limit]
        users: dict[str | None, dict[str, Any]] = {}
        for item in items:
            group = users.setdefault(
                item["user_id"],
                {"user_id": item["user_id"], "total": 0, "counts": {}, "items": []},
            )
            group["total"] += 1
            group["counts"][item["kind"]] = group["counts"].get(item["kind"], 0) + 1
            group["items"].append(item)
        for group in users.values():
            group["summary_text"] = summary_text(group, since, until, tz_offset_minutes)
        return {
            "since": since,
            "until": until,
            "kinds": kinds,
            "tz_offset_minutes": tz_offset_minutes,
            "total": len(items),
            "truncated": truncated,
            "users": sorted(users.values(), key=lambda g: (-g["total"], str(g["user_id"]))),
        }
