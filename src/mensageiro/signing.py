"""Secret de assinatura por destino (D-85).

Sem isto, cada chave tem um secret próprio e o cliente não tem um valor único para validar. O
secret do destino soma uma assinatura às que já iam no ``webhook-signature``: quem valida pelo
secret da chave continua validando.

O cliente recebe o secret por um link de uso único. O token vai no fragmento da URL (``#``), que o
navegador não envia: não aparece em log de servidor nem de proxy, e a prévia de um aplicativo de
mensagens não gasta o link. O banco guarda só o SHA-256 dele.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
from typing import TYPE_CHECKING, Any

from sqlalchemy import Connection, delete, insert, select, update

from .crypto import SECRET_PREFIX, generate_secret
from .destination_rules import matcher
from .hashing import encode_payload
from .repository import NotFound, ServiceError
from .schema import destinations, secret_links, webhooks

if TYPE_CHECKING:
    from .destinations import Destinations

LINK_PREFIX = "sec_"
HOUR_MS = 3_600_000
TOLERANCE_SECONDS = 300  # o que as bibliotecas Standard Webhooks aceitam de diferença
SIGNATURE_HEADERS = ("webhook-id", "webhook-timestamp", "webhook-signature")


class LinkGone(ServiceError):
    status_code = 410
    code = "link_gone"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Signing:
    def __init__(self, registry: Destinations) -> None:
        self.registry = registry
        self.repo = registry.repo
        self.db = registry.db
        self.clock = registry.clock

    # ------------------------------------------------------------ secret (token completo)
    def get(self, ident: int) -> dict[str, Any]:
        with self.db.read() as conn:
            row = self.registry._load(conn, ident)
            link = (
                conn.execute(
                    select(
                        secret_links.c.created_at, secret_links.c.expires_at, secret_links.c.used_at
                    ).where(secret_links.c.destination_id == ident)
                )
                .mappings()
                .first()
            )
        current, previous = self._keys(row)
        return {
            "id": ident,
            "pattern": row["pattern"],
            "secret": current,
            "since": row["secret_set_at"],
            "previous": {"secret": previous, "valid_until": row["secret_prev_until"]}
            if previous
            else None,
            "link": dict(link) if link else None,
        }

    def _keys(self, row: Any) -> tuple[str | None, str | None]:
        """O secret atual e, na carência, o anterior."""
        box = self.repo.box
        current = box.decrypt(row["secret_enc"]) if row["secret_enc"] else None
        valid = row["secret_prev_enc"] and (row["secret_prev_until"] or 0) > self.clock.now_ms()
        return current, box.decrypt(row["secret_prev_enc"]) if valid else None

    def set(
        self, ident: int, new_secret: str | None, grace_seconds: int, actor: str
    ) -> dict[str, Any]:
        """Cria o secret do destino ou o troca. Na troca, o anterior segue assinando junto pela
        carência. O link ainda não aberto deixa de valer."""
        with self.db.write() as conn:
            now = self.clock.now_ms()
            row = self.registry._load(conn, ident)
            check_header_names(h["name"] for h in json.loads(row["headers"]))
            old = row["secret_enc"]
            if not (old and new_secret is not None and self._same(old, new_secret)):
                keep = old if old and grace_seconds > 0 else None
                conn.execute(
                    update(destinations)
                    .where(destinations.c.id == ident)
                    .values(
                        secret_enc=self.repo.box.encrypt(new_secret or generate_secret()),
                        secret_set_at=now,
                        secret_prev_enc=keep,
                        secret_prev_until=now + grace_seconds * 1000 if keep else None,
                        updated_at=now,
                    )
                )
                conn.execute(delete(secret_links).where(secret_links.c.destination_id == ident))
                action = "destination_secret_rotate" if old else "destination_secret_create"
                self.repo._audit(conn, actor, action, row["pattern"], 1, None, now)
        return self.get(ident)

    def _same(self, stored: str, value: str) -> bool:
        try:
            return hmac.compare_digest(self.repo.box.decrypt(stored), value)
        except RuntimeError:  # chave de criptografia trocada: o novo substitui
            return False

    def remove(self, ident: int, actor: str) -> None:
        with self.db.write() as conn:
            now = self.clock.now_ms()
            row = self.registry._load(conn, ident)
            if row["secret_enc"] is None:
                raise NotFound("este destino não tem secret de assinatura", id=ident)
            conn.execute(delete(secret_links).where(secret_links.c.destination_id == ident))
            conn.execute(
                update(destinations)
                .where(destinations.c.id == ident)
                .values(
                    secret_enc=None,
                    secret_set_at=None,
                    secret_prev_enc=None,
                    secret_prev_until=None,
                    updated_at=now,
                )
            )
            self.repo._audit(conn, actor, "destination_secret_delete", row["pattern"], 1, None, now)

    # ------------------------------------------------------------ link de uso único
    def create_link(self, ident: int, hours: int, actor: str) -> dict[str, Any]:
        token = LINK_PREFIX + secrets.token_urlsafe(32)
        with self.db.write() as conn:
            now = self.clock.now_ms()
            row = self.registry._load(conn, ident)
            if row["secret_enc"] is None:
                raise ServiceError("gere antes o secret de assinatura deste destino")
            mine = secret_links.c.destination_id == ident
            replaced = conn.execute(delete(secret_links).where(mine)).rowcount > 0
            expires_at = now + hours * HOUR_MS
            conn.execute(
                insert(secret_links),
                {
                    "destination_id": ident,
                    "token_hash": _hash(token),
                    "created_at": now,
                    "created_by": actor,
                    "expires_at": expires_at,
                },
            )
            self.repo._audit(conn, actor, "secret_link_create", row["pattern"], 1, None, now)
        return {
            "id": ident,
            "pattern": row["pattern"],
            "token": token,
            "expires_at": expires_at,
            "replaced": replaced,
        }

    def revoke_link(self, ident: int, actor: str) -> None:
        with self.db.write() as conn:
            row = self.registry._load(conn, ident)
            mine = secret_links.c.destination_id == ident
            if not conn.execute(delete(secret_links).where(mine)).rowcount:
                raise NotFound("nenhum link do secret deste destino", id=ident)
            now = self.clock.now_ms()
            self.repo._audit(conn, actor, "secret_link_revoke", row["pattern"], 1, None, now)

    def _by_token(self, conn: Connection, token: str) -> Any:
        row = (
            conn.execute(
                select(
                    destinations,
                    secret_links.c.id.label("link_id"),
                    secret_links.c.expires_at,
                    secret_links.c.used_at,
                )
                .select_from(secret_links.join(destinations))
                .where(secret_links.c.token_hash == _hash(token))
            )
            .mappings()
            .first()
        )
        if row is None:
            raise NotFound("link inválido ou substituído; peça outro a quem enviou")
        if row["expires_at"] <= self.clock.now_ms():
            raise LinkGone(
                "este link venceu; peça outro a quem enviou", expired_at=row["expires_at"]
            )
        return row

    def open_link(self, token: str, note: str | None) -> dict[str, Any]:
        """Entrega o secret uma única vez, mesmo com dois acessos ao mesmo tempo."""
        with self.db.write() as conn:
            now = self.clock.now_ms()
            row = self._by_token(conn, token)
            taken = conn.execute(
                update(secret_links)
                .where(secret_links.c.id == row["link_id"], secret_links.c.used_at.is_(None))
                .values(used_at=now)
            ).rowcount
            if not taken:
                raise LinkGone(
                    "este link já foi aberto. Se não foi você, avise quem enviou: o secret deve "
                    "ser trocado",
                    used_at=row["used_at"],
                )
            current, _ = self._keys(row)
            self.repo._audit(conn, "link", "secret_link_open", row["pattern"], 1, note, now)
        return {
            # A query do padrão pode ter um token: não aparece para quem recebe o link.
            "destination": row["pattern"].partition("?")[0],
            "secret": current,
            "check_until": row["expires_at"],
        }

    # ------------------------------------------------------------ conferência
    def check(self, ident: int, headers: str, body: str, computed: str | None) -> dict[str, Any]:
        with self.db.read() as conn:
            row = self.registry._load(conn, ident)
            return self._check(conn, row, headers, body, computed)

    def check_by_token(
        self, token: str, headers: str, body: str, computed: str | None
    ) -> dict[str, Any]:
        """A mesma conferência para quem recebeu o link, até ele vencer. Só depois de aberto: a
        resposta não serve para testar um secret que ninguém viu."""
        with self.db.read() as conn:
            row = self._by_token(conn, token)
            if row["used_at"] is None:
                raise ServiceError("mostre o secret antes de conferir uma assinatura")
            return self._check(conn, row, headers, body, computed)

    def _check(
        self, conn: Connection, row: Any, headers: str, body: str, computed: str | None
    ) -> dict[str, Any]:
        current, previous = self._keys(row)
        if current is None:
            raise ServiceError("gere antes o secret de assinatura deste destino")
        found = read_headers(headers)
        own = None
        if key := found.get("x-mensageiro-key"):
            hit = conn.execute(
                select(webhooks.c.secret_enc, webhooks.c.url).where(
                    webhooks.c.source_id == row["source_id"], webhooks.c.key == key
                )
            ).first()
            if hit and matcher(row["pattern"]).matches(hit.url):
                try:
                    own = self.repo.box.decrypt(hit.secret_enc)
                except RuntimeError:
                    own = None
        return diagnose(
            found,
            body,
            current=current,
            previous=previous,
            own=own,
            now=self.clock.now_ms() // 1000,
            computed=computed,
        )


def check_header_names(names: Any) -> None:
    """Um ``webhook-*`` cadastrado substitui o do envio (D-82) e invalidaria a assinatura."""
    clash = sorted({n for n in names if n.lower() in SIGNATURE_HEADERS})
    if clash:
        raise ServiceError(
            f"o cabeçalho cadastrado {', '.join(clash)} substitui o da assinatura; remova-o para "
            "usar o secret do destino"
        )


# ---------------------------------------------------------------- diagnóstico
_HEADER = re.compile(
    r"""(webhook[-_](?:id|timestamp|signature)|x[-_]mensageiro[-_]key)
        ["'\]]?[ \t]*(?:=>|[:=])[ \t\["']*([^"'\]\r\n]+)""",
    re.IGNORECASE | re.VERBOSE,
)


def read_headers(text: str) -> dict[str, str]:
    """Acha os cabeçalhos no texto colado: linhas ``nome: valor``, JSON, dump do PHP ou comando
    curl."""
    out: dict[str, str] = {}
    for name, value in _HEADER.findall(text):
        out.setdefault(name.lower().replace("_", "-"), value.strip().rstrip(",;"))
    return out


def _bodies(body: str) -> list[tuple[str | None, bytes]]:
    """O corpo colado e as formas em que ele costuma ser alterado antes da conferência."""
    out: list[tuple[str | None, bytes]] = [(None, body.encode())]
    if body.strip() != body:
        out.append(
            ("há espaço ou quebra de linha sobrando no começo ou no fim", body.strip().encode())
        )
    try:
        data = json.loads(body)
        out.append(
            (
                "o JSON foi reformatado (espaços, quebras de linha ou acentos em \\u)",
                encode_payload(data).encode(),
            )
        )
        if isinstance(data, str):  # o JSON inteiro veio entre aspas, com escapes
            out.append(("o corpo está entre aspas, com escapes", data.encode()))
    except (ValueError, RecursionError):
        pass
    return out


def _problem(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def diagnose(
    found: dict[str, str],
    body: str,
    *,
    current: str,
    previous: str | None,
    own: str | None,
    now: int,
    computed: str | None = None,
) -> dict[str, Any]:
    """Confere ``webhook-signature`` e diz, em português, o que está errado. ``computed`` é a
    assinatura que o código do cliente calculou: compara com os erros de conta mais comuns."""
    missing = [n for n in SIGNATURE_HEADERS if not found.get(n)]
    if missing:
        return _result(
            False,
            [
                _problem(
                    "missing_header",
                    "Falta " + ", ".join(missing) + ". Se o proxy ou o framework os remove, "
                    "libere os cabeçalhos webhook-*.",
                )
            ],
        )
    ident, stamp = found["webhook-id"], found["webhook-timestamp"]
    received = [s for s in found["webhook-signature"].split() if s.startswith("v1,")]
    if not received:
        return _result(
            False,
            [
                _problem(
                    "bad_signature_header",
                    "webhook-signature deve ter uma ou mais assinaturas v1,<base64> separadas por "
                    "espaço. Copie o cabeçalho inteiro.",
                )
            ],
        )

    def signed(secret: str, raw: bytes) -> bool:
        good = _sign(_key(secret), f"{ident}.{stamp}.".encode() + raw)
        return any(hmac.compare_digest(good.encode(), s[3:].encode()) for s in received)

    notes: list[dict[str, str]] = []
    ok, true_body = False, body.encode()
    keys = [("current", current), ("previous", previous), ("own", own)]
    match = next(
        (
            (kind, change, raw)
            for change, raw in _bodies(body)
            for kind, secret in keys
            if secret and signed(secret, raw)
        ),
        None,
    )
    if match is None:
        notes.append(
            _problem(
                "mismatch",
                "A assinatura não confere com o secret deste destino. Confira se o id, o "
                "timestamp e o corpo são do mesmo envio e se o corpo é o que chegou, sem nenhuma "
                "alteração.",
            )
        )
    else:
        kind, change, true_body = match
        ok = change is None and kind != "own"
        if change:
            notes.append(
                _problem(
                    "body_changed",
                    f"O corpo não é o que foi enviado: {change}. Calcule a assinatura sobre os "
                    "bytes recebidos, antes de qualquer conversão.",
                )
            )
        if kind == "previous":
            notes.append(
                _problem(
                    "previous_secret",
                    "Confere com o secret anterior, que deixa de valer no fim da carência. Passe a "
                    "usar o atual.",
                )
            )
        if kind == "own":
            notes.append(
                _problem(
                    "before_secret",
                    "Este envio saiu antes de o destino ter este secret, assinado só com o do "
                    "próprio pedido. Confira com um envio novo.",
                )
            )
    if computed and computed.strip():
        notes.append(_explain(computed, ident, stamp, true_body, body.encode(), current, previous))
    notes += _clock(stamp, now)
    return _result(ok, notes)


def _result(ok: bool, notes: list[dict[str, str]]) -> dict[str, Any]:
    return {"ok": ok, "notes": notes}


def _clock(stamp: str, now: int) -> list[dict[str, str]]:
    if not re.fullmatch(r"[0-9]{1,12}", stamp):
        return [
            _problem("bad_timestamp", "webhook-timestamp deve ser o número recebido, em segundos.")
        ]
    gap = now - int(stamp)
    if abs(gap) <= TOLERANCE_SECONDS:
        return []
    side = "atrás" if gap > 0 else "à frente"
    return [
        _problem(
            "timestamp_gap",
            f"O envio é de {_span(abs(gap))} {side}. É normal ao conferir um envio guardado; ao "
            "vivo, as bibliotecas recusam mais de 5 minutos: acerte o relógio do servidor.",
        )
    ]


def _span(seconds: int) -> str:
    for size, name in ((86_400, "dia(s)"), (3_600, "hora(s)")):
        if seconds >= size:
            return f"{seconds // size} {name}"
    return f"{seconds // 60} minuto(s)"


def _key(secret: str) -> bytes:
    return base64.b64decode(secret.removeprefix(SECRET_PREFIX))


def _sign(key: bytes, message: bytes) -> str:
    return base64.b64encode(hmac.new(key, message, hashlib.sha256).digest()).decode()


def _explain(
    computed: str,
    ident: str,
    stamp: str,
    body: bytes,
    pasted: bytes,
    current: str,
    previous: str | None,
) -> dict[str, str]:
    """Descobre como o código do cliente chegou à assinatura que calculou."""
    given = computed.strip().strip("\"'").removeprefix("v1,").strip()
    prefix = f"{ident}.{stamp}."
    if any(
        hmac.compare_digest(_sign(_key(s), prefix.encode() + body).encode(), given.encode())
        for s in (current, previous)
        if s
    ):
        return _problem(
            "computed_ok",
            "A sua conta está certa. O cabeçalho pode trazer várias assinaturas: tire o v1, de "
            "cada uma e aceite se qualquer uma for igual.",
        )
    messages = [
        (None, prefix.encode() + body),
        ("usou um corpo diferente do recebido", prefix.encode() + pasted),
        ("assinou só o corpo, sem id e timestamp", body),
        ("assinou timestamp.corpo, sem o id", f"{stamp}.".encode() + body),
        ("assinou id.corpo, sem o timestamp", f"{ident}.".encode() + body),
        ("juntou id, timestamp e corpo sem os pontos", f"{ident}{stamp}".encode() + body),
    ]
    text = current.removeprefix(SECRET_PREFIX)
    secrets_ = [
        (None, _key(current)),
        (
            "usou o secret inteiro como texto, com whsec_ e sem decodificar o base64",
            current.encode(),
        ),
        ("tirou o whsec_, mas não decodificou o base64 do secret", text.encode()),
    ]
    for key_error, key in secrets_:
        for message_error, message in messages:
            digest = hmac.new(key, message, hashlib.sha256).digest()
            plain = base64.b64encode(digest).decode()
            shapes = [
                (None, plain),
                ("saiu em hexadecimal, e o certo é base64", digest.hex()),
                ("saiu em base64 de URL, e o certo é o base64 comum", _urlsafe(digest)),
                ("perdeu o = do fim do base64", plain.rstrip("=")),
            ]
            for shape_error, value in shapes:
                same = given.lower() if value == digest.hex() else given
                if hmac.compare_digest(value.encode(), same.encode()):
                    errors = [e for e in (key_error, message_error, shape_error) if e]
                    if errors:
                        return _problem(
                            "computed_wrong", "A sua conta " + "; e ".join(errors) + "."
                        )
    return _problem(
        "computed_unknown",
        "A sua conta não corresponde a nenhum erro conhecido. Confira o secret e compare com o "
        "exemplo das instruções.",
    )


def _urlsafe(digest: bytes) -> str:
    return base64.urlsafe_b64encode(digest).decode()
