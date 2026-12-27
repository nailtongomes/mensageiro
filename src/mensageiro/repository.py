"""Regras da fila: sobrescrita por chave, reserva, confirmação atômica, retry, replay, secrets.

Toda alteração de estado de entrega compara ``(id, revision, message_id, lease_token)``;
assim o resultado de um envio antigo nunca altera o estado atual. Replay e cancelamento limpam o
``lease_token``. Uma nova revisão com entrega ordenada (D-47, padrão) **mantém** a reserva do
envio em voo: a chave só volta a ser reservada quando o resultado dele for gravado (que solta a
reserva sem tocar na revisão nova) ou quando a reserva expirar.
"""

from __future__ import annotations

import builtins
import hashlib
import json
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from itertools import batched
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import (
    Connection,
    Select,
    and_,
    bindparam,
    case,
    delete,
    exists,
    func,
    insert,
    literal_column,
    not_,
    or_,
    select,
    union_all,
    update,
)
from sqlalchemy.exc import IntegrityError

from .clock import Clock
from .config import Settings
from .crypto import SecretBox, generate_secret, new_message_id, new_token
from .db import Database
from .destination_rules import NO_RULES, Rules, load_rules
from .errorclass import error_class
from .explain import explain
from .hashing import content_hash, encode_payload, normalize_url, url_host
from .headers import delivery_headers
from .policy import DeliveryOverrides, Policy, backoff_seconds, resolve
from .schema import attempts, audit_log, ignored, labels, revisions, sources, webhooks, workers
from .scope import source_id
from .sensitive import dumps_values, merge, split

log = logging.getLogger(__name__)

PENDING = "pending"
DELIVERED = "delivered"
EXPIRED = "expired"
CANCELLED = "cancelled"
STATUSES = (PENDING, DELIVERED, EXPIRED, CANCELLED)

# Situação: status + motivo, para agrupar e filtrar o que importa olhar.
SITUATIONS = (
    "pending",
    "retrying",
    "paused",
    "delivered",
    "expired",
    "expired:ttl",
    "expired:max_attempts",
    "expired:gone",
    "expired:undecryptable",
    "cancelled",
    "aborted",
    "exported",
)

# Revisão que o worker não consegue montar: o secret ou os campos protegidos não decifram com
# MENSAGEIRO_ENCRYPTION_KEYS (chave removida ou trocada). Vira expired na hora, sem tentativa,
# para não travar a reserva das outras; o /retry reabre depois de restaurar a chave.
UNDECRYPTABLE = "undecryptable"
UNDECRYPTABLE_ERROR = (
    "secret ou campos protegidos não decifram com MENSAGEIRO_ENCRYPTION_KEYS (chave removida ou "
    "trocada?). Nada foi enviado. Restaure a chave antiga (pode ficar depois da atual) e use "
    "/retry."
)

# Motivos de um pedido ignorado.
IGNORED_TERMINAL = "terminal"  # a chave já recebeu um estado terminal
IGNORED_SPOOL_CONFLICT = "spool_conflict"  # source_version antiga, detectada na consolidação
IGNORED_SPOOL_STALE = "spool_stale"  # sem source_version e mais antigo que a revisão atual
# Item inválido recebido pela rota de ingestão (D-49): registrado para revisão, nunca liberável.
IGNORED_INVALID = "invalid"
IGNORED_REASONS = (IGNORED_TERMINAL, IGNORED_SPOOL_CONFLICT, IGNORED_SPOOL_STALE, IGNORED_INVALID)
IGNORED_STATUSES = ("ignored", "released", "dismissed")


class ServiceError(Exception):
    status_code = 400
    code = "bad_request"

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.details = details


class Unavailable(ServiceError):
    status_code = 503
    code = "unavailable"


class NotFound(ServiceError):
    status_code = 404
    code = "not_found"


class Conflict(ServiceError):
    status_code = 409
    code = "conflict"


@dataclass
class PutRequest:
    key: str
    url: str
    payload: dict[str, Any]
    source_version: int | None = None
    event: str | None = None
    labels: dict[str, str] | None = None
    delivery: DeliveryOverrides | None = None
    secret: str | None = None
    user_id: str | None = None
    # Estado terminal da origem: depois de aceito, a chave ignora PUTs com conteúdo diferente.
    terminal: bool = False
    # Quando veio do spool: instante em que o serviço recebeu o pedido original.
    received_at: int | None = None
    # Liberação manual de um ignorado: passa por cima do fechamento terminal e do source_version.
    force: bool = False
    # Caminhos do payload guardados cifrados e mascarados nas leituras (D-36). None: mantém os
    # que a chave já tem.
    sensitive_paths: list[str] | None = None
    # Mesma source_version com conteúdo diferente (D-46): "reject" (409) ou "replace" (vence o
    # último a chegar). None: usa VERSION_TIE.
    on_version_tie: str | None = None
    source_id: int = 1
    publication: bool = False


@dataclass
class PutResult:
    key: str
    revision: int
    status: str
    changed: bool
    created: bool
    source_version: int | None
    message_id: str
    # Pedido não aplicado e registrado em ignored_requests (motivo em ``reason``).
    ignored: bool = False
    reason: str | None = None
    ignored_id: int | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class Claim:
    id: int
    key: str
    revision: int
    message_id: str
    lease_token: str
    url: str
    url_host: str
    body: bytes
    secrets: list[str]
    attempts: int
    policy: Policy
    source_version: int | None
    replay_of_revision: int | None
    expires_at: int | None
    event: str | None
    lease_expires_at: int = 0
    # Cabeçalhos adicionais cadastrados para o destino (D-82).
    extra_headers: dict[str, str] = field(default_factory=dict)


@dataclass
class InvalidItem:
    """Item recusado pela validação na rota de ingestão (D-49), já sem valores sensíveis."""

    key: str
    user_id: str | None
    url: str
    event: str | None
    payload: str  # JSON (mascarado) ou um marcador quando não dá para guardar
    detail: str
    material: str  # base do content_hash: repetições do mesmo item só incrementam o contador


@dataclass
class AttemptResult:
    started_at: int
    duration_ms: int
    status_code: int | None
    success: bool
    error: str | None = None
    response_excerpt: str | None = None
    # Retry-After de um 429/503, em segundos: só alonga o recuo do destino (D-72), não é gravado.
    retry_after: float | None = None


@dataclass
class Filters:
    status: list[str] = field(default_factory=list)
    event: str | None = None
    host: str | None = None
    key_prefix: str | None = None
    labels: dict[str, str] = field(default_factory=dict)
    min_attempts: int | None = None
    in_flight: bool | None = None
    has_error: bool | None = None
    overdue_seconds: int | None = None
    created_after: int | None = None
    created_before: int | None = None
    updated_after: int | None = None
    updated_before: int | None = None
    user_id: str | None = None
    url_prefix: str | None = None
    situation: list[str] = field(default_factory=list)
    terminal: bool | None = None
    finished_after: int | None = None
    finished_before: int | None = None
    status_code: list[int] = field(default_factory=list)
    paused: bool | None = None
    # Interno (alertas): tira um user_id das contas, ex.: o de teste (D-45).
    exclude_user_id: str | None = None

    def is_empty(self) -> bool:
        return self == Filters()


@dataclass
class BulkResult:
    """Ação em lote (D-84): quantas mudaram e o que ficou para a próxima chamada."""

    done: int = 0
    total: int = 0  # só no dry_run: todas as que casam, sem o limite
    paused: int = 0  # pendentes de destino pausado, que o lote não antecipa
    remaining: int = 0
    next_cursor: str | None = None


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# Ritmo das entregas antecipadas quando um destino volta (D-86), por destino.
RECOVERY_PER_SECOND = 10
# Fila grande: sobe o ritmo para tudo voltar neste prazo. Quem limita os envios de fato é
# PER_HOST_CONCURRENCY.
RECOVERY_WINDOW_SECONDS = 600
# Fila de um destino fora do ar acima disto é espalhada no tempo, em vez de reagendada inteira a
# cada falha (D-87).
SPREAD_ABOVE = 500
# Linhas por transação ao reagendar a fila de um destino: o lock de escrita não fica preso.
RESCHEDULE_BATCH = 5_000
# Vencidas dos destinos pulados a partir das quais a reserva procura destino por destino.
CROWDED_ABOVE = 200
# O texto, e não um parâmetro: só assim o banco sabe que pode usar o índice parcial.
_QUEUED: Any = literal_column("'pending'")


# Pendentes que esperam pelo destino: nunca tentadas, ou a última falha foi do servidor dele.
_HOST_FAILED = or_(
    webhooks.c.attempts == 0,
    webhooks.c.last_status_code.is_(None),
    webhooks.c.last_status_code >= 500,
    webhooks.c.last_status_code == 429,
)


def situation_of(
    status: str, attempts_: int, finish_reason: str | None, paused: bool = False
) -> str:
    if status == PENDING:
        if paused:
            return "paused"
        return "retrying" if attempts_ else "pending"
    if status == EXPIRED:
        return f"expired:{finish_reason or 'ttl'}"
    if status == CANCELLED and finish_reason in ("aborted", "exported"):
        return finish_reason
    return status


def situation_expr() -> Any:
    """Mesma regra de ``situation_of`` em SQL (para agrupar). Literais inline: o PostgreSQL
    exige que a expressão do GROUP BY seja textualmente igual à do SELECT."""
    return case(
        (
            and_(webhooks.c.status == PENDING, webhooks.c.paused_left_ms.is_not(None)),
            literal_column("'paused'"),
        ),
        (and_(webhooks.c.status == PENDING, webhooks.c.attempts > 0), literal_column("'retrying'")),
        (webhooks.c.status == PENDING, literal_column("'pending'")),
        (
            webhooks.c.status == EXPIRED,
            literal_column("'expired:'")
            + func.coalesce(webhooks.c.finish_reason, literal_column("'ttl'")),
        ),
        (
            and_(
                webhooks.c.status == CANCELLED,
                webhooks.c.finish_reason.in_(("aborted", "exported")),
            ),
            webhooks.c.finish_reason,
        ),
        else_=webhooks.c.status,
    )


def _situation_condition(name: str) -> Any:
    pending = and_(webhooks.c.status == PENDING, webhooks.c.paused_left_ms.is_(None))
    if name == "paused":
        return and_(webhooks.c.status == PENDING, webhooks.c.paused_left_ms.is_not(None))
    if name == "pending":
        return and_(pending, webhooks.c.attempts == 0)
    if name == "retrying":
        return and_(pending, webhooks.c.attempts > 0)
    if name == "expired":
        return webhooks.c.status == EXPIRED
    if name.startswith("expired:"):
        return and_(webhooks.c.status == EXPIRED, webhooks.c.finish_reason == name[8:])
    if name in ("aborted", "exported"):
        return and_(webhooks.c.status == CANCELLED, webhooks.c.finish_reason == name)
    if name == "cancelled":
        return and_(
            webhooks.c.status == CANCELLED,
            or_(
                webhooks.c.finish_reason.is_(None),
                webhooks.c.finish_reason.not_in(("aborted", "exported")),
            ),
        )
    return webhooks.c.status == name


