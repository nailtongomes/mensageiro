"""Regras por destino (D-82): qual cadastro vale para uma URL, com ``*`` no host e no caminho.

Só leitura e sem dependência do repositório: a reserva e a exportação consultam isto na própria
transação. O cadastro (criar, pausar, retomar) fica em ``destinations.py``.
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import Connection, case, func, or_, select

from .schema import destinations, webhooks

_PATTERN = re.compile(r"(?:([a-z][a-z0-9+.-]*)://)?([^/?#]+)([/?][^#]*)?(?:#.*)?", re.I)
_DEFAULT_PORTS = {"http": "80", "https": "443"}
SCHEMES = ("http", "https", "test")


def normalize_pattern(text: str) -> str:
    """Padrão canônico. Aceita host (``sistema.x.com``), URL inteira colada e ``*``.

    Sem caminho (ou só ``/``), vale para o host inteiro. ``ValueError`` se não der para entender.
    """
    text = text.strip()
    match = _PATTERN.fullmatch(text)
    if match is None or re.search(r"[\s\x00-\x1f\x7f\\]", text):
        raise ValueError("destino inválido; use sistema.exemplo.com, *.exemplo.com ou uma URL")
    scheme = (match[1] or "").lower()
    if scheme and scheme not in SCHEMES:
        raise ValueError("destino inválido: use http:// ou https://")
    host = match[2].rsplit("@", 1)[-1].lower()  # usuário e senha não identificam o destino
    name, _, port = host.rpartition(":")
    if name and port.isdigit():
        host = name if port == _DEFAULT_PORTS.get(scheme) else host
    if not re.fullmatch(r"([\w.*-]+|\[[0-9a-f:.]+\])(:(\d+|\*))?", host):
        raise ValueError("destino com host inválido")
    path = match[3] or ""
    if path.startswith("?"):
        path = "/" + path
    if path in ("/", "/*"):
        path = ""
    return (f"{scheme}://" if scheme else "") + host + path


def _readable(host: str) -> str:
    """Host com acentos na forma legível: ``xn--caf-dma.com.br`` e ``café.com.br`` são o mesmo."""
    if host.isascii() and "xn--" not in host:
        return host
    labels = []
    for label in host.split("."):
        if label.startswith("xn--"):
            with contextlib.suppress(UnicodeError):  # punycode inválido: compara como veio
                label = label[4:].encode("ascii").decode("punycode")
        labels.append(unicodedata.normalize("NFC", label))
    return ".".join(labels)


def _glob(text: str) -> re.Pattern[str]:
    """Só ``*`` é curinga: ``?`` e ``[`` são texto comum numa URL."""
    return re.compile(fnmatch.translate(text.replace("[", "[[]").replace("?", "[?]")))


@dataclass(frozen=True)
class Matcher:
    scheme: str
    host: re.Pattern[str]
    port: bool  # o padrão informa a porta
    path: re.Pattern[str] | None
    query: bool  # o padrão informa a query
    literal_host: str | None  # host sem curinga nem acento: dá para filtrar pelo índice
    weight: int  # caracteres fixos: o padrão mais específico vence

    def matches(self, url: str) -> bool:
        parts = urlsplit(url)
        # Sem esquema, vale para http e https; test:// (sem rede) só quando pedido.
        if parts.scheme != self.scheme if self.scheme else parts.scheme not in ("http", "https"):
            return False
        # Host e caminho separados: o "*" do host nunca alcança o caminho de outro servidor.
        host = _readable(parts.hostname or "")
        if ":" in host:
            host = f"[{host}]"
        # A URL gravada não traz a porta padrão: "x.com:443" vale para https://x.com/.
        port = parts.port or _DEFAULT_PORTS.get(parts.scheme)
        if self.port and port:
            host = f"{host}:{port}"
        if not self.host.match(host):
            return False
        if self.path is None:
            return True
        path = parts.path or "/"
        if self.query:
            path = f"{path}?{parts.query}"
        return bool(self.path.match(path))


@lru_cache(maxsize=1024)
def matcher(pattern: str) -> Matcher:
    scheme, sep, rest = pattern.partition("://")
    if not sep:
        scheme, rest = "", pattern
    host, slash, path = rest.partition("/")
    host = host.removesuffix(":*")  # qualquer porta: o mesmo que não informar
    has_port = re.search(r":\d+$", host) is not None
    plain = "*" not in host and host.isascii() and "xn--" not in host
    return Matcher(
        scheme=scheme,
        host=_glob(_readable(host)),
        port=has_port,
        path=_glob(slash + path) if slash else None,
        query="?" in path,
        literal_host=re.sub(r":\d+$", "", host).strip("[]") if plain else None,
        weight=len(pattern.replace("*", "")),
    )


def _host_only(pattern: str) -> Matcher:
    """O mesmo padrão sem esquema, porta nem caminho."""
    host = pattern.partition("://")[2] or pattern
    return matcher(re.sub(r":(\d+|\*)$", "", host.partition("/")[0]))


def _url_regex(pattern: str, sqlite: bool) -> str:
    """Esquema, porta e caminho do padrão como expressão regular. O host já foi conferido em
    ``url_conditions``. No SQLite quem avalia é o ``re`` do Python: cada trecho vai num grupo
    atômico, senão um padrão com muitos ``*`` levaria minutos numa URL longa."""
    scheme, sep, rest = pattern.partition("://")
    if not sep:
        scheme, rest = "https?", pattern
    host, slash, path = rest.partition("/")
    server = r"://([^/?]*@)?(\[[^]]*\]|[^/?@:]*)"
    found = re.search(r":(\d+)$", host)
    if found is None:
        start = f"{scheme}{server}(:[0-9]+)?"
    else:  # a porta padrão não aparece na URL gravada
        options = [f"{scheme}{server}:{found[1]}"]
        options += [
            f"{name}{server}"
            for name, port in _DEFAULT_PORTS.items()
            if port == found[1] and scheme in (name, "https?")
        ]
        start = f"({'|'.join(options)})"
    if not slash:
        return f"^{start}/"
    anything = ".*" if "?" in path else "[^?]*"
    first, *middle = (re.escape(piece) for piece in path.split("*"))
    if middle:
        *middle, last = middle
        wrap = f"(?>{anything}?{{}})" if sqlite else f"{anything}{{}}"
        path = first + "".join(wrap.format(piece) for piece in middle) + anything + last
    else:
        path = first
    return f"^{start}/{path}$" if "?" in rest else f"^{start}/{path}([?].*)?$"


def url_conditions(conn: Connection, source: int, pattern: str, table: Any = webhooks) -> list[Any]:
    """O padrão como filtro SQL sobre ``url_host`` e ``url``, com o mesmo resultado de
    ``Matcher.matches``. Os hosts vêm primeiro: com eles, o índice reduz o que a expressão
    regular confere."""
    url, column, app = table.c.url, table.c.url_host, table.c.source_id
    m, host = matcher(pattern), _host_only(pattern)
    sqlite = conn.dialect.name == "sqlite"
    conds: list[Any] = []
    if m.literal_host:
        conds.append(column == m.literal_host)
    else:
        known = {h: n for h, n in conn.execute(select(column, func.count()).group_by(column))}
        name = {h: f"[{h}]" if ":" in h else h for h in known}
        reached = [h for h in known if host.matches(f"https://{name[h]}/")]
        rows = sum(known[h] for h in reached)
        if sqlite and rows * 4 > sum(known.values()):
            # Curinga que alcança boa parte do banco: pelos índices de host e de aplicação, o
            # SQLite buscaria linha a linha. As expressões os tiram do plano.
            column, app = column + "", app + 0
        if len(reached) < len(known):
            conds.append(column.in_(reached))
    if m.scheme or m.port or m.path:
        if m.query:  # o padrão com query compara "caminho?" quando a URL não tem query
            url = case((url.like("%?%"), url), else_=url + "?")
        conds.append(url.regexp_match(_url_regex(pattern, sqlite)))
    else:
        conds.append(url.like("http%"))  # test:// só quando pedido
    return [app == source, *conds]


@dataclass(frozen=True)
class Rule:
    id: int
    source_id: int
    pattern: str
    headers: tuple[tuple[str, str], ...]
    paused_at: int | None
    paused_until: int | None
    secrets_enc: tuple[str, ...] = ()  # o atual e, na carência, o anterior (D-85)
    pause_reason: str | None = None

    def paused(self, now: int) -> bool:
        return self.paused_at is not None and (self.paused_until is None or self.paused_until > now)


def _valid_secrets(row: Mapping[str, Any], now: int) -> tuple[str, ...]:
    if not row["secret_enc"]:
        return ()
    previous = row["secret_prev_enc"] if (row["secret_prev_until"] or 0) > now else None
    return (row["secret_enc"], previous) if previous else (row["secret_enc"],)


class Rules:
    """Cadastros carregados numa transação. Vazio (sem nada cadastrado) não muda nada."""

    def __init__(self, rows: Iterable[Mapping[str, Any]], now: int) -> None:
        self.items = [
            Rule(
                id=r["id"],
                source_id=r["source_id"],
                pattern=r["pattern"],
                headers=tuple((h["name"], h["value"]) for h in json.loads(r["headers"])),
                paused_at=r["paused_at"],
                paused_until=r["paused_until"],
                secrets_enc=_valid_secrets(r, now),
                pause_reason=r["pause_reason"],
            )
            for r in rows
        ]
        # O mais específico primeiro; no empate, o mais antigo.
        self.items.sort(key=lambda r: (-matcher(r.pattern).weight, r.id))
        self._with_headers = [r for r in self.items if r.headers]
        self._with_secret = [r for r in self.items if r.secrets_enc]
        self._paused = [r for r in self.items if r.paused(now)]

    @property
    def any_paused(self) -> bool:
        return bool(self._paused)

    def paused_hosts(self) -> list[str] | None:
        """Hosts alcançados pelas pausas, para filtrar pelo índice. ``None`` se algum padrão usa
        ``*`` ou acento no host."""
        hosts = {matcher(r.pattern).literal_host for r in self._paused}
        return None if None in hosts else sorted(h for h in hosts if h)

    def header_rule(self, source: int, url: str) -> Rule | None:
        """O cadastro cujos cabeçalhos valem para a URL: só o mais específico."""
        for rule in self._with_headers:
            if rule.source_id == source and matcher(rule.pattern).matches(url):
                return rule
        return None

    def headers(self, source: int, url: str) -> dict[str, str]:
        rule = self.header_rule(source, url)
        return dict(rule.headers) if rule else {}

    def secrets_enc(self, source: int, url: str) -> tuple[str, ...]:
        """Secrets (cifrados) do cadastro mais específico que tem um. Um cadastro só com
        cabeçalhos ou pausa não esconde o secret de um mais geral."""
        for rule in self._with_secret:
            if rule.source_id == source and matcher(rule.pattern).matches(url):
                return rule.secrets_enc
        return ()

    def pause_rule(self, source: int, url: str) -> Rule | None:
        for rule in self._paused:
            if rule.source_id == source and matcher(rule.pattern).matches(url):
                return rule
        return None

    def paused(self, source: int, url: str) -> bool:
        """Qualquer cadastro pausado que alcance a URL segura o envio."""
        return self.pause_rule(source, url) is not None


NO_RULES = Rules([], 0)
_PAUSED = select(destinations).where(destinations.c.paused_at.is_not(None))
_ACTIVE = select(destinations).where(
    or_(
        destinations.c.headers != "[]",
        destinations.c.paused_at.is_not(None),
        destinations.c.secret_enc.is_not(None),
    )
)


def load_rules(conn: Connection, now: int, only_paused: bool = False) -> Rules:
    rows = conn.execute(_PAUSED if only_paused else _ACTIVE)
    return Rules([dict(r) for r in rows.mappings()], now)
