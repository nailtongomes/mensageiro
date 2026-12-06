"""Observação e banimento de IP por token inválido (D-51, D-58).

Quem publica (FlaskHub) tem um token fixo: tentativa com token errado é engano ou ataque.

- Desde a primeira tentativa errada o IP fica **em observação**: alerta ``auth_failures`` e
  lista na aba Bloqueios, com tentativas, rota e user agent. Dá tempo de corrigir um token
  trocado na origem ou de banir à mão (``POST /v1/bans/{ip}``).
- Com ``AUTH_BAN_MAX_FAILURES`` (50) tentativas erradas em ``AUTH_BAN_WINDOW_SECONDS`` (24 h) o IP
  é banido **até alguém remover** (painel, ``DELETE /v1/bans/{ip}`` ou ``mensageiro unban``). Um
  IP banido recebe ``403`` em tudo, menos ``/health`` e ``/ready``.
- A contagem e a observação ficam em memória, por processo (baratas; somem num reinício, o
  banimento não).
- O banimento fica no banco (``ip_bans``) e numa cópia em memória, relida a cada
  ``AUTH_BAN_REFRESH_SECONDS`` (outros processos, remoção pela CLI).
- Loopback e redes privadas nunca são banidos por padrão (``AUTH_BAN_ALLOWLIST``): atrás de um
  proxy interno sem cabeçalho de IP real, o IP visto seria o do proxy, e banir esse IP
  derrubaria todos os clientes de uma vez. Eles ficam em observação, sem banimento.
- ``CLIENT_IP_HEADER`` só vale quando a conexão vem de um proxy interno: de IP público, vale o
  IP da conexão (o cabeçalho poderia ser forjado).
"""

from __future__ import annotations

import ipaddress
import logging
import threading
from collections import OrderedDict, deque
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, insert, select

from .guard import is_public
from .schema import ip_bans
from .upkeep import proxy_header_in

if TYPE_CHECKING:
    from .config import Settings
    from .repository import Repository

log = logging.getLogger(__name__)

# Sem ação: só saúde (n8n e monitores continuam vendo o serviço de um IP banido).
OPEN_PATHS = frozenset({"/health", "/ready"})


def normalize_ip(text: str) -> str:
    """Grafia única do IP: ``2001:DB8::1`` e ``2001:db8::1`` são o mesmo, e ``::ffff:10.0.0.1``
    é o IPv4 ``10.0.0.1``. Sem isso o banimento manual não pegava. Texto que não é IP volta
    como veio."""
    try:
        addr = ipaddress.ip_address(text.strip())
    except ValueError:
        return text
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return str(addr.ipv4_mapped)
    return str(addr)


def _peer_is_proxy(peer: str | None) -> bool:
    """A conexão vem de um proxy interno (loopback, rede privada ou socket unix)?"""
    if peer is None:
        return True
    try:
        return not is_public(ipaddress.ip_address(peer))
    except ValueError:
        return False


def client_ip(scope: Any, header: bytes | None) -> str:
    """IP do cliente: o cabeçalho do proxy de borda, se configurado **e** se a conexão vem de
    um proxy interno (D-58); senão o IP da conexão. Assim quem chega direto ao serviço, de IP
    público, não forja o cabeçalho para se esconder nem para banir outro IP."""
    client = scope.get("client")
    peer = str(client[0])[:64] if client else None
    if header and _peer_is_proxy(peer):
        for name, value in scope.get("headers") or ():
            if name == header:
                text = bytes(value).decode("latin-1").split(",")[0].strip()
                if text:
                    return normalize_ip(text[:64])
    return normalize_ip(peer) if peer else "?"


# Teto de IPs em observação por processo. Acima disso sai o que errou há mais tempo (LRU): sem
# teto, uma varredura com muitos IPs (IPv6) crescia sem limite (100 mil IPs ~ 107 MB, num
# contêiner de 256 MiB) e cada requisição ruim refazia os dicionários inteiros.
WATCH_MAX_IPS = 10_000


class _Watch:
    """O que se sabe de um IP em observação. ``hits`` guarda só as últimas
    ``AUTH_BAN_MAX_FAILURES`` tentativas (basta para decidir o banimento); ``count`` conta todas
    desde ``first_at``."""

    __slots__ = ("agent", "count", "first_at", "hits", "last_at", "route")

    def __init__(self, maxlen: int, now: int) -> None:
        self.hits: deque[int] = deque(maxlen=maxlen)
        self.count = 0
        self.first_at = now
        self.last_at = now
        self.route: str | None = None
        self.agent: str | None = None