# Statements pré-montados para os caminhos quentes: o SQLAlchemy calcula a chave de cache
# uma vez por objeto, então reutilizá-los corta boa parte do custo por requisição.
_SELECT_BY_KEY = (
    select(webhooks)
    .where(webhooks.c.source_id == bindparam("p_source"), webhooks.c.key == bindparam("p_key"))
    .with_for_update()
)
_MARK_ACTIVITY = (
    update(sources)
    .where(
        sources.c.id == bindparam("p_source"),
        sources.c.max_silence_minutes > 0,
        or_(
            sources.c.last_publication_at.is_(None),
            sources.c.last_publication_at < bindparam("p_at"),
        ),
    )
    .values(last_publication_at=bindparam("p_at"))
)
_INSERT_WEBHOOK = insert(webhooks).returning(webhooks.c.id)
_INSERT_REVISION = insert(revisions)
_INSERT_LABEL = insert(labels)
_INSERT_ATTEMPT = insert(attempts)
_DELETE_LABELS = delete(labels).where(labels.c.webhook_id == bindparam("p_id"))
_SET_OUTCOME = (
    update(revisions)
    .where(
        revisions.c.webhook_id == bindparam("p_id"),
        revisions.c.message_id == bindparam("p_msg"),
        revisions.c.outcome.is_(None),
    )
    .values(outcome=bindparam("p_outcome"))
)
_NEW_REVISION_COLUMNS = (
    "status",
    "revision",
    "source_version",
    "content_hash",
    "url",
    "url_host",
    "payload",
    "sensitive_enc",
    "sensitive_paths",
    "policy",
    "message_id",
    "replay_of_revision",
    "attempts",
    "next_attempt_at",
    "expires_at",
    "lease_token",
    "lease_expires_at",
    "last_attempt_at",
    "last_status_code",
    "last_error",
    "revision_created_at",
    "updated_at",
    "finished_at",
    "finish_reason",
    "compacted",
    "event",
    "secret_enc",
    "user_id",
    "terminal",
    "paused_left_ms",
)
_UPDATE_NEW_REVISION = (
    update(webhooks)
    .where(webhooks.c.id == bindparam("p_id"))
    .values({c: bindparam(f"v_{c}") for c in _NEW_REVISION_COLUMNS})
)
_RELEASE_LEASE = (
    update(webhooks)
    .where(webhooks.c.id == bindparam("r_id"), webhooks.c.lease_token == bindparam("r_token"))
    .values(lease_token=None, lease_expires_at=None)
)
_CLAIM_LEASE = (
    update(webhooks)
    .where(webhooks.c.id == bindparam("b_id"))
    .values(lease_token=bindparam("b_token"), lease_expires_at=bindparam("b_lease"))
)


PUBLIC_COLUMNS = [
    c
    for c in webhooks.c
    if c.name
    not in {
        "secret_enc",
        "secret_prev_enc",
        "lease_token",
        "payload",
        "policy",
        "content_hash",
        "sensitive_enc",
        "paused_left_ms",
    }
]


