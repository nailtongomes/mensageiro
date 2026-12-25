"""Cadastro de destinos (D-82): cabeçalhos adicionais e pausa, por padrão de URL.

- **Cabeçalhos:** até ``MAX_HEADERS`` por cadastro, somados aos do Mensageiro em cada envio. Ao
  salvar, as pendentes que o padrão alcança são antecipadas e já saem com eles.
- **Pausa:** as pendentes saem da fila (``next_attempt_at`` e ``expires_at`` NULL) e o prazo que
  restava fica em ``paused_left_ms``. A consulta da reserva não muda: quem está pausado não
  aparece nela. O que escapa (pedido novo, retentativa de um envio que estava em voo) é segurado
  na reserva; a manutenção corrige o que faltar.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import Connection, delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError

from .crypto import generate_secret, new_message_id
from .destination_rules import Matcher, Rules, load_rules, matcher, normalize_pattern
from .hashing import encode_payload, normalize_url, url_host
from .headers import FRAMING_HEADERS
from .policy import resolve
from .repository import PENDING, Claim, Conflict, NotFound, Repository, ServiceError, hold
from .schema import destinations, secret_links, webhooks
from .scope import source_id
from .signing import Signing, check_header_names

log = logging.getLogger(__name__)

MAX_HEADERS = 3
BATCH = 1_000
FULL_SYNC_MS = 300_000  # a manutenção relê a fila inteira no máximo a cada 5 min (D-83)


class ExtraHeader(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=100)
    value: str = Field(min_length=1, max_length=4_000)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+", value):
            raise ValueError("nome de cabeçalho inválido; use letras, números e hífen")
        if value.lower() in FRAMING_HEADERS:
            raise ValueError(f"{value} é calculado a cada envio; com valor fixo, todos falham")
        return value

    @field_validator("value")
    @classmethod
    def _value(cls, value: str) -> str:
        if not re.fullmatch(r"[\x20-\x7e]+", value):
            raise ValueError("valor de cabeçalho só aceita ASCII, sem quebra de linha")
        return value


def _unique(value: list[ExtraHeader]) -> list[ExtraHeader]:
    names = [h.name.lower() for h in value]
    if len(set(names)) != len(names):
        raise ValueError("cabeçalho repetido; cada nome só pode aparecer uma vez")
    return value


class DestinationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pattern: str = Field(min_length=1, max_length=500)
    headers: list[ExtraHeader] = Field(default_factory=list, max_length=MAX_HEADERS)

    _p = field_validator("pattern")(normalize_pattern)
    _h = field_validator("headers")(_unique)


class PauseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = Field(default=None, max_length=500)
    until: int | None = Field(default=None, description="retomar sozinho nesta data (epoch em ms)")

    @field_validator("reason")
    @classmethod
    def _no_nul(cls, value: str | None) -> str | None:
        if value and "\x00" in value:
            raise ValueError("não pode conter o caractere NUL")
        return value


class BulkDestinationsBody(BaseModel):
    """Vários destinos de uma vez: pelo id do cadastro, pelo padrão, ou os dois (D-84)."""

    model_config = ConfigDict(extra="forbid")
    ids: list[int] = Field(default_factory=list, max_length=500)
    patterns: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(
        default_factory=list, max_length=500
    )

    @field_validator("patterns")
    @classmethod
    def _p(cls, value: list[str]) -> list[str]:
        return [normalize_pattern(p) for p in value]

    @model_validator(mode="after")
    def _some(self) -> Self:
        if not self.ids and not self.patterns:
            raise ValueError("informe ids ou patterns")
        return self


class BulkPauseBody(BulkDestinationsBody, PauseBody):
    pass


def _host_condition(m: Matcher) -> list[Any]:
    return [webhooks.c.url_host == m.literal_host] if m.literal_host else []


class Destinations:
    def __init__(self, repo: Repository) -> None:
        self.repo = repo
        self.db = repo.db
        self.clock = repo.clock
        self.signing = Signing(self)
        self._synced: tuple[Any, int] | None = None  # cadastros e hora da última conferência

    # ------------------------------------------------------------ Consulta
    def _pending_groups(self, conn: Connection, source: int, conds: list[Any]) -> list[Any]:
        """Pendentes da aplicação agrupadas por URL: os padrões são conferidos uma vez por URL."""
        refused = webhooks.c.last_status_code.in_((401, 403))
        return list(
            conn.execute(
                select(
                    webhooks.c.url,
                    webhooks.c.user_id,
                    func.count().label("pending"),
                    func.count(webhooks.c.paused_left_ms).label("paused"),
                    func.count().filter(refused).label("refused"),
                )
                .where(webhooks.c.source_id == source, webhooks.c.status == PENDING, *conds)
                .group_by(webhooks.c.url, webhooks.c.user_id)
            )
        )

    @staticmethod
    def _reach(groups: list[Any], m: Matcher) -> dict[str, Any]:
        hits = [g for g in groups if m.matches(g.url)]
        return {
            "pending": sum(g.pending for g in hits),
            "paused_pending": sum(g.paused for g in hits),
            "refused_pending": sum(g.refused for g in hits),  # 401 ou 403 na última tentativa
            "urls": len({g.url for g in hits}),
            "users": len({g.user_id for g in hits if g.user_id is not None}),
        }

    def listing(self) -> list[dict[str, Any]]:
        source = source_id.get()
        now = self.clock.now_ms()
        with self.db.read() as conn:
            rows = (
                conn.execute(
                    select(destinations)
                    .where(destinations.c.source_id == source)
                    .order_by(destinations.c.pattern)
                )
                .mappings()
                .all()
            )
            groups = self._pending_groups(conn, source, []) if rows else []
        return [self._public(r, now) | self._reach(groups, matcher(r["pattern"])) for r in rows]

    def preview(self, pattern: str) -> dict[str, Any]:
        """O que o padrão alcança hoje entre as pendentes, sem gravar nada."""
        try:
            pattern = normalize_pattern(pattern)
        except ValueError as exc:
            raise ServiceError(str(exc)) from exc
        m = matcher(pattern)
        with self.db.read() as conn:
            groups = self._pending_groups(conn, source_id.get(), _host_condition(m))
        return {"pattern": pattern, **self._reach(groups, m)}

    def get(self, ident: int) -> dict[str, Any]:
        with self.db.read() as conn:
            row = self._load(conn, ident)
            groups = self._pending_groups(conn, row["source_id"], [])
        return self._public(row, self.clock.now_ms()) | self._reach(groups, matcher(row["pattern"]))

    @staticmethod
    def _public(row: Any, now: int) -> dict[str, Any]:
        paused = row["paused_at"] is not None and (
            row["paused_until"] is None or row["paused_until"] > now
        )
        return {
            "id": row["id"],
            "pattern": row["pattern"],
            "headers": json.loads(row["headers"]),
            "signed": row["secret_enc"] is not None,  # o valor só sai em /secret (D-85)
            "paused": paused,
            "paused_at": row["paused_at"] if paused else None,
            "paused_until": row["paused_until"] if paused else None,
            "pause_reason": row["pause_reason"] if paused else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _load(self, conn: Connection, ident: int) -> Any:
        row = (
            conn.execute(
                select(destinations).where(
                    destinations.c.id == ident, destinations.c.source_id == source_id.get()
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise NotFound("destino não cadastrado", id=ident)
        return row

    # ------------------------------------------------------------ Cadastro
    def create(self, body: DestinationBody, actor: str) -> dict[str, Any]:
        with self.db.write() as conn:
            now = self.clock.now_ms()
            source = source_id.get()
            self._check_free(conn, source, body.pattern, None)
            ident = self._insert(conn, source, body.pattern, _dump(body.headers), now)
            note = _names(body.headers)
            self.repo._audit(conn, actor, "destination_create", body.pattern, 1, note, now)
        return self._saved(ident)

    @staticmethod
    def _insert(conn: Connection, source: int, pattern: str, headers: str, now: int) -> int:
        try:
            return int(
                conn.execute(
                    insert(destinations)
                    .values(
                        source_id=source,
                        pattern=pattern,
                        headers=headers,
                        created_at=now,
                        updated_at=now,
                    )
                    .returning(destinations.c.id)
                ).scalar_one()
            )
        except IntegrityError as exc:  # dois cadastros iguais ao mesmo tempo
            raise Conflict("destino já cadastrado; edite o existente") from exc

    def update(self, ident: int, body: DestinationBody, actor: str) -> dict[str, Any]:
        with self.db.write() as conn:
            now = self.clock.now_ms()
            row = self._load(conn, ident)
            self._check_free(conn, row["source_id"], body.pattern, ident)
            if row["secret_enc"] is not None:
                check_header_names(h.name for h in body.headers)
            conn.execute(
                update(destinations)
                .where(destinations.c.id == ident)
                .values(pattern=body.pattern, headers=_dump(body.headers), updated_at=now)
            )
            note = _names(body.headers)
            self.repo._audit(conn, actor, "destination_update", body.pattern, 1, note, now)
        self.sync(source_id.get())  # o padrão pode ter mudado com o destino pausado
        return self._saved(ident)

    def _saved(self, ident: int) -> dict[str, Any]:
        advanced = self.advance(ident)
        return self.get(ident) | {"advanced": advanced}

    def _check_free(self, conn: Connection, source: int, pattern: str, ident: int | None) -> None:
        found = conn.execute(
            select(destinations.c.id).where(
                destinations.c.source_id == source, destinations.c.pattern == pattern
            )
        ).scalar()
        if found is not None and found != ident:
            raise Conflict("destino já cadastrado; edite o existente", id=found, pattern=pattern)

    def delete(self, ident: int, actor: str) -> None:
        with self.db.write() as conn:
            row = self._load(conn, ident)
            conn.execute(delete(secret_links).where(secret_links.c.destination_id == ident))
            conn.execute(delete(destinations).where(destinations.c.id == ident))
            now = self.clock.now_ms()
            self.repo._audit(conn, actor, "destination_delete", row["pattern"], 1, None, now)
        self.sync(row["source_id"])  # solta o que a pausa dele segurava

    # ------------------------------------------------------------ Pausa
    def pause(self, ident: int, body: PauseBody, actor: str) -> dict[str, Any]:
        return self.pause_many([ident], [], body, actor)[0]

    def resume(self, ident: int, actor: str) -> dict[str, Any]:
        return self.resume_many([ident], [], actor)[0]

    def pause_many(
        self, ids: list[int], patterns: list[str], body: PauseBody, actor: str
    ) -> list[dict[str, Any]]:
        """Pausa vários destinos juntos (D-84): ou todos, ou nenhum. O padrão ainda não
        cadastrado é cadastrado agora, sem cabeçalhos."""
        source = source_id.get()
        with self.db.write() as conn:
            now = self.clock.now_ms()
            if body.until is not None and not now < body.until < 2**53:
                raise ServiceError("until deve ser uma data futura, em milissegundos")
            known = self._by_pattern(conn, source, patterns)
            for pattern in dict.fromkeys(patterns):
                if pattern not in known:
                    known[pattern] = self._insert(conn, source, pattern, "[]", now)
                    self.repo._audit(conn, actor, "destination_create", pattern, 1, None, now)
            chosen = list(dict.fromkeys([*ids, *known.values()]))
            for ident in chosen:
                row = self._load(conn, ident)
                already = self._public(row, now)["paused"]
                conn.execute(
                    update(destinations)
                    .where(destinations.c.id == ident)
                    .values(
                        paused_at=row["paused_at"] if already else now,
                        paused_until=body.until,
                        pause_reason=body.reason,
                        updated_at=now,
                    )
                )
                self.repo._audit(
                    conn, actor, "destination_pause", row["pattern"], 1, body.reason, now
                )
        # A partir daqui a reserva já segura estes destinos; falta tirar da fila quem espera.
        self.sync(source)
        return [x for x in self.listing() if x["id"] in chosen]

    def resume_many(self, ids: list[int], patterns: list[str], actor: str) -> list[dict[str, Any]]:
        """Retoma vários destinos juntos: ou todos, ou nenhum."""
        source = source_id.get()
        with self.db.write() as conn:
            now = self.clock.now_ms()
            known = self._by_pattern(conn, source, patterns)
            missing = [p for p in patterns if p not in known]
            if missing:
                raise NotFound("destino não cadastrado", patterns=missing)
            chosen = list(dict.fromkeys([*ids, *known.values()]))
            for ident in chosen:
                row = self._load(conn, ident)
                self._clear(conn, ident, now)
                if row["paused_at"] is not None:
                    self.repo._audit(
                        conn, actor, "destination_resume", row["pattern"], 1, None, now
                    )
        self.sync(source)
        return [x for x in self.listing() if x["id"] in chosen]

    @staticmethod
    def _by_pattern(conn: Connection, source: int, patterns: list[str]) -> dict[str, int]:
        rows = conn.execute(
            select(destinations.c.pattern, destinations.c.id).where(
                destinations.c.source_id == source, destinations.c.pattern.in_(patterns)
            )
        )
        return {pattern: ident for pattern, ident in rows}

    @staticmethod
    def _clear(conn: Connection, ident: int, now: int) -> None:
        conn.execute(
            update(destinations)
            .where(destinations.c.id == ident)
            .values(paused_at=None, paused_until=None, pause_reason=None, updated_at=now)
        )

    def tick(self) -> int:
        """Manutenção: retoma os destinos cuja data chegou e acerta as pendentes. Devolve
        quantas mudaram."""
        with self.db.read() as conn:
            now = self.clock.now_ms()
            ended = conn.execute(
                select(destinations.c.id, destinations.c.pattern).where(
                    destinations.c.paused_at.is_not(None), destinations.c.paused_until <= now
                )
            ).all()
            if not ended:
                paused = conn.execute(
                    select(destinations.c.id).where(destinations.c.paused_at.is_not(None)).limit(1)
                ).first()
                held = (
                    paused
                    or conn.execute(
                        select(webhooks.c.id)
                        .where(webhooks.c.status == PENDING, webhooks.c.paused_left_ms.is_not(None))
                        .limit(1)
                    ).first()
                )
                if not held:
                    return 0
        for ident, pattern in ended:
            with self.db.write() as conn:
                now = self.clock.now_ms()
                self._clear(conn, ident, now)
                note = "data de retorno"
                self.repo._audit(conn, "sistema", "destination_resume", pattern, 1, note, now)
        with self.db.read() as conn:
            now = self.clock.now_ms()
            state = [
                tuple(r)
                for r in conn.execute(
                    select(destinations.c.id, destinations.c.updated_at)
                    .where(destinations.c.paused_at.is_not(None))
                    .order_by(destinations.c.id)
                )
            ]
        last = self._synced
        if state and last and last[0] == state and 0 <= now - last[1] < FULL_SYNC_MS:
            # Nada mudou nos cadastros: só pode faltar segurar uma falha de envio que estava em
            # voo na pausa. Reler as já seguradas a cada rodada custava uma varredura da fila.
            return self.sync(only_new=True)
        changed = self.sync()
        self._synced = (state, now)
        return changed

    def sync(self, source: int | None = None, only_new: bool = False) -> int:
        """Acerta as pendentes com as pausas atuais: segura as alcançadas e solta as demais, com
        o prazo que restava. Pode repetir à vontade. ``only_new``: só procura o que segurar."""
        changed = 0
        with self.db.read() as conn:
            rules = load_rules(conn, self.clock.now_ms(), only_paused=True)
            conds: list[Any] = []
            if source is not None:
                conds.append(webhooks.c.source_id == source)
            if only_new:
                conds.append(webhooks.c.paused_left_ms.is_(None))
                hosts = rules.paused_hosts()
                if hosts is not None:
                    conds.append(webhooks.c.url_host.in_(hosts))
            elif not rules.any_paused:
                conds.append(webhooks.c.paused_left_ms.is_not(None))
        for rows in self._pages(conds):
            to_hold, to_release = [], []
            for row in rows:
                paused = rules.paused(row.source_id, row.url)
                if paused and row.paused_left_ms is None:
                    to_hold.append(row.id)
                elif not paused and row.paused_left_ms is not None:
                    to_release.append(row.id)
            if to_hold or to_release:
                with self.db.write() as conn:
                    now = self.clock.now_ms()
                    if to_hold:
                        changed += hold(conn, to_hold, now)
                    if to_release:
                        changed += self._release(conn, to_release, now)
        return changed

    @staticmethod
    def _release(conn: Connection, ids: list[int], now: int) -> int:
        result = conn.execute(
            update(webhooks)
            .where(
                webhooks.c.id.in_(ids),
                webhooks.c.status == PENDING,
                webhooks.c.paused_left_ms.is_not(None),
            )
            .values(
                next_attempt_at=now,
                expires_at=now + webhooks.c.paused_left_ms,
                paused_left_ms=None,
            )
        )
        return int(result.rowcount or 0)

    def advance(self, ident: int) -> int:
        """Antecipa as pendentes que recebem os cabeçalhos deste cadastro: saem agora com eles,
        em vez de esperar a próxima tentativa (até 6 h no padrão)."""
        with self.db.read() as conn:
            rules = load_rules(conn, self.clock.now_ms())
        rule = next((r for r in rules.items if r.id == ident), None)
        if rule is None or not rule.headers:
            return 0
        total = 0
        conds = [
            webhooks.c.source_id == rule.source_id,
            webhooks.c.paused_left_ms.is_(None),
            *_host_condition(matcher(rule.pattern)),
        ]
        for rows in self._pages(conds):
            ids = [r.id for r in rows if rules.header_rule(r.source_id, r.url) == rule]
            if not ids:
                continue
            with self.db.write() as conn:
                now = self.clock.now_ms()
                result = conn.execute(
                    update(webhooks)
                    .where(
                        webhooks.c.id.in_(ids),
                        webhooks.c.status == PENDING,
                        webhooks.c.next_attempt_at > now,
                    )
                    .values(next_attempt_at=now)
                )
                total += int(result.rowcount or 0)
        return total

    def _pages(self, conds: list[Any]) -> Iterator[Any]:
        last = 0
        while True:
            with self.db.read() as conn:
                rows = conn.execute(
                    select(
                        webhooks.c.id,
                        webhooks.c.source_id,
                        webhooks.c.url,
                        webhooks.c.paused_left_ms,
                    )
                    .where(webhooks.c.status == PENDING, webhooks.c.id > last, *conds)
                    .order_by(webhooks.c.id)
                    .limit(BATCH)
                ).all()
            if rows:
                yield rows
            if len(rows) < BATCH:
                return
            last = rows[-1].id

    # ------------------------------------------------------------ Teste
    def probe(self, ident: int, url: str | None) -> Claim:
        """Monta um envio de teste (não gravado) para a URL, com os cabeçalhos do cadastro. Sem
        ``url``, usa a do webhook mais recente que o padrão alcança; a assinatura usa o secret
        do destino, se houver, e o desse webhook, para quem confere ``webhook-signature``."""
        with self.db.read() as conn:
            now = self.clock.now_ms()
            row = self._load(conn, ident)
            m = matcher(row["pattern"])
            if url is not None:
                url = normalize_url(url)
            if url is not None and not m.matches(url):
                raise ServiceError("a URL não é alcançada por este destino")
            recent = conn.execute(
                select(webhooks.c.url, webhooks.c.url_host, webhooks.c.secret_enc)
                .where(webhooks.c.source_id == row["source_id"], *_host_condition(m))
                .order_by(webhooks.c.id.desc())
                .limit(2_000)
            ).all()
            rules: Rules = load_rules(conn, now)
        found = next((r for r in recent if (r.url == url if url else m.matches(r.url))), None)
        target = url or (found.url if found else None)
        if target is None:
            raise ServiceError("nenhum webhook para este destino ainda; informe a URL do teste")
        body = {"teste": True, "origem": "mensageiro", "em": now}
        return Claim(
            id=0,
            key="teste",
            revision=1,
            message_id=new_message_id(),
            lease_token="",
            url=target,
            url_host=url_host(target),
            body=encode_payload(body).encode(),
            secrets=self.repo._with_destination(
                rules.secrets_enc(row["source_id"], target),
                [self._secret(found.secret_enc if found else None)],
                {},
            ),
            attempts=0,
            policy=resolve(None, self.repo.settings),
            source_version=None,
            replay_of_revision=None,
            expires_at=None,
            event="mensageiro.teste",
            extra_headers=rules.headers(row["source_id"], target),
        )

    def _secret(self, stored: str | None) -> str:
        try:
            return self.repo.box.decrypt(stored) if stored else generate_secret()
        except Exception:  # chave trocada: o teste sai assim mesmo, com assinatura avulsa
            return generate_secret()


def _dump(headers: list[ExtraHeader]) -> str:
    return json.dumps([h.model_dump() for h in headers], ensure_ascii=False)


def _names(headers: list[ExtraHeader]) -> str:
    """Nota da auditoria: só os nomes (a auditoria é lida por tokens só de leitura)."""
    return "cabeçalhos: " + (", ".join(h.name for h in headers) or "nenhum")
