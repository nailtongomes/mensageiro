"""Regras por destino (D-82): qual cadastro vale para uma URL, com ``*`` no host e no caminho.

Só leitura e sem dependência do repositório: a reserva e a exportação consultam isto na própria
transação. O cadastro (criar, pausar, retomar) fica em ``destinations.py``.
"""

from __future__ import annotations

import fnmatch
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import Connection, or_, select

from .schema import destinations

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
    literal_host: str | None  # host sem curinga: dá para filtrar pelo índice
    weight: int  # caracteres fixos: o padrão mais específico vence

    def matches(self, url: str) -> bool:
        parts = urlsplit(url)
        # Sem esquema, vale para http e https; test:// (sem rede) só quando pedido.
        if parts.scheme != self.scheme if self.scheme else parts.scheme not in ("http", "https"):
            return False
        # Host e caminho separados: o "*" do host nunca alcança o caminho de outro servidor.
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        if self.port and parts.port:
            host = f"{host}:{parts.port}"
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
    has_port = re.search(r":(\d+|\*)$", host) is not None
    return Matcher(
        scheme=scheme,
        host=_glob(host),
        port=has_port,
        path=_glob(slash + path) if slash else None,
        query="?" in path,
        literal_host=None if "*" in host else re.sub(r":\d+$", "", host).strip("[]"),
        weight=len(pattern.replace("*", "")),
    )


@dataclass(frozen=True)
class Rule:
    id: int
    source_id: int
    pattern: str
    headers: tuple[tuple[str, str], ...]
    paused_at: int | None
    paused_until: int | None

    def paused(self, now: int) -> bool:
        return self.paused_at is not None and (self.paused_until is None or self.paused_until > now)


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
            )
            for r in rows
        ]
        # O mais específico primeiro; no empate, o mais antigo.
        self.items.sort(key=lambda r: (-matcher(r.pattern).weight, r.id))
        self._with_headers = [r for r in self.items if r.headers]
        self._paused = [r for r in self.items if r.paused(now)]

    @property
    def any_paused(self) -> bool:
        return bool(self._paused)

    def paused_hosts(self) -> list[str] | None:
        """Hosts alcançados pelas pausas, para filtrar pelo índice. ``None`` se algum padrão usa
        ``*`` no host."""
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

    def paused(self, source: int, url: str) -> bool:
        """Qualquer cadastro pausado que alcance a URL segura o envio."""
        return any(r.source_id == source and matcher(r.pattern).matches(url) for r in self._paused)


NO_RULES = Rules([], 0)
_PAUSED = select(destinations).where(destinations.c.paused_at.is_not(None))
_ACTIVE = select(destinations).where(
    or_(destinations.c.headers != "[]", destinations.c.paused_at.is_not(None))
)


def load_rules(conn: Connection, now: int, only_paused: bool = False) -> Rules:
    rows = conn.execute(_PAUSED if only_paused else _ACTIVE)
    return Rules([dict(r) for r in rows.mappings()], now)