class Repository:
    def __init__(self, db: Database, settings: Settings, box: SecretBox, clock: Clock) -> None:
        self.db = db
        self.settings = settings
        self.box = box
        self.clock = clock
        # Chamado a cada ação auditada (ação, itens afetados): alimenta as métricas.
        self.on_audit: Callable[[str, int], None] | None = None

    # ------------------------------------------------------------------ campos protegidos
    def _protect(
        self, payload: dict[str, Any], paths: list[str] | None
    ) -> tuple[str, str | None, str | None]:
        """(payload mascarado em JSON, valores reais cifrados, lista de caminhos em JSON)."""
        masked, values = split(payload, paths)
        return (
            encode_payload(masked),
            self.box.encrypt(dumps_values(values)) if values else None,
            json.dumps(paths) if paths else None,
        )

    def _reveal(self, payload: str, sensitive_enc: str | None) -> str:
        """Payload que o destino recebe: o guardado com os valores reais de volta."""
        if not sensitive_enc:
            return payload
        values = json.loads(self.box.decrypt(sensitive_enc))
        return encode_payload(merge(json.loads(payload), values))

    @staticmethod
    def _paths(req: PutRequest, row: Any) -> list[str] | None:
        if req.sensitive_paths is not None:
            return req.sensitive_paths
        if row is not None and row["sensitive_paths"]:
            return list(json.loads(row["sensitive_paths"]))
        return None

    # ------------------------------------------------------------------ PUT
    def put(self, req: PutRequest) -> PutResult:
        last_error: IntegrityError | None = None
        for _ in range(3):
            try:
                with self.db.write(bounded=True) as conn:
                    result = self._put(conn, req, self._rules(conn))
                    self._activity(conn, [req], [result])
                    return result
            except IntegrityError as exc:  # corrida de inserção da mesma chave nova
                last_error = exc
        assert last_error is not None
        raise last_error

    def _activity(
        self, conn: Connection, reqs: list[PutRequest], outcomes: list[PutResult | ServiceError]
    ) -> None:
        # Uma instrução pré-compilada por origem no lote. Repetições contam, sondas não.
        latest: dict[int, int] = {}
        now = self.clock.now_ms()
        for req, result in zip(reqs, outcomes, strict=True):
            if req.publication and isinstance(result, PutResult):
                at = now if req.received_at is None else req.received_at
                if at > latest.get(req.source_id, -1):
                    latest[req.source_id] = at
        for sid, at in sorted(latest.items()):
            conn.execute(_MARK_ACTIVITY, {"p_source": sid, "p_at": at})

    def put_many(self, reqs: list[PutRequest]) -> list[PutResult | ServiceError]:
        """Aplica vários PUTs numa transação (consolidação do spool), em ordem.

        Um conflito de regra (409/400) vale só para o item: ``_put`` valida antes de escrever.
        Se outro processo inserir a mesma chave nova ao mesmo tempo (IntegrityError), refaz
        item a item.
        """
        if not reqs:
            return []
        try:
            with self.db.write(bounded=True) as conn:
                out: list[PutResult | ServiceError] = []
                rules = self._rules(conn)
                for req in reqs:
                    try:
                        out.append(self._put(conn, req, rules))
                    except ServiceError as exc:
                        out.append(exc)
                self._activity(conn, reqs, out)
                return out
        except IntegrityError:
            results: list[PutResult | ServiceError] = []
            for req in reqs:
                try:
                    results.append(self.put(req))
                except ServiceError as exc:
                    results.append(exc)
            return results

    def _rules(self, conn: Connection) -> Rules:
        return load_rules(conn, self.clock.now_ms(), only_paused=True)

    @staticmethod
    def _queue(rules: Rules, source: int, url: str, ttl_seconds: int, now: int) -> dict[str, Any]:
        """Colunas de uma pendente que entra na fila agora. Com o destino pausado (D-82), ela já
        entra segurada: não conta como atrasada nem passa pela reserva."""
        ttl = ttl_seconds * 1000
        if rules.paused(source, url):
            return {"next_attempt_at": None, "expires_at": None, "paused_left_ms": ttl}
        return {"next_attempt_at": now, "expires_at": now + ttl, "paused_left_ms": None}

    def _put(self, conn: Connection, req: PutRequest, rules: Rules) -> PutResult:
        now = self.clock.now_ms()
        url = normalize_url(req.url)
        digest = content_hash(url, req.payload)
        policy_json = req.delivery.to_json() if req.delivery else None
        terminal = 1 if req.terminal else 0

        row = (
            conn.execute(_SELECT_BY_KEY, {"p_key": req.key, "p_source": req.source_id})
            .mappings()
            .first()
        )

        if row is None:
            policy = resolve(policy_json, self.settings)
            message_id = new_message_id()
            secret = req.secret or generate_secret()
            stored, sensitive_enc, sensitive_paths = self._protect(req.payload, req.sensitive_paths)
            webhook_id = conn.execute(
                _INSERT_WEBHOOK,
                {
                    "source_id": req.source_id,
                    "key": req.key,
                    "user_id": req.user_id,
                    "status": PENDING,
                    "revision": 1,
                    "source_version": req.source_version,
                    "content_hash": digest,
                    "url": url,
                    "url_host": url_host(url),
                    "payload": stored,
                    "sensitive_enc": sensitive_enc,
                    "sensitive_paths": sensitive_paths,
                    "event": req.event,
                    "policy": policy_json,
                    "message_id": message_id,
                    "secret_enc": self.box.encrypt(secret),
                    "attempts": 0,
                    **self._queue(rules, req.source_id, url, policy.ttl_seconds, now),
                    "revision_created_at": now,
                    "created_at": now,
                    "updated_at": now,
                    "compacted": 0,
                    "terminal": terminal,
                },
            ).scalar_one()
            if req.labels:
                conn.execute(
                    _INSERT_LABEL,
                    [
                        {"webhook_id": webhook_id, "name": k, "value": v}
                        for k, v in req.labels.items()
                    ],
                )
            self._add_revision(
                conn,
                webhook_id,
                1,
                req.source_version,
                digest,
                message_id,
                "revision",
                now,
                terminal,
            )
            return PutResult(req.key, 1, PENDING, True, True, req.source_version, message_id)

        current_sv = row["source_version"]
        same_content = row["content_hash"] == digest

        def ignore(reason: str, detail: str) -> PutResult:
            ignored_id = self._record_ignored(conn, req, row, url, digest, reason, detail, now)
            return PutResult(
                req.key,
                row["revision"],
                "ignored",
                False,
                False,
                current_sv,
                row["message_id"],
                ignored=True,
                reason=reason,
                ignored_id=ignored_id,
            )

        # Empate de versão (D-46): com "replace", mesma versão e conteúdo diferente vira nova
        # revisão (vence o último a chegar), em vez de 409.
        tie_replace = (req.on_version_tie or self.settings.version_tie) == "replace"
        tie = (
            not same_content
            and req.source_version is not None
            and req.source_version == current_sv
            and not req.force
        )
        # Complemento do estado terminal (D-39): o mesmo estado final, de novo terminal, com
        # source_version maior (ex.: "entregue" + recibo em PDF que chegou depois); com a
        # política de empate "replace", também com a mesma versão (D-46).
        complement = (
            bool(row["terminal"])
            and req.terminal
            and req.event is not None
            and req.event == row["event"]
            and req.source_version is not None
            and current_sv is not None
            and (req.source_version > current_sv or (tie and tie_replace))
        )
        if row["terminal"] and not same_content and not req.force and not complement:
            # A origem já sinalizou um estado final para esta chave: um reenvio atrasado de um
            # estado anterior (ex.: falha depois de entregue) não tem mais valor.
            return ignore(
                IGNORED_TERMINAL,
                f"chave fechada pela revisão terminal {row['revision']} ({row['status']})",
            )

        if current_sv is not None and not req.force:
            message = None
            if req.source_version is None:
                message = "esta chave usa source_version; envie a versão da origem"
            elif req.source_version < current_sv:
                message = "source_version menor que a atual"
            elif tie and not tie_replace:
                message = "mesma source_version com conteúdo diferente"
            if message is not None:
                if req.received_at is not None:
                    # Veio do spool: quem enviou já recebeu 202; registra em vez de perder.
                    return ignore(IGNORED_SPOOL_CONFLICT, f"{message} (atual: {current_sv})")
                raise Conflict(message, current_source_version=current_sv)

        if same_content:
            # Repetição: sem nova revisão e sem reenvio. Só avança a versão da origem se maior,
            # marca como terminal se a origem passou a sinalizar e atualiza o dono se mudou.
            sv = current_sv
            changes: dict[str, Any] = {}
            if req.source_version is not None and (sv is None or req.source_version > sv):
                changes["source_version"] = sv = req.source_version
            if terminal and not row["terminal"]:
                changes["terminal"] = 1
            if req.user_id is not None and req.user_id != row["user_id"]:
                changes["user_id"] = req.user_id
            if req.sensitive_paths is not None and row["payload"] is not None:
                # Mesmo conteúdo, outra lista de campos protegidos: só regrava a máscara.
                stored, sensitive_enc, sensitive_paths = self._protect(
                    req.payload, req.sensitive_paths
                )
                if stored != row["payload"] or sensitive_paths != row["sensitive_paths"]:
                    changes.update(
                        payload=stored,
                        sensitive_enc=sensitive_enc,
                        sensitive_paths=sensitive_paths,
                    )
            if changes:
                conn.execute(
                    update(webhooks)
                    .where(webhooks.c.id == row["id"])
                    .values(**changes, updated_at=now)
                )
            return PutResult(
                req.key,
                row["revision"],
                row["status"],
                False,
                False,
                sv,
                row["message_id"],
                warnings=self._secret_warning(req, row),
            )

        if (
            req.received_at is not None
            and req.source_version is None
            and row["revision_created_at"] > req.received_at
            and not req.force
        ):
            # Pedido do spool, sem source_version, mais antigo que a revisão atual: obsoleto.
            return ignore(
                IGNORED_SPOOL_STALE,
                "pedido do spool mais antigo que a revisão atual e sem source_version",
            )

        # Conteúdo novo: nova revisão, envio imediato, histórico operacional reiniciado.
        new_policy_json = policy_json if req.delivery is not None else row["policy"]
        policy = resolve(new_policy_json, self.settings)
        revision = row["revision"] + 1
        message_id = new_message_id()
        if req.source_version is None:
            new_sv = current_sv
        elif req.force and current_sv is not None:
            new_sv = max(req.source_version, current_sv)  # liberação manual nunca regride
        else:
            new_sv = req.source_version
        stored, sensitive_enc, sensitive_paths = self._protect(req.payload, self._paths(req, row))
        # Entrega ordenada (D-47): com um envio da revisão anterior em voo, a reserva continua
        # com ele; a revisão nova só é reservada depois do resultado (ou da expiração da reserva).
        # Vale também para chave cancelada, abortada ou exportada durante o envio (D-62).
        keep_lease = (
            policy.ordered
            and row["lease_token"] is not None
            and (row["lease_expires_at"] or 0) > now
        )
        values: dict[str, Any] = {
            "status": PENDING,
            "revision": revision,
            "source_version": new_sv,
            "content_hash": digest,
            "url": url,
            "url_host": url_host(url),
            "payload": stored,
            "sensitive_enc": sensitive_enc,
            "sensitive_paths": sensitive_paths,
            "policy": new_policy_json,
            "message_id": message_id,
            "replay_of_revision": None,
            "attempts": 0,
            # Com um envio em voo, quem segura a revisão nova é a reserva, depois do resultado.
            **self._queue(
                NO_RULES if keep_lease else rules, req.source_id, url, policy.ttl_seconds, now
            ),
            "lease_token": row["lease_token"] if keep_lease else None,
            "lease_expires_at": row["lease_expires_at"] if keep_lease else None,
            "last_attempt_at": None,
            "last_status_code": None,
            "last_error": None,
            "revision_created_at": now,
            "updated_at": now,
            "finished_at": None,
            "finish_reason": None,
            "compacted": 0,
            "terminal": terminal,
        }
        values["event"] = req.event if req.event is not None else row["event"]
        values["user_id"] = req.user_id if req.user_id is not None else row["user_id"]
        values["secret_enc"] = (
            self.box.encrypt(req.secret) if req.secret is not None else row["secret_enc"]
        )
        conn.execute(
            _UPDATE_NEW_REVISION, {"p_id": row["id"], **{f"v_{k}": v for k, v in values.items()}}
        )
        if row["status"] == PENDING:
            self._set_outcome(conn, row["id"], row["message_id"], "superseded")
        if req.labels is not None or row["compacted"]:
            self._replace_labels(conn, row["id"], req.labels or {})
        self._add_revision(
            conn,
            row["id"],
            revision,
            values["source_version"],
            digest,
            message_id,
            "revision",
            now,
            terminal,
        )
        if tie:
            # Empate resolvido pelo serviço: fica registrado (raro; a origem deve ter precisão).
            self._audit(
                conn,
                "origem",
                "version_tie",
                req.key,
                1,
                f"source_version {current_sv}: revisão {row['revision']} substituída pela "
                f"{revision} (vence o último a chegar)",
                now,
            )
        return PutResult(
            req.key, revision, PENDING, True, False, values["source_version"], message_id
        )

    def _record_ignored(
        self,
        conn: Connection,
        req: PutRequest,
        row: Any,
        url: str,
        digest: str,
        reason: str,
        detail: str,
        now: int,
    ) -> int:
        """Guarda o pedido ignorado; repetições do mesmo conteúdo só incrementam o contador."""
        stored, sensitive_enc, sensitive_paths = self._protect(req.payload, self._paths(req, row))
        existing = conn.execute(
            select(ignored.c.id).where(
                ignored.c.source_id == req.source_id,
                ignored.c.key == req.key,
                ignored.c.status == "ignored",
                ignored.c.content_hash == digest,
                ignored.c.reason == reason,
            )
        ).scalar()
        if existing is not None:
            conn.execute(
                update(ignored)
                .where(ignored.c.id == existing)
                .values(
                    repeat_count=ignored.c.repeat_count + 1,
                    last_seen_at=now,
                    detail=detail,
                    current_revision=row["revision"],
                )
            )
            return int(existing)
        return int(
            conn.execute(
                insert(ignored).returning(ignored.c.id),
                {
                    "source_id": req.source_id,
                    "key": req.key,
                    "user_id": req.user_id if req.user_id is not None else row["user_id"],
                    "reason": reason,
                    "detail": detail,
                    "status": "ignored",
                    "content_hash": digest,
                    "url": url,
                    "url_host": url_host(url),
                    "payload": stored,
                    "sensitive_enc": sensitive_enc,
                    "sensitive_paths": sensitive_paths,
                    "source_version": req.source_version,
                    "terminal": 1 if req.terminal else 0,
                    "event": req.event,
                    "labels": json.dumps(req.labels) if req.labels is not None else None,
                    "policy": req.delivery.to_json() if req.delivery else None,
                    "secret_enc": self.box.encrypt(req.secret) if req.secret else None,
                    "current_revision": row["revision"],
                    "repeat_count": 1,
                    "received_at": req.received_at or now,
                    "last_seen_at": now,
                },
            ).scalar_one()
        )

    def record_invalid(self, items: list[InvalidItem], actor: str) -> list[int]:
        """Registra itens inválidos da rota de ingestão como ignorados (``invalid``, D-49).

        Repetições do mesmo item só incrementam o contador. Uma linha de auditoria por chamada.
        """
        ids: list[int] = []
        with self.db.write() as conn:
            now = self.clock.now_ms()
            for item in items:
                digest = hashlib.sha256(item.material.encode()).hexdigest()
                existing = conn.execute(
                    select(ignored.c.id).where(
                        ignored.c.source_id == source_id.get(),
                        ignored.c.key == item.key,
                        ignored.c.status == "ignored",
                        ignored.c.content_hash == digest,
                        ignored.c.reason == IGNORED_INVALID,
                    )
                ).scalar()
                if existing is not None:
                    conn.execute(
                        update(ignored)
                        .where(ignored.c.id == existing)
                        .values(repeat_count=ignored.c.repeat_count + 1, last_seen_at=now)
                    )
                    ids.append(int(existing))
                    continue
                ids.append(
                    int(
                        conn.execute(
                            insert(ignored).returning(ignored.c.id),
                            {
                                "source_id": source_id.get(),
                                "key": item.key,
                                "user_id": item.user_id,
                                "reason": IGNORED_INVALID,
                                "detail": item.detail[:2000],
                                "status": "ignored",
                                "content_hash": digest,
                                "url": item.url,
                                "url_host": url_host(item.url)[:255],
                                "payload": item.payload,
                                "source_version": None,
                                "terminal": 0,
                                "event": item.event,
                                "repeat_count": 1,
                                "received_at": now,
                                "last_seen_at": now,
                            },
                        ).scalar_one()
                    )
                )
            keys = ", ".join(sorted({i.key for i in items}))
            self._audit(conn, actor, "ingest_invalid", keys[:2000], len(items), None, now)
        return ids

    def _replace_labels(self, conn: Connection, webhook_id: int, data: dict[str, str]) -> None:
        conn.execute(_DELETE_LABELS, {"p_id": webhook_id})
        if data:
            conn.execute(
                _INSERT_LABEL,
                [{"webhook_id": webhook_id, "name": k, "value": v} for k, v in data.items()],
            )

    def _add_revision(
        self,
        conn: Connection,
        webhook_id: int,
        revision: int,
        source_version: int | None,
        digest: str,
        message_id: str,
        kind: str,
        now: int,
        terminal: int = 0,
    ) -> None:
        conn.execute(
            _INSERT_REVISION,
            {
                "terminal": terminal,
                "webhook_id": webhook_id,
                "revision": revision,
                "source_version": source_version,
                "content_hash": digest,
                "message_id": message_id,
                "kind": kind,
                "created_at": now,
            },
        )
        keep = self.settings.max_revisions_kept_per_key
        # Só há o que podar quando o número de revisões (e replays) pode passar do limite.
        if revision > keep or kind == "replay":
            self._trim(conn, revisions, webhook_id, keep)

    def _trim(self, conn: Connection, table: Any, webhook_id: int, keep: int) -> None:
        """Mantém só os ``keep`` registros mais recentes da chave."""
        boundary = conn.execute(
            select(table.c.id)
            .where(table.c.webhook_id == webhook_id)
            .order_by(table.c.id.desc())
            .offset(keep)
            .limit(1)
        ).scalar()
        if boundary is not None:
            conn.execute(
                delete(table).where(table.c.webhook_id == webhook_id, table.c.id <= boundary)
            )

    def _set_outcome(
        self, conn: Connection, webhook_id: int, message_id: str, outcome: str
    ) -> None:
        conn.execute(_SET_OUTCOME, {"p_id": webhook_id, "p_msg": message_id, "p_outcome": outcome})

    # ---------------------------------------------------------------- Worker
    def claim(
        self,
        limit: int,
        exclude_hosts: set[str] | None = None,
        exclude_ids: set[int] | None = None,
    ) -> list[Claim]:
        """Reserva até ``limit`` entregas vencidas (FOR UPDATE SKIP LOCKED no PostgreSQL).

        ``exclude_ids``: entregas deste worker cujo resultado ainda espera gravação. Com a
        gravação em backoff a reserva pode expirar; reservar de novo reenviaria o que o destino
        já confirmou.

        Uma linha que não decifra (secret ou campos protegidos) não derruba o lote: ela vira
        ``expired`` com motivo ``undecryptable`` e as outras seguem.
        """
        if limit <= 0:
            return []
        with self.db.write(timed=True) as conn:
            now = self.clock.now_ms()
            conds = _due_conditions(now, exclude_hosts, exclude_ids)
            crowded = self._crowded(conn, now, exclude_hosts)
            claims: list[Claim] = []
            # Política resolvida uma vez por texto de sobrescrita nesta reserva: quase todas as
            # linhas usam o padrão ou umas poucas sobrescritas. Vale só para esta chamada; a
            # seguinte lê a configuração de novo.
            policies: dict[str | None, Policy] = {}
            # Linhas que não decifram saem do caminho (expired) e a busca continua, até
            # completar o lote: milhares delas não podem segurar as boas um lote por ciclo.
            for _ in range(10):
                left = limit - len(claims)
                found = None
                if crowded:
                    hosts = self._hosts_due(conn, now, exclude_hosts, exclude_ids, left)
                    found = self._first_due(conn, now, hosts, exclude_ids, left)
                    if not found:
                        break
                broken = self._claim_round(conn, conds, left, now, claims, policies, found)
                if not broken or len(claims) >= limit:
                    break
            return claims

    def has_due(
        self, exclude_hosts: set[str] | None = None, exclude_ids: set[int] | None = None
    ) -> bool:
        """Há entrega para reservar agora (as mesmas condições da reserva)?

        Leitura simples, sem transação de escrita: o worker parado consulta isto antes de
        reservar. A reserva abre BEGIN IMMEDIATE no SQLite (lock de escrita, na fila com a
        ingestão) e, no PostgreSQL, uma transação com prazos e ``FOR UPDATE``; sem nada vencido,
        era isso a cada ``POLL_INTERVAL`` para nada."""
        with self.db.read() as conn:
            now = self.clock.now_ms()
            if self._crowded(conn, now, exclude_hosts):
                return bool(self._hosts_due(conn, now, exclude_hosts, exclude_ids, 1))
            row = conn.execute(
                select(webhooks.c.id)
                .where(*_due_conditions(now, exclude_hosts, exclude_ids))
                .limit(1)
            ).first()
            return row is not None

    def _crowded(self, conn: Connection, now: int, exclude_hosts: set[str] | None) -> bool:
        """Os destinos pulados têm tantas vencidas que passar por elas sai mais caro que
        procurar destino por destino (D-87)? Lê no máximo ``CROWDED_ABOVE`` entradas do índice."""
        if not exclude_hosts:
            return False
        found = conn.execute(
            _by_queue(select(webhooks.c.id))
            .where(
                webhooks.c.status == _QUEUED,
                webhooks.c.url_host.in_(sorted(exclude_hosts)),
                webhooks.c.next_attempt_at <= now,
            )
            .limit(1)
            .offset(CROWDED_ABOVE)
        ).first()
        return found is not None

    def _hosts_due(
        self,
        conn: Connection,
        now: int,
        exclude_hosts: set[str] | None,
        exclude_ids: set[int] | None,
        limit: int,
    ) -> list[str]:
        """Destinos com entrega para reservar agora, o da mais antiga primeiro. Salta de um
        destino para o seguinte no índice: o custo é o número de destinos, não o da fila."""
        queue = select(webhooks.c.url_host).where(webhooks.c.status == _QUEUED)
        queue = _by_queue(queue).order_by(webhooks.c.url_host).limit(1)
        hosts = select(queue.scalar_subquery().label("host")).cte("hosts", recursive=True)
        following = queue.where(webhooks.c.url_host > hosts.c.host).scalar_subquery()
        hosts = hosts.union_all(select(following).where(hosts.c.host.is_not(None)))
        oldest = (
            _by_queue(select(webhooks.c.next_attempt_at))
            .where(
                *_due_conditions(now, None, exclude_ids, _QUEUED),
                webhooks.c.url_host == hosts.c.host,
            )
            .order_by(webhooks.c.next_attempt_at)
            .limit(1)
            .scalar_subquery()
        )
        found = (
            select(hosts.c.host, oldest.label("oldest"))
            .where(hosts.c.host.is_not(None), hosts.c.host.not_in(sorted(exclude_hosts or ())))
            .subquery()
        )
        return list(
            conn.execute(
                select(found.c.host)
                .where(found.c.oldest.is_not(None))
                .order_by(found.c.oldest)
                .limit(limit)
            ).scalars()
        )

    def _first_due(
        self,
        conn: Connection,
        now: int,
        hosts: list[str],
        exclude_ids: set[int] | None,
        limit: int,
    ) -> list[int]:
        """Ids das ``limit`` entregas mais antigas desses destinos."""
        if not hosts:
            return []
        parts = []
        for host in hosts:
            part = (
                _by_queue(select(webhooks.c.id, webhooks.c.next_attempt_at))
                .where(
                    *_due_conditions(now, None, exclude_ids, _QUEUED),
                    webhooks.c.url_host == host,
                )
                .order_by(webhooks.c.next_attempt_at)
                .limit(limit)
                .subquery()
            )
            parts.append(select(part.c.id, part.c.next_attempt_at))
        found = union_all(*parts).subquery()
        query = select(found.c.id).order_by(found.c.next_attempt_at).limit(limit)
        return list(conn.execute(query).scalars())

    def _claim_round(
        self,
        conn: Connection,
        conds: list[Any],
        limit: int,
        now: int,
        claims: list[Claim],
        policies: dict[str | None, Policy],
        found: list[int] | None = None,
    ) -> int:
        """Uma busca da reserva: acrescenta em ``claims`` e devolve quantas saíram da fila sem
        virar envio (não decifram, ou o destino está pausado). ``found``: os ids já escolhidos
        destino por destino; os que outro worker pegou no meio contam para buscar de novo."""
        only = [] if found is None else [webhooks.c.id.in_(found)]
        rows = (
            conn.execute(
                select(*_CLAIM_COLUMNS)
                .where(*conds, *only)
                .order_by(webhooks.c.next_attempt_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            .mappings()
            .all()
        )
        params = []
        broken: list[Any] = []
        held: list[int] = []
        rules = load_rules(conn, now) if rows else None
        opened: dict[tuple[str, ...], list[str]] = {}
        for row in rows:
            if rules is not None and rules.paused(row["source_id"], row["url"]):
                held.append(row["id"])  # D-82: sai da fila até o destino ser retomado
                continue
            try:
                secrets_ = self._row_secrets(row, now)
                body = self._reveal(row["payload"] or "{}", row["sensitive_enc"]).encode()
            except Exception as exc:
                # Só o tipo do erro vai para o log: nunca o conteúdo cifrado nem o secret.
                log.error(
                    "entrega %s rev=%d encerrada como expired:%s: secret ou campos protegidos "
                    "não decifram com MENSAGEIRO_ENCRYPTION_KEYS (%s). Restaure a chave e use "
                    "/retry.",
                    row["key"],
                    row["revision"],
                    UNDECRYPTABLE,
                    type(exc).__name__,
                )
                broken.append(row)
                continue
            if rules is not None:
                shared = rules.secrets_enc(row["source_id"], row["url"])
                secrets_ = self._with_destination(shared, secrets_, opened)
            policy = policies.get(row["policy"])
            if policy is None:
                policy = policies[row["policy"]] = resolve(row["policy"], self.settings)
            token = new_token()
            lease = now + int((policy.timeout_seconds + self.settings.lease_margin_seconds) * 1000)
            params.append({"b_id": row["id"], "b_token": token, "b_lease": lease})
            claims.append(
                Claim(
                    id=row["id"],
                    key=row["key"],
                    revision=row["revision"],
                    message_id=row["message_id"],
                    lease_token=token,
                    url=row["url"],
                    url_host=row["url_host"],
                    body=body,
                    secrets=secrets_,
                    attempts=row["attempts"],
                    policy=policy,
                    source_version=row["source_version"],
                    replay_of_revision=row["replay_of_revision"],
                    expires_at=row["expires_at"],
                    event=row["event"],
                    lease_expires_at=lease,
                    extra_headers=rules.headers(row["source_id"], row["url"]) if rules else {},
                )
            )
        if held:
            hold(conn, held, now)
        if broken:
            self._finish_undecryptable(conn, broken, now)
        if params:
            # Na mesma transação: a busca seguinte já não vê estas como livres.
            conn.execute(_CLAIM_LEASE, params)
        taken = 0 if found is None else len(found) - len(rows)
        return len(broken) + len(held) + taken

    def _secret_warning(self, req: PutRequest, row: Any) -> list[str]:
        """Conteúdo repetido não troca o secret da chave; em silêncio, a origem só
        descobria quando o cliente recusava a assinatura (D-85)."""
        if req.secret is None:
            return []
        try:
            if self.box.decrypt(row["secret_enc"]) == req.secret:
                return []
        except RuntimeError:
            return []
        return [
            "secret ignorado: o conteúdo não mudou, e a chave mantém o secret anterior. Para "
            "trocar, use POST /v1/webhooks/{key}/secret/rotate."
        ]

    def _row_secrets(self, row: Any, now: int) -> list[str]:
        """Secret da chave e, na carência da troca, o anterior."""
        out = [self.box.decrypt(row["secret_enc"])]
        if row["secret_prev_enc"] and (row["secret_prev_until"] or 0) > now:
            out.append(self.box.decrypt(row["secret_prev_enc"]))
        return out

    def _with_destination(
        self, shared: tuple[str, ...], own: list[str], opened: dict[tuple[str, ...], list[str]]
    ) -> list[str]:
        """Soma os secrets do destino (D-85) aos da chave: vai uma assinatura por secret, e quem
        já validava pelo da chave continua validando. ``opened`` evita decifrar o mesmo secret a
        cada linha."""
        if not shared:
            return own
        if shared not in opened:
            try:
                opened[shared] = [self.box.decrypt(s) for s in shared]
            except RuntimeError as exc:
                # Sem a chave de criptografia certa: o envio sai só com a assinatura da chave, e
                # quem confere a do destino recusa e recebe de novo depois do conserto.
                log.error("secret do destino não decifra (%s); envio sem ele", type(exc).__name__)
                opened[shared] = []
        return list(dict.fromkeys([*opened[shared], *own]))

    def _finish_undecryptable(self, conn: Connection, rows: list[Any], now: int) -> None:
        """Encerra revisões que não decifram (linhas já travadas pela reserva)."""
        for row in rows:
            conn.execute(
                update(webhooks)
                .where(
                    webhooks.c.id == row["id"],
                    webhooks.c.revision == row["revision"],
                    webhooks.c.status == PENDING,
                )
                .values(
                    status=EXPIRED,
                    next_attempt_at=None,
                    lease_token=None,
                    lease_expires_at=None,
                    last_error=UNDECRYPTABLE_ERROR,
                    finished_at=now,
                    finish_reason=UNDECRYPTABLE,
                    updated_at=now,
                )
            )
            self._set_outcome(conn, row["id"], row["message_id"], "expired")

    def undecryptable_sample(self, limit: int = 20) -> int:
        """Quantas de até ``limit`` pendentes não decifram (conferência na partida do worker)."""
        with self.db.read() as conn:
            rows = (
                conn.execute(
                    select(
                        webhooks.c.secret_enc,
                        webhooks.c.secret_prev_enc,
                        webhooks.c.secret_prev_until,
                        webhooks.c.sensitive_enc,
                    )
                    .where(webhooks.c.status == PENDING)
                    .order_by(webhooks.c.next_attempt_at)
                    .limit(limit)
                )
                .mappings()
                .all()
            )
        now = self.clock.now_ms()
        bad = 0
        for row in rows:
            try:
                self.box.decrypt(row["secret_enc"])
                if row["secret_prev_enc"] and (row["secret_prev_until"] or 0) > now:
                    self.box.decrypt(row["secret_prev_enc"])
                if row["sensitive_enc"]:
                    self.box.decrypt(row["sensitive_enc"])
            except Exception:
                bad += 1
        return bad

    def record_attempt(self, claim: Claim, result: AttemptResult) -> str:
        """Registra o resultado de um envio. Retorna delivered | failed | expired | superseded."""
        return self.record_attempts([(claim, result)])[0]

    def record_attempts(self, items: list[tuple[Claim, AttemptResult]]) -> list[str]:
        """Registra vários resultados numa transação, cada um com sua comparação atômica.

        Grava na ordem de (chave, id), a mesma em que a ingestão trava as linhas (D-35): na
        ordem de chegada, o worker e um escritor da ingestão travavam as mesmas chaves em ordem
        cruzada e o PostgreSQL abortava um dos dois por deadlock. Devolve na ordem recebida.
        """
        order = sorted(range(len(items)), key=lambda i: (items[i][0].key, items[i][0].id))
        out = [""] * len(items)
        with self.db.write(timed=True) as conn:
            for i in order:
                claim, result = items[i]
                out[i] = self._record(conn, claim, result)
        return out

    def _record(self, conn: Connection, claim: Claim, result: AttemptResult) -> str:
        now = self.clock.now_ms()
        match = and_(
            webhooks.c.id == claim.id,
            webhooks.c.revision == claim.revision,
            webhooks.c.message_id == claim.message_id,
            webhooks.c.lease_token == claim.lease_token,
            webhooks.c.status == PENDING,
        )
        common = {
            "attempts": webhooks.c.attempts + 1,
            "lease_token": None,
            "lease_expires_at": None,
            "last_attempt_at": result.started_at,
            "last_status_code": result.status_code,
            "last_error": result.error,
            "updated_at": now,
        }
        if result.success:
            updated = conn.execute(
                update(webhooks)
                .where(match)
                .values(
                    **common,
                    status=DELIVERED,
                    next_attempt_at=None,
                    finished_at=now,
                    finish_reason="delivered",
                )
            ).rowcount
            outcome = "delivered" if updated else "superseded"
            if updated:
                self._set_outcome(conn, claim.id, claim.message_id, "delivered")
        else:
            failures = claim.attempts + 1
            policy = claim.policy
            next_at = now + int(backoff_seconds(policy, failures) * 1000)
            reason: str | None = None
            if result.status_code == 410:
                # D-59: o destino diz que o recurso não existe mais. Insistir por dias não
                # muda isso; vira expirado na hora (o /retry continua valendo).
                reason = "gone"
            elif policy.max_attempts is not None and failures >= policy.max_attempts:
                reason = "max_attempts"
            elif claim.expires_at is not None:
                if now >= claim.expires_at - 1000:
                    reason = "ttl"
                else:
                    # Garante uma última tentativa antes de expirar.
                    next_at = min(next_at, claim.expires_at - 1000)
            if reason:
                values = {
                    **common,
                    "status": EXPIRED,
                    "next_attempt_at": None,
                    "finished_at": now,
                    "finish_reason": reason,
                }
            else:
                values = {**common, "next_attempt_at": next_at}
            updated = conn.execute(update(webhooks).where(match).values(**values)).rowcount
            if not updated:
                outcome = "superseded"
            elif reason:
                outcome = "expired"
                self._set_outcome(conn, claim.id, claim.message_id, "expired")
            else:
                outcome = "failed"

        if not updated:
            # Revisão substituída durante o envio: solta a reserva que ficou com este envio
            # (entrega ordenada, D-47) para a revisão nova ser reservada já.
            conn.execute(_RELEASE_LEASE, {"r_id": claim.id, "r_token": claim.lease_token})
        # Se a linha foi atualizada ela existe; senão confere (pode ter sido removida).
        exists_now = updated or (
            conn.execute(select(webhooks.c.id).where(webhooks.c.id == claim.id)).scalar()
            is not None
        )
        if exists_now:
            conn.execute(
                _INSERT_ATTEMPT,
                {
                    "webhook_id": claim.id,
                    "revision": claim.revision,
                    "message_id": claim.message_id,
                    "attempt": claim.attempts + 1,
                    "url_host": claim.url_host,
                    "started_at": result.started_at,
                    "duration_ms": result.duration_ms,
                    "status_code": result.status_code,
                    "success": 1 if result.success else 0,
                    "outcome": "delivered"
                    if outcome == "delivered"
                    else ("superseded" if outcome == "superseded" else "failed"),
                    "error": result.error,
                    "response_excerpt": result.response_excerpt,
                },
            )
            keep = self.settings.max_attempts_kept_per_key
            # Tentativas acumulam por revisão; só consulta a poda quando pode haver excesso.
            if claim.attempts + 1 >= keep or claim.revision > 1 or claim.replay_of_revision:
                self._trim(conn, attempts, claim.id, keep)
        return outcome

    def release(self, claim: Claim) -> None:
        """Devolve uma reserva não enviada (ex.: desligamento) sem contar tentativa."""
        self.release_many([claim])

    def release_many(self, claims: list[Claim]) -> None:
        """Devolve várias reservas numa transação; ignora as que já mudaram de dono."""
        if not claims:
            return
        ordered = sorted(claims, key=lambda c: (c.key, c.id))  # mesma ordem da ingestão
        with self.db.write(timed=True) as conn:
            conn.execute(
                _RELEASE_LEASE,
                [{"r_id": c.id, "r_token": c.lease_token} for c in ordered],
            )

    def defer_host(self, host: str, until: int, outage_ms: int = 0) -> int:
        """Destino degradado (D-72): as pendentes dele que venceriam antes de ``until`` passam
        para ``until`` (ou para o fim do prazo, se vier antes), sem gastar tentativa. As
        reservadas ficam como estão. Devolve quantas mudaram.

        Fila grande (D-87): as que ``advance_host`` traz de volta são espalhadas de ``until`` até
        ``outage_ms`` depois, o tempo que o destino já está fora. A falha seguinte só alcança as
        que venceram nesse meio-tempo; antes, cada uma regravava a fila inteira."""
        now = self.clock.now_ms()
        due = [
            webhooks.c.url_host == host,
            webhooks.c.status == _QUEUED,
            webhooks.c.next_attempt_at < until,
            or_(webhooks.c.lease_token.is_(None), webhooks.c.lease_expires_at <= now),
            # Já no fim do prazo: não há para onde adiar.
            or_(
                webhooks.c.expires_at.is_(None),
                webhooks.c.expires_at >= until,
                webhooks.c.next_attempt_at < webhooks.c.expires_at,
            ),
        ]
        target: Any = until
        if outage_ms > 0:
            with self.db.read() as conn:
                query = _by_queue(select(webhooks.c.id)).where(*due).limit(1).offset(SPREAD_ABOVE)
                large = conn.execute(query).first() is not None
            if large:
                spread = until + (webhooks.c.id * 7919) % outage_ms
                fits = or_(webhooks.c.expires_at.is_(None), webhooks.c.expires_at > spread)
                target = case((and_(_HOST_FAILED, fits), spread), else_=until)
        when = case(
            (
                and_(webhooks.c.expires_at.is_not(None), webhooks.c.expires_at < until),
                webhooks.c.expires_at,
            ),
            else_=target,
        )
        return self._reschedule(due, when)

    def advance_host(self, host: str) -> int:
        """O destino voltou (D-86): antecipa as pendentes que esperavam por ele. As nunca
        tentadas, que só ``defer_host`` adia, saem já. As que falharam por culpa do servidor (sem
        resposta, ``5xx`` ou ``429``) saem espalhadas a ``RECOVERY_PER_SECOND`` por segundo, ou
        mais, para caber em ``RECOVERY_WINDOW_SECONDS``. As recusadas por outro motivo (``404``,
        ``401``...) seguem a própria agenda. Devolve quantas mudaram."""
        now = self.clock.now_ms()
        waiting = [
            webhooks.c.url_host == host,
            webhooks.c.status == _QUEUED,
            webhooks.c.paused_left_ms.is_(None),
            webhooks.c.next_attempt_at > now,
            _HOST_FAILED,
        ]
        with self.db.read() as conn:
            total = self._count(conn, waiting)
            tried = self._count(conn, [*waiting, webhooks.c.attempts > 0]) if total else 0
        if not total:
            return 0
        # Um instante por linha, sem ler a fila inteira: o id embaralhado cai em algum ponto do
        # intervalo que o ritmo pede.
        span = max(1, min(tried * 1000 // RECOVERY_PER_SECOND, RECOVERY_WINDOW_SECONDS * 1000))
        when = case((webhooks.c.attempts == 0, now), else_=now + (webhooks.c.id * 7919) % span)
        free = or_(webhooks.c.lease_token.is_(None), webhooks.c.lease_expires_at <= now)
        return self._reschedule([*waiting, webhooks.c.next_attempt_at > when, free], when)

    def _reschedule(self, conds: list[Any], when: Any) -> int:
        """Muda ``next_attempt_at`` das pendentes em ``conds``, em transações curtas. A mudança
        precisa tirar a linha de ``conds``: é o que faz o laço terminar."""
        changed = 0
        while True:
            with self.db.write(timed=True) as conn:
                # SKIP LOCKED: a que está sendo gravada por outro (PUT, resultado) fica como está.
                ids = list(
                    conn.execute(
                        _by_queue(select(webhooks.c.id))
                        .where(*conds)
                        .limit(RESCHEDULE_BATCH)
                        .with_for_update(skip_locked=True)
                    ).scalars()
                )
                if ids:
                    conn.execute(
                        update(webhooks).where(webhooks.c.id.in_(ids)).values(next_attempt_at=when)
                    )
            changed += len(ids)
            if len(ids) < RESCHEDULE_BATCH:
                return changed

    # ------------------------------------------------------------ Operações
    def _load_for_update(self, conn: Connection, key: str) -> Any:
        row = (
            conn.execute(
                select(webhooks)
                .where(webhooks.c.source_id == source_id.get(), webhooks.c.key == key)
                .with_for_update()
            )
            .mappings()
            .first()
        )
        if row is None:
            raise NotFound("chave não encontrada", key=key)
        return row

    def retry(self, key: str, actor: str | None = None) -> dict[str, Any]:
        """Antecipa a tentativa pendente. Em ``expired`` ou ``cancelled`` (inclusive abortada ou
        exportada) reabre a mesma revisão com o mesmo message_id, enquanto o payload existir."""
        with self.db.write() as conn:
            now = self.clock.now_ms()
            row = self._load_for_update(conn, key)
            if row["status"] == PENDING:
                if row["paused_left_ms"] is not None or self._rules(conn).paused(
                    row["source_id"], row["url"]
                ):
                    raise Conflict("destino pausado; retome o destino para enviar", key=key)
                conn.execute(
                    update(webhooks)
                    .where(webhooks.c.id == row["id"])
                    .values(next_attempt_at=now, updated_at=now)
                )
            elif row["status"] in (EXPIRED, CANCELLED):
                if row["payload"] is None:
                    raise Conflict("payload já removido pela retenção; envie um novo PUT")
                policy = resolve(row["policy"], self.settings)
                # Cancelada com um envio ainda em voo: a reserva segura depois do resultado.
                flying = row["lease_token"] is not None and (row["lease_expires_at"] or 0) > now
                rules = NO_RULES if flying else self._rules(conn)
                conn.execute(
                    update(webhooks)
                    .where(webhooks.c.id == row["id"])
                    .values(
                        status=PENDING,
                        attempts=0,
                        **self._queue(rules, row["source_id"], row["url"], policy.ttl_seconds, now),
                        finished_at=None,
                        finish_reason=None,
                        updated_at=now,
                    )
                )
                conn.execute(
                    update(revisions)
                    .where(
                        revisions.c.webhook_id == row["id"],
                        revisions.c.message_id == row["message_id"],
                    )
                    .values(outcome=None)
                )
            else:
                raise Conflict("revisão já entregue; use /replay para reenviar explicitamente")
            self._audit(conn, actor, "retry", key, 1, row["status"], now)
        return self.get(key)

    def replay(self, key: str, actor: str | None = None) -> dict[str, Any]:
        """Reenvia a revisão entregue com nova identidade de mensagem (referenciando a original)."""
        with self.db.write() as conn:
            now = self.clock.now_ms()
            row = self._load_for_update(conn, key)
            if row["status"] != DELIVERED:
                raise Conflict("replay só se aplica a revisão entregue", status=row["status"])
            if row["payload"] is None:
                raise Conflict("payload já removido pela retenção; envie um novo PUT")
            policy = resolve(row["policy"], self.settings)
            message_id = new_message_id()
            conn.execute(
                update(webhooks)
                .where(webhooks.c.id == row["id"])
                .values(
                    status=PENDING,
                    message_id=message_id,
                    replay_of_revision=row["revision"],
                    attempts=0,
                    **self._queue(
                        self._rules(conn), row["source_id"], row["url"], policy.ttl_seconds, now
                    ),
                    lease_token=None,
                    lease_expires_at=None,
                    finished_at=None,
                    finish_reason=None,
                    updated_at=now,
                )
            )
            self._add_revision(
                conn,
                row["id"],
                row["revision"],
                row["source_version"],
                row["content_hash"],
                message_id,
                "replay",
                now,
                row["terminal"],
            )
            self._audit(conn, actor, "replay", key, 1, None, now)
        return self.get(key)

    def retry_bulk(
        self,
        f: Filters,
        limit: int,
        actor: str | None = None,
        dry_run: bool = False,
        cursor: int | None = None,
    ) -> BulkResult:
        """Antecipa para agora as pendentes que casam com os filtros (ex.: destino voltou). Com
        ``status=expired`` no filtro, reabre as expiradas que ainda têm payload, como o
        ``/retry`` de cada uma: mesmo ``message_id``, tentativas zeradas e prazo novo."""
        statuses = f.status or [PENDING]
        now = self.clock.now_ms()
        kinds = []
        if PENDING in statuses:
            kinds.append(and_(webhooks.c.status == PENDING, webhooks.c.next_attempt_at > now))
        if EXPIRED in statuses:
            kinds.append(and_(webhooks.c.status == EXPIRED, webhooks.c.payload.is_not(None)))
        filters = self.filter_conditions(replace(f, status=[]))
        conds = [*filters, or_(*kinds)]
        out, ids = self._bulk_ids(conds, limit, cursor, dry_run)
        if PENDING in statuses:
            held = [webhooks.c.status == PENDING, webhooks.c.paused_left_ms.is_not(None)]
            with self.db.read() as conn:
                out.paused = self._count(conn, [*filters, *held])
        if dry_run:
            return out
        advanced = reopened = 0
        for chunk in batched(ids, self.settings.prune_batch):
            with self.db.write() as conn:
                now = self.clock.now_ms()
                rows = conn.execute(
                    select(
                        webhooks.c.id,
                        webhooks.c.status,
                        webhooks.c.message_id,
                        webhooks.c.policy,
                        webhooks.c.source_id,
                        webhooks.c.url,
                    )
                    .where(webhooks.c.id.in_(chunk), *conds)
                    .with_for_update(skip_locked=True)
                ).all()
                pending = [r.id for r in rows if r.status == PENDING]
                if pending:
                    conn.execute(
                        update(webhooks)
                        .where(webhooks.c.id.in_(pending))
                        .values(next_attempt_at=now, updated_at=now)
                    )
                expired = [r for r in rows if r.status == EXPIRED]
                if expired:
                    self._reopen_expired(conn, expired, now)
            advanced += len(pending)
            reopened += len(expired)
        for action, count in (("bulk_retry", advanced), ("bulk_reopen", reopened)):
            if count:
                self.audit(actor, action, filters_json(f), count)
        out.done = advanced + reopened
        return out

    def _bulk_ids(
        self, conds: list[Any], limit: int, cursor: int | None, dry_run: bool
    ) -> tuple[BulkResult, list[int]]:
        """Os ids que esta chamada altera, em ordem, e o que sobra para a próxima (D-84). O
        cursor garante que repetir a chamada não passa duas vezes pela mesma linha."""
        if cursor is not None:
            conds = [*conds, webhooks.c.id > cursor]
        with self.db.read() as conn:
            if dry_run:
                return BulkResult(total=self._count(conn, conds)), []
            ids = list(
                conn.execute(
                    select(webhooks.c.id).where(*conds).order_by(webhooks.c.id).limit(limit)
                ).scalars()
            )
            out = BulkResult()
            if len(ids) == limit:
                out.remaining = self._count(conn, [*conds, webhooks.c.id > ids[-1]])
                out.next_cursor = str(ids[-1]) if out.remaining else None
        return out, ids

    def _count(self, conn: Connection, conds: list[Any]) -> int:
        return int(
            conn.execute(select(func.count()).select_from(webhooks).where(*conds)).scalar_one()
        )

    def _reopen_expired(self, conn: Connection, rows: list[Any], now: int) -> None:
        # O prazo novo depende da política de cada uma; quase todas usam a mesma.
        by_policy: dict[str | None, list[int]] = {}
        for row in rows:
            by_policy.setdefault(row.policy, []).append(row.id)
        for policy_json, ids in by_policy.items():
            ttl = resolve(policy_json, self.settings).ttl_seconds
            conn.execute(
                update(webhooks)
                .where(webhooks.c.id.in_(ids))
                .values(
                    status=PENDING,
                    attempts=0,
                    next_attempt_at=now,
                    expires_at=now + ttl * 1000,
                    paused_left_ms=None,
                    finished_at=None,
                    finish_reason=None,
                    updated_at=now,
                )
            )
        rules = self._rules(conn)
        held = [r.id for r in rows if rules.paused(r.source_id, r.url)]
        if held:
            hold(conn, held, now)
        conn.execute(
            update(revisions)
            .where(
                revisions.c.webhook_id.in_([r.id for r in rows]),
                revisions.c.message_id.in_([r.message_id for r in rows]),
            )
            .values(outcome=None)
        )

    def cancel(self, key: str, actor: str | None = None) -> dict[str, Any]:
        with self.db.write() as conn:
            now = self.clock.now_ms()
            row = self._load_for_update(conn, key)
            if row["status"] == PENDING:
                conn.execute(
                    update(webhooks)
                    .where(webhooks.c.id == row["id"])
                    .values(
                        status=CANCELLED,
                        next_attempt_at=None,
                        # A reserva fica com o envio em voo; o resultado dele a solta (D-62).
                        finished_at=now,
                        finish_reason="cancelled",
                        updated_at=now,
                    )
                )
                self._set_outcome(conn, row["id"], row["message_id"], "cancelled")
                self._audit(conn, actor, "cancel", key, 1, None, now)
        return self.get(key)

    # ---------------------------------------------------------------- Secrets
    def get_secret(self, key: str) -> dict[str, Any]:
        with self.db.read() as conn:
            row = (
                conn.execute(
                    select(
                        webhooks.c.secret_enc,
                        webhooks.c.secret_prev_enc,
                        webhooks.c.secret_prev_until,
                    ).where(webhooks.c.source_id == source_id.get(), webhooks.c.key == key)
                )
                .mappings()
                .first()
            )
        if row is None:
            raise NotFound("chave não encontrada", key=key)
        now = self.clock.now_ms()
        previous = None
        if row["secret_prev_enc"] and (row["secret_prev_until"] or 0) > now:
            previous = {
                "secret": self.box.decrypt(row["secret_prev_enc"]),
                "valid_until": row["secret_prev_until"],
            }
        return {"key": key, "secret": self.box.decrypt(row["secret_enc"]), "previous": previous}

    def rotate_secret(self, key: str, new_secret: str | None, grace_seconds: int) -> dict[str, Any]:
        with self.db.write() as conn:
            now = self.clock.now_ms()
            row = self._load_for_update(conn, key)
            conn.execute(
                update(webhooks)
                .where(webhooks.c.id == row["id"])
                .values(
                    secret_enc=self.box.encrypt(new_secret or generate_secret()),
                    secret_prev_enc=row["secret_enc"] if grace_seconds > 0 else None,
                    secret_prev_until=now + grace_seconds * 1000 if grace_seconds > 0 else None,
                    updated_at=now,
                )
            )
        return self.get_secret(key)

    # ---------------------------------------------------------------- Leitura
    def get(self, key: str, attempt_limit: int = 20) -> dict[str, Any]:
        with self.db.read() as conn:
            row = (
                conn.execute(
                    select(webhooks).where(
                        webhooks.c.source_id == source_id.get(), webhooks.c.key == key
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise NotFound("chave não encontrada", key=key)
            label_rows = conn.execute(
                select(labels.c.name, labels.c.value).where(labels.c.webhook_id == row["id"])
            ).all()
            attempt_rows = (
                conn.execute(
                    select(attempts)
                    .where(attempts.c.webhook_id == row["id"])
                    .order_by(attempts.c.id.desc())
                    .limit(attempt_limit)
                )
                .mappings()
                .all()
            )
            revision_rows = (
                conn.execute(
                    select(revisions)
                    .where(revisions.c.webhook_id == row["id"])
                    .order_by(revisions.c.id.desc())
                )
                .mappings()
                .all()
            )
        now = self.clock.now_ms()
        data = self._public(row, {n: v for n, v in label_rows}, now)
        data["payload"] = json.loads(row["payload"]) if row["payload"] is not None else None
        data["delivery"] = resolve(row["policy"], self.settings).as_dict()
        data["delivery_overrides"] = json.loads(row["policy"]) if row["policy"] else {}
        data["attempt_log"] = [
            {
                "attempt": a["attempt"],
                "revision": a["revision"],
                "message_id": a["message_id"],
                "started_at": a["started_at"],
                "duration_ms": a["duration_ms"],
                "status_code": a["status_code"],
                "success": bool(a["success"]),
                "outcome": a["outcome"],
                "error": a["error"],
                "response_excerpt": a["response_excerpt"],
                "error_class": None if a["success"] else error_class(a["status_code"], a["error"]),
            }
            for a in attempt_rows
        ]
        data["revisions"] = [
            {
                "revision": r["revision"],
                "kind": r["kind"],
                "message_id": r["message_id"],
                "source_version": r["source_version"],
                "created_at": r["created_at"],
                "outcome": r["outcome"],
                "terminal": bool(r["terminal"]),
            }
            for r in revision_rows
        ]
        return data

    def explanation(
        self, d: dict[str, Any], degraded: list[dict[str, Any]] | None = None
    ) -> dict[str, str]:
        """Por que o pedido ainda não chegou, ou como terminou, numa frase (D-86). ``degraded``:
        os destinos com falha seguida, quando este processo roda o worker."""
        pause = None
        alive = True
        if d["status"] == PENDING:
            now = self.clock.now_ms()
            stale = now - self.settings.alert_worker_stale_seconds * 1000
            with self.db.read() as conn:
                if d["paused"]:
                    rule = load_rules(conn, now, only_paused=True).pause_rule(
                        source_id.get(), d["url"]
                    )
                    if rule is not None:
                        pause = {"reason": rule.pause_reason, "until": rule.paused_until}
                last = conn.execute(select(func.max(workers.c.heartbeat_at))).scalar()
                alive = last is not None and last >= stale
        state = next((h for h in degraded or () if h["host"] == d["host"]), None)
        return explain(
            d, self.clock.now_ms(), host_state=state, pause=pause, worker_alive=bool(alive)
        )

    def _public(self, row: Any, label_map: dict[str, str], now: int) -> dict[str, Any]:
        in_flight = bool(row["lease_token"]) and (row["lease_expires_at"] or 0) > now
        # Destino pausado (D-82): sem próxima tentativa nem prazo até retomar.
        paused = row["status"] == PENDING and row["paused_left_ms"] is not None
        return {
            "key": row["key"],
            "user_id": row["user_id"],
            "status": row["status"],
            "situation": situation_of(row["status"], row["attempts"], row["finish_reason"], paused),
            "terminal": bool(row["terminal"]),
            "revision": row["revision"],
            "source_version": row["source_version"],
            "url": row["url"],
            "host": row["url_host"],
            "event": row["event"],
            "labels": label_map,
            "message_id": row["message_id"],
            "replay_of_revision": row["replay_of_revision"],
            "attempts": row["attempts"],
            "in_flight": in_flight,
            "paused": paused,
            "next_attempt_at": row["next_attempt_at"],
            "expires_at": row["expires_at"],
            "last_attempt_at": row["last_attempt_at"],
            "last_status_code": row["last_status_code"],
            "last_error": row["last_error"],
            "revision_created_at": row["revision_created_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "finished_at": row["finished_at"],
            "finish_reason": row["finish_reason"],
            "compacted": bool(row["compacted"]),
            "sensitive_paths": json.loads(row["sensitive_paths"]) if row["sensitive_paths"] else [],
        }

    def only_source(self, conn: Connection) -> bool:
        """A aplicação da requisição é a única cadastrada? (consulta de uma linha)"""
        return not conn.execute(
            select(sources.c.id).where(sources.c.id != source_id.get()).limit(1)
        ).first()

    def filter_conditions(
        self, f: Filters, *, scoped: bool = True, conn: Connection | None = None
    ) -> list[Any]:
        """Com ``conn``, no SQLite e com uma aplicação só, o filtro de aplicação fica fora do
        índice (``+ 0``): ele casa com todas as linhas, e o planejador o escolhia no lugar da
        ordem da lista, lendo e ordenando a tabela inteira. O resultado é o mesmo."""
        now = self.clock.now_ms()
        conds: list[Any] = []
        if scoped:
            column: Any = webhooks.c.source_id
            if conn is not None and self.db.is_sqlite and self.only_source(conn):
                column = column + 0
            conds.append(column == source_id.get())
        if f.status:
            conds.append(webhooks.c.status.in_(f.status))
        if f.event is not None:
            conds.append(webhooks.c.event == f.event)
        if f.host is not None:
            conds.append(webhooks.c.url_host == f.host.lower())
        if f.key_prefix:
            conds.append(webhooks.c.key.like(_escape_like(f.key_prefix) + "%", escape="\\"))
        for name, value in f.labels.items():
            conds.append(
                exists().where(
                    labels.c.webhook_id == webhooks.c.id,
                    labels.c.name == name,
                    labels.c.value == value,
                )
            )
        if f.min_attempts is not None:
            conds.append(webhooks.c.attempts >= f.min_attempts)
        if f.in_flight is not None:
            flying = and_(webhooks.c.lease_token.is_not(None), webhooks.c.lease_expires_at > now)
            conds.append(flying if f.in_flight else not_(flying))
        if f.has_error is not None:
            conds.append(
                webhooks.c.last_error.is_not(None) | (webhooks.c.attempts > 0)
                if f.has_error
                else and_(webhooks.c.last_error.is_(None), webhooks.c.attempts == 0)
            )
        if f.overdue_seconds is not None:
            conds.append(webhooks.c.status == PENDING)
            conds.append(webhooks.c.revision_created_at <= now - f.overdue_seconds * 1000)
        if f.created_after is not None:
            conds.append(webhooks.c.created_at >= f.created_after)
        if f.exclude_user_id is not None:
            conds.append(
                or_(
                    webhooks.c.source_id != 1,
                    webhooks.c.user_id.is_(None),
                    webhooks.c.user_id != f.exclude_user_id,
                )
            )
        if f.created_before is not None:
            conds.append(webhooks.c.created_at < f.created_before)
        if f.updated_after is not None:
            conds.append(webhooks.c.updated_at >= f.updated_after)
        if f.updated_before is not None:
            conds.append(webhooks.c.updated_at < f.updated_before)
        if f.user_id is not None:
            conds.append(webhooks.c.user_id == f.user_id)
        if f.url_prefix:
            conds.extend(url_prefix_conditions(f.url_prefix))
        if f.situation:
            conds.append(or_(*[_situation_condition(x) for x in f.situation]))
        if f.terminal is not None:
            conds.append(webhooks.c.terminal == (1 if f.terminal else 0))
        if f.finished_after is not None:
            conds.append(webhooks.c.finished_at >= f.finished_after)
        if f.finished_before is not None:
            conds.append(webhooks.c.finished_at < f.finished_before)
        if f.status_code:
            conds.append(webhooks.c.last_status_code.in_(f.status_code))
        if f.paused is not None:
            held = and_(webhooks.c.status == PENDING, webhooks.c.paused_left_ms.is_not(None))
            conds.append(held if f.paused else not_(held))
        return conds

    def list(
        self, f: Filters, limit: int = 50, cursor: int | None = None, include_total: bool = False
    ) -> dict[str, Any]:
        with self.db.read() as conn:
            conds = self.filter_conditions(f, conn=conn)
            page_conds = list(conds)
            if cursor is not None:
                page_conds.append(webhooks.c.id < cursor)
            rows = (
                conn.execute(
                    select(*PUBLIC_COLUMNS, webhooks.c.lease_token, webhooks.c.paused_left_ms)
                    .where(*page_conds)
                    .order_by(webhooks.c.id.desc())
                    .limit(limit + 1)
                )
                .mappings()
                .all()
            )
            has_more = len(rows) > limit
            rows = rows[:limit]
            ids = [r["id"] for r in rows]
            label_map: dict[int, dict[str, str]] = {i: {} for i in ids}
            if ids:
                for wid, name, value in conn.execute(
                    select(labels.c.webhook_id, labels.c.name, labels.c.value).where(
                        labels.c.webhook_id.in_(ids)
                    )
                ):
                    label_map[wid][name] = value
            total = None
            if include_total:
                total = conn.execute(
                    select(func.count()).select_from(webhooks).where(*conds)
                ).scalar_one()
        now = self.clock.now_ms()
        return {
            "items": [self._public(r, label_map[r["id"]], now) for r in rows],
            "next_cursor": str(rows[-1]["id"]) if has_more and rows else None,
            "total": total,
        }

    # ------------------------------------------------------------ Auditoria
    def _audit(
        self,
        conn: Connection,
        actor: str | None,
        action: str,
        target: str | None,
        count: int,
        note: str | None,
        now: int,
    ) -> None:
        if actor is None:
            return  # chamada interna (testes): API e CLI sempre informam quem fez
        conn.execute(
            insert(audit_log),
            {
                "at": now,
                "actor": actor,
                "action": action,
                "target": target,
                "count": count,
                "note": note,
            },
        )
        if self.on_audit is not None:
            self.on_audit(action, count)

    def audit(
        self,
        actor: str | None,
        action: str,
        target: str | None,
        count: int,
        note: str | None = None,
    ) -> None:
        """Registra uma ação feita fora das rotas da API (ex.: CLI, com ``actor="cli"``)."""
        with self.db.write() as conn:
            self._audit(conn, actor, action, target, count, note, self.clock.now_ms())

    def list_audit(
        self,
        limit: int = 50,
        cursor: int | None = None,
        action: str | None = None,
        actor: str | None = None,
    ) -> dict[str, Any]:
        conds: list[Any] = []
        if action:
            conds.append(audit_log.c.action == action)
        if actor:
            conds.append(audit_log.c.actor == actor)
        if cursor is not None:
            conds.append(audit_log.c.id < cursor)
        with self.db.read() as conn:
            rows = (
                conn.execute(
                    select(audit_log).where(*conds).order_by(audit_log.c.id.desc()).limit(limit + 1)
                )
                .mappings()
                .all()
            )
        has_more = len(rows) > limit
        rows = rows[:limit]
        return {
            "items": [dict(r) for r in rows],
            "next_cursor": str(rows[-1]["id"]) if has_more and rows else None,
        }

    # ------------------------------------------------------------ Ações em lote
    def abort_bulk(
        self,
        f: Filters,
        limit: int,
        actor: str | None = None,
        note: str | None = None,
        dry_run: bool = False,
        cursor: int | None = None,
    ) -> BulkResult:
        """Aborta as pendentes filtradas: viram ``cancelled`` com ``finish_reason=aborted``.

        Um envio já em trânsito não é desfeito, mas seu resultado é ignorado. Um PUT novo para
        a chave a reabre, como em qualquer cancelamento.
        """
        conds = [*self.filter_conditions(f), webhooks.c.status == PENDING]
        out, chosen = self._bulk_ids(conds, limit, cursor, dry_run)
        if dry_run:
            return out
        for chunk in batched(chosen, self.settings.prune_batch):
            with self.db.write() as conn:
                now = self.clock.now_ms()
                ids = (
                    conn.execute(
                        select(webhooks.c.id)
                        .where(webhooks.c.id.in_(chunk), *conds)
                        .with_for_update(skip_locked=True)
                    )
                    .scalars()
                    .all()
                )
                if ids:
                    conn.execute(
                        update(webhooks)
                        .where(webhooks.c.id.in_(ids), webhooks.c.status == PENDING)
                        .values(
                            status=CANCELLED,
                            next_attempt_at=None,
                            # A reserva fica com o envio em voo; o resultado dele a solta (D-62).
                            finished_at=now,
                            finish_reason="aborted",
                            updated_at=now,
                        )
                    )
                    conn.execute(
                        update(revisions)
                        .where(revisions.c.webhook_id.in_(ids), revisions.c.outcome.is_(None))
                        .values(outcome="cancelled")
                    )
            out.done += len(ids)
        self.audit(actor, "bulk_abort", filters_json(f), out.done, note)
        return out

    def export(
        self,
        f: Filters,
        limit: int,
        cursor: int | None = None,
        include_secret: bool = False,
        handoff: bool = False,
        actor: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Monta as requisições prontas para um processo externo enviar.

        Cada item traz URL, corpo e cabeçalhos Standard Webhooks assinados agora (o receptor
        costuma aceitar alguns minutos de diferença no ``webhook-timestamp``); com
        ``include_secret`` traz também o secret (o do destino, se houver), para o processo
        externo reassinar.

        ``handoff`` transfere a responsabilidade: as pendentes e expiradas exportadas viram
        ``cancelled`` com ``finish_reason=exported`` na mesma transação, e o worker não as envia
        mais. ``/retry`` devolve uma delas à fila com o mesmo ``webhook-id``.
        """
        conds = [*self.filter_conditions(f), webhooks.c.payload.is_not(None)]
        if handoff:
            conds.append(webhooks.c.status.in_((PENDING, EXPIRED)))
        if cursor is not None:
            conds.append(webhooks.c.id < cursor)
        stmt = select(webhooks).where(*conds).order_by(webhooks.c.id.desc()).limit(limit + 1)
        with self.db.write() if handoff else self.db.read() as conn:
            now = self.clock.now_ms()
            rows = (
                conn.execute(stmt.with_for_update(skip_locked=True) if handoff else stmt)
                .mappings()
                .all()
            )
            has_more = len(rows) > limit
            rows = rows[:limit]
            rules = load_rules(conn, now)
            if handoff and rows:
                ids = [r["id"] for r in rows]
                conn.execute(
                    update(webhooks)
                    .where(webhooks.c.id.in_(ids))
                    .values(
                        status=CANCELLED,
                        next_attempt_at=None,
                        # A reserva fica com o envio em voo; o resultado dele a solta (D-62).
                        finished_at=now,
                        finish_reason="exported",
                        updated_at=now,
                    )
                )
                conn.execute(
                    update(revisions)
                    .where(revisions.c.webhook_id.in_(ids), revisions.c.outcome.is_(None))
                    .values(outcome="cancelled")
                )
            if handoff or include_secret:
                self._audit(
                    conn,
                    actor,
                    "export_handoff" if handoff else "export_with_secret",
                    filters_json(f),
                    len(rows),
                    note,
                    now,
                )
        timestamp = int(time.time())
        items = []
        opened: dict[tuple[str, ...], list[str]] = {}
        for r in rows:
            shared = rules.secrets_enc(r["source_id"], r["url"])
            secrets_ = self._with_destination(shared, self._row_secrets(r, now), opened)
            payload = self._reveal(r["payload"], r["sensitive_enc"])
            body = payload.encode()
            item: dict[str, Any] = {
                "key": r["key"],
                "user_id": r["user_id"],
                "status": CANCELLED if handoff else r["status"],
                "revision": r["revision"],
                "source_version": r["source_version"],
                "message_id": r["message_id"],
                "terminal": bool(r["terminal"]),
                "method": "POST",
                "url": r["url"],
                "headers": delivery_headers(
                    secrets=secrets_,
                    message_id=r["message_id"],
                    timestamp=timestamp,
                    body=body,
                    key=r["key"],
                    revision=r["revision"],
                    attempt=None,
                    source_version=r["source_version"],
                    replay_of_revision=r["replay_of_revision"],
                    event=r["event"],
                    extra=rules.headers(r["source_id"], r["url"]),
                ),
                "body": payload,
                "success_status_codes": resolve(r["policy"], self.settings).success_status_codes,
            }
            if include_secret:
                item["secret"] = secrets_[0]
            items.append(item)
        return {
            "items": items,
            "next_cursor": str(rows[-1]["id"]) if has_more and rows else None,
            "handoff": handoff,
            "signed_at": timestamp,
        }

    # ------------------------------------------------------------ Ignorados
    def _ignored_public(self, r: Any, with_payload: bool = False) -> dict[str, Any]:
        data = {
            "id": r["id"],
            "key": r["key"],
            "user_id": r["user_id"],
            "reason": r["reason"],
            "detail": r["detail"],
            "status": r["status"],
            "url": r["url"],
            "host": r["url_host"],
            "source_version": r["source_version"],
            "terminal": bool(r["terminal"]),
            "event": r["event"],
            "current_revision": r["current_revision"],
            "repeat_count": r["repeat_count"],
            "received_at": r["received_at"],
            "last_seen_at": r["last_seen_at"],
            "resolved_at": r["resolved_at"],
            "resolved_by": r["resolved_by"],
            "release_revision": r["release_revision"],
        }
        if with_payload:
            data["payload"] = json.loads(r["payload"])
            data["sensitive_paths"] = (
                json.loads(r["sensitive_paths"]) if r["sensitive_paths"] else []
            )
            data["labels"] = json.loads(r["labels"]) if r["labels"] else None
            data["delivery_overrides"] = json.loads(r["policy"]) if r["policy"] else None
        return data

    def ignored_conditions(
        self,
        status: Sequence[str] | None = None,
        reason: Sequence[str] | None = None,
        user_id: str | None = None,
        key_prefix: str | None = None,
        since: int | None = None,
        until: int | None = None,
    ) -> builtins.list[Any]:
        conds: builtins.list[Any] = [ignored.c.source_id == source_id.get()]
        if status:
            conds.append(ignored.c.status.in_(status))
        if reason:
            conds.append(ignored.c.reason.in_(reason))
        if user_id is not None:
            conds.append(ignored.c.user_id == user_id)
        if key_prefix:
            conds.append(ignored.c.key.like(_escape_like(key_prefix) + "%", escape="\\"))
        if since is not None:
            conds.append(ignored.c.last_seen_at >= since)
        if until is not None:
            conds.append(ignored.c.last_seen_at < until)
        return conds

    def list_ignored(
        self,
        conds: builtins.list[Any],
        limit: int = 50,
        cursor: int | None = None,
        include_total: bool = False,
    ) -> dict[str, Any]:
        page = list(conds)
        if cursor is not None:
            page.append(ignored.c.id < cursor)
        with self.db.read() as conn:
            rows = (
                conn.execute(
                    select(ignored).where(*page).order_by(ignored.c.id.desc()).limit(limit + 1)
                )
                .mappings()
                .all()
            )
            total = (
                conn.execute(select(func.count()).select_from(ignored).where(*conds)).scalar_one()
                if include_total
                else None
            )
        has_more = len(rows) > limit
        rows = rows[:limit]
        return {
            "items": [self._ignored_public(r) for r in rows],
            "next_cursor": str(rows[-1]["id"]) if has_more and rows else None,
            "total": total,
        }

    def get_ignored(self, ignored_id: int) -> dict[str, Any]:
        with self.db.read() as conn:
            row = (
                conn.execute(
                    select(ignored).where(
                        ignored.c.source_id == source_id.get(), ignored.c.id == ignored_id
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            raise NotFound("pedido ignorado não encontrado", id=ignored_id)
        return self._ignored_public(row, with_payload=True)

    def _load_ignored(self, conn: Connection, ignored_id: int) -> Any:
        row = (
            conn.execute(
                select(ignored)
                .where(ignored.c.source_id == source_id.get(), ignored.c.id == ignored_id)
                .with_for_update()
            )
            .mappings()
            .first()
        )
        if row is None:
            raise NotFound("pedido ignorado não encontrado", id=ignored_id)
        if row["status"] != "ignored":
            raise Conflict(f"pedido já resolvido ({row['status']})", status=row["status"])
        return row

    def _release_row(self, conn: Connection, row: Any, actor: str | None, now: int) -> PutResult:
        if row["reason"] == IGNORED_INVALID:
            raise ServiceError(
                "item inválido não pode ser liberado: corrija na origem e envie de novo "
                "(ou descarte depois de revisar)",
                id=row["id"],
            )
        req = PutRequest(
            source_id=row["source_id"],
            key=row["key"],
            url=row["url"],
            payload=json.loads(self._reveal(row["payload"], row["sensitive_enc"])),
            source_version=row["source_version"],
            event=row["event"],
            labels=json.loads(row["labels"]) if row["labels"] else None,
            delivery=DeliveryOverrides.model_validate_json(row["policy"])
            if row["policy"]
            else None,
            secret=self.box.decrypt(row["secret_enc"]) if row["secret_enc"] else None,
            user_id=row["user_id"],
            terminal=bool(row["terminal"]),
            force=True,
            sensitive_paths=json.loads(row["sensitive_paths"]) if row["sensitive_paths"] else [],
        )
        result = self._put(conn, req, self._rules(conn))
        conn.execute(
            update(ignored)
            .where(ignored.c.id == row["id"])
            .values(
                status="released",
                resolved_at=now,
                resolved_by=actor,
                release_revision=result.revision,
            )
        )
        return result

    def release_ignored(
        self, ignored_id: int, actor: str | None = None, note: str | None = None
    ) -> dict[str, Any]:
        """Falso positivo: aplica o pedido guardado como nova revisão da chave.

        Passa por cima do fechamento terminal e da regra de ``source_version`` (sem regredir a
        versão da chave); conteúdo igual ao atual não cria revisão.
        """
        with self.db.write() as conn:
            now = self.clock.now_ms()
            row = self._load_ignored(conn, ignored_id)
            result = self._release_row(conn, row, actor, now)
            self._audit(conn, actor, "release_ignored", f"{ignored_id}:{row['key']}", 1, note, now)
        return {
            "id": ignored_id,
            "status": "released",
            "key": result.key,
            "revision": result.revision,
            "changed": result.changed,
            "message_id": result.message_id,
        }

    def resolve_ignored_bulk(
        self,
        action: str,
        conds: builtins.list[Any],
        limit: int,
        scope: str,
        actor: str | None = None,
        note: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Libera (``release``) ou descarta (``dismiss``) os ignorados que aguardam revisão e
        casam com o filtro. Libera do mais antigo para o mais novo, para que o pedido mais
        recente de uma chave seja o último aplicado. Uma transação; auditado como uma ação."""
        if action not in ("release", "dismiss"):
            raise ValueError("action deve ser release ou dismiss")
        where = [*conds, ignored.c.status == "ignored"]
        if action == "release":
            where.append(ignored.c.reason != IGNORED_INVALID)  # nunca liberáveis
        if dry_run:
            with self.db.read() as conn:
                n = conn.execute(
                    select(func.count()).select_from(
                        select(ignored.c.id).where(*where).limit(limit).subquery()
                    )
                ).scalar_one()
            return {"dry_run": True, "matched": int(n)}
        with self.db.write() as conn:
            now = self.clock.now_ms()
            rows = (
                conn.execute(
                    select(ignored)
                    .where(*where)
                    .order_by(ignored.c.id.asc())
                    .limit(limit)
                    .with_for_update()
                )
                .mappings()
                .all()
            )
            changed = 0
            if action == "release":
                for row in rows:
                    if self._release_row(conn, row, actor, now).changed:
                        changed += 1
            elif rows:
                ids = [r["id"] for r in rows]
                for chunk in range(0, len(ids), 500):
                    conn.execute(
                        update(ignored)
                        .where(ignored.c.id.in_(ids[chunk : chunk + 500]))
                        .values(status="dismissed", resolved_at=now, resolved_by=actor)
                    )
            if rows:
                self._audit(conn, actor, f"bulk_{action}_ignored", scope, len(rows), note, now)
        out: dict[str, Any] = {
            "dry_run": False,
            "released" if action == "release" else "dismissed": len(rows),
        }
        if action == "release":
            out["changed"] = changed
        return out

    def dismiss_ignored(
        self, ignored_id: int, actor: str | None = None, note: str | None = None
    ) -> dict[str, Any]:
        """Marca como revisado (ignorar estava certo); some da fila de revisão."""
        with self.db.write() as conn:
            now = self.clock.now_ms()
            row = self._load_ignored(conn, ignored_id)
            conn.execute(
                update(ignored)
                .where(ignored.c.source_id == source_id.get(), ignored.c.id == ignored_id)
                .values(status="dismissed", resolved_at=now, resolved_by=actor)
            )
            self._audit(conn, actor, "dismiss_ignored", f"{ignored_id}:{row['key']}", 1, note, now)
        return self.get_ignored(ignored_id)


# Só o que a reserva usa (montar o Claim e encerrar as que não decifram): sem last_error,
# sensitive_paths, datas e contadores que o worker não lê.
_CLAIM_COLUMNS = (
    webhooks.c.id,
    webhooks.c.key,
    webhooks.c.revision,
    webhooks.c.message_id,
    webhooks.c.url,
    webhooks.c.url_host,
    webhooks.c.payload,
    webhooks.c.sensitive_enc,
    webhooks.c.secret_enc,
    webhooks.c.secret_prev_enc,
    webhooks.c.secret_prev_until,
    webhooks.c.attempts,
    webhooks.c.policy,
    webhooks.c.source_version,
    webhooks.c.replay_of_revision,
    webhooks.c.expires_at,
    webhooks.c.event,
    webhooks.c.source_id,
)


def hold(conn: Connection, ids: list[int], now: int) -> int:
    """Tira da fila pendentes de um destino pausado (D-82) guardando o prazo que restava. O
    mínimo de 1 min garante uma tentativa ao retomar. Com um envio em voo, nada muda."""
    left = webhooks.c.expires_at - now
    result = conn.execute(
        update(webhooks)
        .where(
            webhooks.c.id.in_(ids),
            webhooks.c.status == PENDING,
            or_(webhooks.c.lease_token.is_(None), webhooks.c.lease_expires_at <= now),
        )
        .values(
            paused_left_ms=func.coalesce(
                webhooks.c.paused_left_ms, case((left > 60_000, left), else_=60_000)
            ),
            next_attempt_at=None,
            expires_at=None,
        )
    )
    return int(result.rowcount or 0)


def _by_queue(query: Select[Any]) -> Select[Any]:
    """Lê ``webhooks`` pela fila por destino. No SQLite, por ordem expressa: sem estatísticas
    (banco novo) ele empata com ``ix_webhooks_due``, que passa pela fila inteira."""
    return query.with_hint(webhooks, "INDEXED BY ix_webhooks_queue", "sqlite")


def _due_conditions(
    now: int, exclude_hosts: set[str] | None, exclude_ids: set[int] | None, status: Any = PENDING
) -> list[Any]:
    """Entregas que a reserva pode pegar agora (``ix_webhooks_due``)."""
    conds = [
        webhooks.c.status == status,
        webhooks.c.next_attempt_at <= now,
        or_(webhooks.c.lease_token.is_(None), webhooks.c.lease_expires_at <= now),
        or_(webhooks.c.expires_at.is_(None), webhooks.c.expires_at > now),
    ]
    if exclude_hosts:
        conds.append(not_(webhooks.c.url_host.in_(sorted(exclude_hosts))))
    if exclude_ids:
        conds.append(webhooks.c.id.not_in(sorted(exclude_ids)))
    return conds


def url_prefix_conditions(prefix: str) -> list[Any]:
    """Prefixo de URL de destino. Com esquema e host no prefixo, filtra também pelo host
    (indexado) para não varrer a tabela; a URL é comparada já normalizada."""
    conds: list[Any] = []
    parts = urlsplit(prefix)
    if parts.scheme and parts.netloc:
        normalized = normalize_url(prefix)  # sem caminho vira "https://host/": casa com tudo
        conds.append(webhooks.c.url_host == url_host(normalized))
        prefix = normalized
    conds.append(webhooks.c.url.like(_escape_like(prefix) + "%", escape="\\"))
    return conds


def filters_json(f: Filters) -> str:
    """Filtros usados numa ação em lote, para a auditoria (só os preenchidos)."""
    data = {k: v for k, v in f.__dict__.items() if v not in (None, [], {})}
    return json.dumps(data, ensure_ascii=False, sort_keys=True)