class Bans:
    def __init__(self, repo: Repository, settings: Settings) -> None:
        self.repo = repo
        self.settings = settings
        self.max_failures = settings.auth_ban_max_failures
        self.window_ms = settings.auth_ban_window_seconds * 1000
        self.header = (
            settings.client_ip_header.lower().encode() if settings.client_ip_header else None
        )
        self._allow = [ipaddress.ip_network(n, strict=False) for n in settings.auth_ban_allowlist]
        self._banned: set[str] = set()
        # Banimentos automáticos deste processo ainda não gravados no banco (banco fora): valem
        # aqui e são regravados a cada releitura, senão sumiriam quando o banco voltasse.
        self._unsaved: dict[str, tuple[int, str, str | None]] = {}
        # Observação (D-58), na ordem da última tentativa (a mais antiga primeiro).
        self._watch: OrderedDict[str, _Watch] = OrderedDict()
        self._lock = threading.Lock()
        # Cabeçalho de IP real de um proxy visto vindo de rede privada sem CLIENT_IP_HEADER
        # configurado (aviso client_ip_header, D-55). Só procura até achar uma vez.
        self.proxy_header_seen: str | None = None

    @property
    def enabled(self) -> bool:
        """Banimento automático ligado. A observação (D-58) e o banimento manual valem sempre."""
        return self.max_failures > 0

    def ip_of(self, scope: Any) -> str:
        ip = client_ip(scope, self.header)
        if self.header is None and self.proxy_header_seen is None and self.exempt(ip):
            seen = proxy_header_in(scope.get("headers"))
            if seen:
                self.proxy_header_seen = seen
                log.warning(
                    "requisição de rede privada com o cabeçalho %s e "
                    "MENSAGEIRO_CLIENT_IP_HEADER vazio: o banimento só vê o IP do proxy",
                    seen,
                )
        return ip

    def exempt(self, ip: str) -> bool:
        try:
            addr = ipaddress.ip_address(normalize_ip(ip))
        except ValueError:
            return False
        return any(addr in net for net in self._allow)

    def is_banned(self, ip: str) -> bool:
        return ip in self._banned

    # ------------------------------------------------------------ contagem e observação
    def count_failure(
        self, ip: str, route: str | None = None, user_agent: str | None = None
    ) -> int | None:
        """Registra uma tentativa errada (o IP entra em observação, D-58). Devolve o total se o
        IP deve ser banido agora (AUTH_BAN_MAX_FAILURES na janela; nunca IP isento).

        Custo constante por chamada: a memória fica limitada a ``WATCH_MAX_IPS`` IPs com até
        ``AUTH_BAN_MAX_FAILURES`` instantes cada (antes, um IP isento guardava todas as
        tentativas da janela)."""
        if ip in self._banned:
            return None
        now = self.repo.clock.now_ms()
        limit = now - self.window_ms
        size = max(self.max_failures, 1)
        with self._lock:
            self._expire(limit)
            w = self._watch.get(ip)
            if w is None or w.last_at <= limit:
                w = self._watch[ip] = _Watch(size, now)  # nova observação
            elif w.hits.maxlen is not None and w.hits.maxlen < size:  # limite aumentado
                w.hits = deque(w.hits, maxlen=size)
            self._watch.move_to_end(ip)
            w.hits.append(now)
            w.count += 1
            w.last_at = now
            w.route = route
            w.agent = (user_agent or "")[:255] or None
            while len(self._watch) > WATCH_MAX_IPS:
                self._watch.popitem(last=False)  # o que errou há mais tempo
            if not self.enabled or self.exempt(ip):
                return None
            if len(w.hits) < self.max_failures or w.hits[-self.max_failures] <= limit:
                return None
            total = self.max_failures
            del self._watch[ip]
            self._banned.add(ip)  # vale na hora, mesmo se o banco estiver fora
            self._unsaved[ip] = (total, route or "-", w.agent)
        return total

    def _expire(self, limit: int) -> None:
        """Tira da frente os IPs sem tentativa na janela. A ordem é a da última tentativa, então
        só olha os que saem: nada de refazer o dicionário a cada requisição."""
        while self._watch:
            w = next(iter(self._watch.values()))
            if w.last_at > limit:
                return
            self._watch.popitem(last=False)

    @property
    def watching_count(self) -> int:
        return len(self._watch)

    def watching(self) -> list[dict[str, Any]]:
        """IPs com token errado na janela, ainda não banidos (mais tentativas primeiro)."""
        now = self.repo.clock.now_ms()
        limit = now - self.window_ms
        with self._lock:
            self._expire(limit)
            items = [
                (ip, w.count, w.first_at, w.last_at, w.route, w.agent)
                for ip, w in self._watch.items()
                if w.last_at > limit and ip not in self._banned
            ]
        out: list[dict[str, Any]] = []
        for ip, count, first_at, last_at, route, agent in items:
            exempt = self.exempt(ip)
            out.append(
                {
                    "ip": ip,
                    "failures": count,
                    "ban_at": None if exempt or not self.enabled else self.max_failures,
                    "exempt": exempt,
                    "first_at": first_at,
                    "last_at": last_at,
                    "last_route": route,
                    "user_agent": agent,
                }
            )
        out.sort(key=lambda x: (-int(x["failures"]), -int(x["last_at"] or 0)))
        return out

    def forget(self, ip: str) -> bool:
        """Tira o IP da observação (ex.: token da origem corrigido)."""
        ip = normalize_ip(ip)
        with self._lock:
            return self._watch.pop(ip, None) is not None

    def _write_ban(
        self, ip: str, failures: int, route: str, user_agent: str | None, actor: str, reason: str
    ) -> None:
        with self.repo.db.write() as conn:
            now = self.repo.clock.now_ms()
            conn.execute(delete(ip_bans).where(ip_bans.c.ip == ip))
            conn.execute(
                insert(ip_bans),
                {
                    "ip": ip,
                    "banned_at": now,
                    "failures": failures,
                    "last_route": route[:255],
                    "user_agent": (user_agent or "")[:255] or None,
                    "reason": reason[:255],
                },
            )
            self.repo._audit(conn, actor, "ip_banned", ip, failures, route[:255], now)

    def persist(
        self,
        ip: str,
        failures: int,
        route: str,
        user_agent: str | None,
        actor: str = "sistema",
        reason: str | None = None,
    ) -> None:
        """Grava o banimento e a auditoria (thread de I/O). O automático que não grava (banco
        fora) continua valendo neste processo e é regravado na próxima releitura."""
        reason = reason or f"{failures} tentativas com token inválido"
        log.warning("IP %s banido: %s (última rota %s)", ip, reason, route)
        try:
            self._write_ban(ip, failures, route, user_agent, actor, reason)
        except Exception:
            if actor != "sistema":
                raise
            with self._lock:
                if ip in self._banned:
                    self._unsaved[ip] = (failures, route, user_agent)
            log.exception(
                "não foi possível gravar o banimento de %s (vale neste processo; nova tentativa "
                "na próxima releitura)",
                ip,
            )
            return
        with self._lock:
            self._unsaved.pop(ip, None)

    def _retry_unsaved(self) -> None:
        with self._lock:
            pending = list(self._unsaved.items())
        for ip, (failures, route, agent) in pending:
            self._write_ban(
                ip, failures, route, agent, "sistema", f"{failures} tentativas com token inválido"
            )
            log.info("banimento de %s gravado no banco (estava só em memória)", ip)
            with self._lock:
                self._unsaved.pop(ip, None)

    def ban(self, ip: str, actor: str) -> None:
        """Banimento manual (D-58), a partir da observação ou de um IP qualquer."""
        ip = normalize_ip(ip)
        try:
            ipaddress.ip_address(ip)
        except ValueError as exc:
            raise ValueError(f"IP inválido: {ip!r}") from exc
        if self.exempt(ip):
            raise ValueError(f"{ip} está em AUTH_BAN_ALLOWLIST e não pode ser banido")
        with self._lock:
            w = self._watch.pop(ip, None)
        count = w.count if w is not None else 0
        self.persist(
            ip,
            count,
            (w.route if w is not None else None) or "-",
            w.agent if w is not None else None,
            actor=actor,
            reason=f"banido manualmente ({count} tentativas com token inválido)",
        )
        self._banned.add(ip)

    # ------------------------------------------------------------ leitura e remoção
    def refresh(self) -> None:
        """Relê os banimentos do banco e regrava os que só existem em memória (banco estava
        fora quando o IP foi banido). Os não gravados continuam valendo."""
        if self._unsaved:
            self._retry_unsaved()
        with self.repo.db.read() as conn:
            banned = {r[0] for r in conn.execute(select(ip_bans.c.ip)).all()}
        with self._lock:
            self._banned = banned | set(self._unsaved)

    def list(self) -> list[dict[str, Any]]:
        with self.repo.db.read() as conn:
            rows = conn.execute(select(ip_bans).order_by(ip_bans.c.banned_at.desc())).mappings()
            return [dict(r) for r in rows]

    def unban(self, ip: str, actor: str) -> bool:
        raw, ip = ip, normalize_ip(ip)
        with self.repo.db.write() as conn:
            now = self.repo.clock.now_ms()
            # A grafia como veio também: banimentos gravados antes da normalização.
            gone = conn.execute(delete(ip_bans).where(ip_bans.c.ip.in_({ip, raw}))).rowcount
            if gone:
                self.repo._audit(conn, actor, "ip_unbanned", ip, 1, None, now)
        with self._lock:
            self._banned.discard(ip)
            self._banned.discard(raw)
            unsaved = self._unsaved.pop(ip, None) is not None
            watched = self._watch.pop(ip, None) is not None
        return bool(gone) or watched or unsaved
